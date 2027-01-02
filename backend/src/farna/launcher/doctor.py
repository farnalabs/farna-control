"""``farna-control doctor`` (FAR-671 core checks + FAR-676 full doctor + FAR-2316 provider reachability).

Every check is a PURE function over an INJECTED probe interface
(:class:`DoctorProbes`) so every pass/fail path is unit-testable without
services. Probe exceptions are converted into failed checks with the detail
attached — the doctor never exits through an unhandled exception.

EXIT-CODE TABLE (documented contract; locked by the exhaustiveness test in
``tests/unit/launcher/test_doctor.py``; every code has a deterministic,
CI-automatable fault recipe):

===  ===========================  ===========================================
code  meaning                      recipe (fault injection, no live services)
===  ===========================  ===========================================
0    healthy — all checks pass    default probes back the happy path
1    unhealthy — a check failed   e.g. redis stopped (``probe_redis`` raises)
2    degraded — nothing failed    e.g. stale backup older than 7d or ambient
      but at least one WARNING     PG* env vars (``warning``-severity results)
3    uninitialized — the data     no secrets.json / state.json in the data dir
      dir is not initialized
===  ===========================  ===========================================

Real-machine-only recipes (not CI-reproducible) are annotated inline on the
corresponding check, never silently.

Core checks (FAR-671):

1. ``data-dir`` — writable + quantified free-disk floor
   (:data:`MIN_FREE_DISK_BYTES`).
2. ``ports`` — loopback bind assertions for the configured PG/Redis/API
   ports from state.json, actual listeners vs configured (only when the
   launcher is running; skipped honestly otherwise).
3. ``postgres`` — reachable + bootstrap-role posture.
4. ``redis`` — ping + auth on loopback.
5. ``migrations`` — current at the alembic head.
6. ``env-influence`` — a CWD ``.env`` must not be able to steer Settings.
7. ``privileges`` — root/sudo refusal + data-dir ownership mismatch.

Full-doctor checks (FAR-676):

8.  ``state-integrity`` — state.json HMAC verification with DISTINCT corrupt
    (unreadable/torn) vs HMAC-mismatch (tampered/foreign-key) reporting.
9.  ``secrets-permissions`` — the secrets file must be 0600 owner-only
    (Windows ACL seam reports an honest skip; tracked as deferred P3 work).
10. ``ambient-pg-env`` — WARNING: ``PG*``/``DATABASE_URL``/``REDIS_URL``
    variables in the inherited environment could hijack bundled-binary
    invocations (the launcher scrubs them at boot; report so the operator
    knows where they came from).
11. ``settings-source`` — ``FARNA_CONTROL_DB`` must not point away from postgres,
    and an ambient DATABASE_URL that conflicts with state.json's port is a
    WARNING (see the exit-table docstring for the documented override).
12. ``cloud-sync-root`` — WARNING: the data dir sits under a cloud-sync
    vendor folder (Dropbox/OneDrive/Drive/...) — vendor component matching.
13. ``service`` — when service-installed: unit enabled + linger active
    (report "service not installed" honestly rather than fail; FAR-674's
    service.py may not exist yet).
14. ``memory`` — available memory vs the documented envelope
    (:data:`MIN_AVAILABLE_MEMORY_BYTES` hard floor,
    :data:`COMFORT_MEMORY_BYTES` warn band).
15. ``bundle-version`` — data-dir PG_VERSION vs the bundled binary
    (bundle-minor drift) and vs the last-run persisted bundle version
    (older-binary refusal / newer-binary upgrade hint; persisted via the
    supervisor's runtime manifest ``extra`` bookkeeping).
16. ``binaries`` — AV-block detection: a bundled binary that is missing,
    zero-byte, or not executable.
17. ``port-collisions`` — compose coexistence + system PG/Redis service
    detection with port-collision attribution.
18. ``install-shadows`` — second native install detection + PATH shadowing
    (first ``modulo`` on PATH vs the expected install root).
19. ``degraded`` — surfacing the supervisor's persisted degraded flag.
20. ``tls`` — TLS keypair near-expiry check when one exists in the data dir.
21. ``stale-backup`` — WARNING when the last recorded backup is older than
    :data:`STALE_BACKUP_SECONDS` (schema v1 records none: honest skip).

Provider reachability check (FAR-2316):

22. ``provider-reachability`` — each configured model backend is probed by its
    OWN adapter health check (the provider's correct endpoint and auth header,
    never a guessed URL; no completion). Per backend: ``ok`` /
    ``error HTTP <code>`` / ``timeout`` / ``unreachable`` / ``error
    credentials`` / ``error configuration`` / ``skipped (no probe)``. Clock
    drift comes from the provider's ``Date`` header, and a ``Via`` /
    ``X-Forwarded-For`` response header is reported as a proxy. Response
    bodies and credentials are never printed.

    TLS-interception detection is deliberately NOT performed. A server never
    sends its ROOT CAs — only the leaf and its intermediates — so comparing a
    served chain against root fingerprints cannot detect an interception, and
    a sound check needs the served chain, real per-CA fingerprints and the
    pinned-IP egress transport from :mod:`farna.core.ssrf`, which is far more
    machinery than a reachability pre-flight can justify. A detector that
    cannot detect, or that warns on every healthy TLS deployment, is worse
    than no detector (FAR-512 pins the transport the probe actually uses, so
    the connection itself is already the validated one); the check reports the
    honest proxy hints a health response does carry instead.

``--fix`` (via :func:`apply_fixes`): orphan cleanup — a stale
``postmaster.pid`` / stale per-boot Redis confs / initdb temp debris (the
supervisor's boot-time reconciliation, refusing a LIVE postgres) — plus
port re-assignment guidance printed after the sweep.

Every predicate reused from the boot path ("doctor and boot must never
disagree"): ``bootstrap_role._find_allow_list_violations``,
``health_checks.db_is_at_migration_head``, ``env_safety``, the supervisor
lock/holder/manifest readers. Windows privilege/ownership/ACL work is
tracked as deferred P3 work;
probes (uid/pwd/flock are POSIX) — reported as honest skips, never silent
passes.
"""

import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from farna.launcher.config_source import CONFIG_ENV_FILENAME
from farna.launcher.entry import PGDATA_DIRNAME
from farna.launcher.evidence_key import EVIDENCE_SIGNING_KEY_FILENAME
from farna.launcher.listener_table import decode_proc_address, parse_lsof_listen_row, read_proc_listen_rows, run_lsof_listeners
from farna.launcher.service import LEGACY_UNIT_FILENAME
from farna.util import callable_label, sanitise_log_value

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from farna.core.bundled_runner.workspace_network import WorkspaceNetworkReport
    from farna.core.secrets_backend import SecretsBackend
    from farna.model_backends.base import ModelBackendBase

_log = logging.getLogger(__name__)

_CHECK_DATA_DIR = "data-dir"
_CHECK_ENV_INFLUENCE = "env-influence"
_CHECK_SECRETS_PERMISSIONS = "secrets-permissions"
_CHECK_ACL_PERMISSIONS = "acl-permissions"
_CHECK_AMBIENT_PG_ENV = "ambient-pg-env"
_CHECK_SETTINGS_SOURCE = "settings-source"
_CHECK_CLOUD_SYNC_ROOT = "cloud-sync-root"
_CHECK_BUNDLE_VERSION = "bundle-version"
_CHECK_PORT_COLLISIONS = "port-collisions"
_CHECK_INSTALL_SHADOWS = "install-shadows"
_CHECK_STALE_BACKUP = "stale-backup"
_CHECK_PROVIDER_REACHABILITY = "provider-reachability"
_CHECK_RUNNER_NETWORK = "runner-network"
_CHECK_LOCAL_RUNNER = "local-runner"

# Repeated filename (S1192).
_SECRETS_FILENAME = "secrets.json"

# Quantified disk floor for a healthy single-install data dir.
MIN_FREE_DISK_BYTES = 512 * 1024 * 1024

# Documented memory envelope for a healthy single install (bundled
# Postgres + Redis + API + SAQ workers): below 1 GiB available the bundled
# stack cannot run (hard failure), below 2 GiB is a warn band.
MIN_AVAILABLE_MEMORY_BYTES = 1 * 1024 * 1024 * 1024
COMFORT_MEMORY_BYTES = 2 * 1024 * 1024 * 1024

# A recorded backup older than this is a stale-backup WARNING (default 7d).
STALE_BACKUP_SECONDS = 7 * 86400

# TLS keypair near-expiry warn window.
TLS_NEAR_EXPIRY_SECONDS = 30 * 86400

# Cloud-sync vendors whose folders must never host the bundled data dir
# (case-insensitive substring match over the data dir and its ancestors —
# the same "walk up + vendor set component matching" shape the backup path
# uses for export-dir vetting).
CLOUD_SYNC_VENDOR_MARKERS: tuple[str, ...] = (
    "dropbox",
    "onedrive",
    "google drive",
    "icloud",
    "box sync",
    "google_drive",
)

# Documented exit codes for ``farna-control doctor`` (see the module docstring).
EXIT_HEALTHY = 0
EXIT_UNHEALTHY = 1
EXIT_DEGRADED = 2
EXIT_UNINITIALIZED = 3

MB = 1024 * 1024
GB = 1024 * MB

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

__all__ = [
    "CLOUD_SYNC_VENDOR_MARKERS",
    "COMFORT_MEMORY_BYTES",
    "EXIT_DEGRADED",
    "EXIT_HEALTHY",
    "EXIT_UNHEALTHY",
    "EXIT_UNINITIALIZED",
    "MIN_AVAILABLE_MEMORY_BYTES",
    "MIN_FREE_DISK_BYTES",
    "STALE_BACKUP_SECONDS",
    "TLS_NEAR_EXPIRY_SECONDS",
    "CheckResult",
    "DoctorProbes",
    "apply_fixes",
    "check_provider_reachability",
    "default_probes",
    "run_doctor",
]


@dataclass(frozen=True)
class CheckResult:
    """One check's outcome; ``detail`` carries the actionable text.

    Severity mapping: ``ok=True`` without ``warning`` is a pass; ``ok=True``
    with ``warning=True`` is a WARNING (feeds the degraded exit code);
    ``ok=False`` is always a failure.
    """

    name: str
    ok: bool
    detail: str = ""
    warning: bool = False


@dataclass
class DoctorProbes:
    """Injected probe interface — every check is pure over these callables.

    Contract per probe: raise (or return the failure form documented
    inline) to make its check FAIL; the doctor converts any probe exception
    into a failed check with the exception text as the detail.
    """

    # int free bytes on the filesystem holding the data dir.
    disk_free_bytes: Callable[[Path], int]
    # raises when the root is not writable (RuntimeError/OSError).
    assert_writable: Callable[[Path], None]
    # hosts with a LISTEN socket on this port; [] = inspected, nothing found;
    # None = this platform's socket table cannot be inspected (honest unknown).
    listening_on: Callable[[int], list[str] | None]
    # DB admin probe: raises when the bundled Postgres is not reachable.
    probe_postgres: Callable[[], None]
    # role posture violations (reuse of bootstrap_role's audit predicate).
    role_violations: Callable[[], list[str]]
    # redis probe: raises when ping/auth fails on the configured port.
    probe_redis: Callable[[], None]
    # True when the DB's alembic_version equals the head; raises -> failed.
    migrations_at_head: Callable[[], bool]
    # POSIX uid or None on platforms without one (Windows support is deferred P3).
    effective_uid: Callable[[], int | None]
    # username for a uid, or None (unknown / platform seam).
    username_of_uid: Callable[[int], str | None]
    # owner username of *path*, or None when unknown.
    file_owner: Callable[[Path], str | None]
    # lowest permission bits of the secrets file (None = unknown platform /
    # absent file; Windows ACL support is deferred P3 work and returns None).
    secrets_mode: Callable[[Path], int | None] = field(default=lambda _data_dir: None)
    # Windows owner-only DACL verdict for one credential file; see FAR-3123:
    # True = owner-only protected DACL, False = widened/inherited, None = not
    # applicable on this platform (POSIX enforces 0600 bits) or absent file.
    acl_owner_only: Callable[[Path], bool | None] = field(default=lambda _path: None)
    # names of launcher-hostile variables present in the inherited env.
    ambient_env_names: Callable[[], list[str]] = field(default=list)
    # the raw value of one process-environment variable (or None).
    env_value: Callable[[str], str | None] = field(default=lambda _name: None)
    # True when the launcher is installed as an OS service (False = FAR-674
    # not landed yet — the service check reports "not installed").
    service_installed: Callable[[], bool] = field(default=lambda: False)
    service_enabled: Callable[[], bool] = field(default=lambda: False)
    service_linger: Callable[[], bool] = field(default=lambda: False)
    # True when a pre-rename legacy unit is still present (FAR-3046).
    service_legacy_unit: Callable[[], bool] = field(default=lambda: False)
    # bytes of available memory, or None when the platform cannot say.
    available_memory_bytes: Callable[[], int | None] = field(default=lambda: None)
    # the data-dir cluster's PG_VERSION string, or None when absent.
    data_dir_pg_version: Callable[[], str | None] = field(default=lambda: None)
    # the bundled postgres binary's version string, or None (unresolvable).
    bundle_pg_version: Callable[[], str | None] = field(default=lambda: None)
    # the persisted last-run cluster version (runtime manifest bookkeeping),
    # or None when never recorded.
    installed_bundle_pg_version: Callable[[], str | None] = field(default=lambda: None)
    # bundled-binary paths to AV-block-audit (empty = no bundle resolved).
    bundled_binaries: Callable[[], list[Path]] = field(default=list)
    # attribution ("compose owner", "system postgres", ...) of a NON-bundled
    # listener on *port*, or None.
    port_owner_description: Callable[[int], str | None] = field(default=lambda _port: None)
    # description of a second native install detected, or None.
    second_install_hint: Callable[[], str | None] = field(default=lambda: None)
    # the first `modulo` executable on PATH, or None.
    modulo_on_path: Callable[[], str | None] = field(default=lambda: None)
    # the install root directory (this launcher's bin parent), or None.
    install_root: Callable[[], str | None] = field(default=lambda: None)
    # the supervisor's persisted degraded reason, or None.
    degraded_reason: Callable[[], str | None] = field(default=lambda: None)
    # epoch seconds of the last recorded backup, or None when never backed up
    # / not recorded by schema v1.
    last_backup_at: Callable[[], float | None] = field(default=lambda: None)
    # epoch seconds of the data-dir TLS keypair's notAfter, or None when no
    # keypair exists.
    tls_expiry: Callable[[], float | None] = field(default=lambda: None)
    # per-backend provider reachability rows, or None when the probe is not
    # wired (the check then reports an honest skip — test doubles and a
    # not-yet-bootstrapped launcher have no database to read).
    provider_reachability: Callable[[], list[dict[str, Any]]] | None = field(default=None)
    # vendor description when the data dir sits inside a cloud-sync folder.
    cloud_sync_hit: Callable[[Path], str | None] = field(default=lambda _root: None)
    # the CWD .env path when it exists, else None.
    cwd_env_file: Path | None = field(default=None)
    # True when Settings' env file is pinned (launcher-pinned config).
    env_file_pinned: Callable[[], bool] = field(default=lambda: False)
    # True when the per-data-dir launcher process is alive.
    launcher_running: Callable[[], bool] = field(default=lambda: False)
    # READ-ONLY inspect of the Bundled Runner workspace bridge network
    # (FAR-3050), or None when the probe is not wired (the check then reports
    # an honest skip — test doubles and a not-yet-bootstrapped launcher have
    # no Docker engine to ask).
    runner_workspace_network: Callable[[], "WorkspaceNetworkReport"] | None = field(default=None)
    runner_mediated_network: Callable[[], "WorkspaceNetworkReport"] | None = field(default=None)
    runner_mediator_health: Callable[[str], bool] | None = field(default=None)
    # The OS-sandboxed local runner status, or None when not wired.
    local_runner_status: Callable[[], Any] | None = field(default=None)


# ---------------------------------------------------------------------------
# Checks (pure functions over the probes)
# ---------------------------------------------------------------------------


def check_data_dir(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 1 — writable data dir + quantified disk floor."""
    try:
        free = probes.disk_free_bytes(data_dir)
    except Exception as exc:
        return CheckResult(_CHECK_DATA_DIR, False, f"disk probe failed: {exc}")
    if free < MIN_FREE_DISK_BYTES:
        return CheckResult(
            _CHECK_DATA_DIR,
            False,
            f"only {free / MB:.0f} MiB free below {data_dir!s} (floor {MIN_FREE_DISK_BYTES // MB} MiB) — free space before upgrading or rebuilding the bundled Postgres",
        )
    try:
        probes.assert_writable(data_dir)
    except Exception as exc:
        return CheckResult(_CHECK_DATA_DIR, False, f"data dir not writable: {exc}")
    return CheckResult(
        _CHECK_DATA_DIR,
        True,
        f"writable, {free / GB:.1f} GiB free of the {MIN_FREE_DISK_BYTES // MB} MiB floor",
    )


def check_ports(data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 2 — configured PG/Redis/API ports vs actual loopback listeners."""
    if state is None:
        return CheckResult("ports", False, "state.json unreadable — cannot compare configured vs actual ports")
    if not probes.launcher_running():
        return CheckResult("ports", True, "launcher not running — live port assertions skipped")
    problems: list[str] = []
    for name, port in (
        ("postgres", state.postgres_port),
        ("redis", state.redis_port),
        ("api", state.api_port),
    ):
        listeners = probes.listening_on(port)
        if listeners is None:
            # This host's socket table cannot be inspected (e.g. no lsof on
            # macOS): report honestly as not checked, never claim the ports
            # are fine, and keep the status a pass-with-explicit-reason, the
            # same "honest skip" convention the memory/bundle checks use.
            return CheckResult(
                "ports",
                True,
                "port listener inspection is unavailable on this platform — live port assertions skipped (ports not confirmed listening)",
            )
        if not listeners:
            problems.append(f"{name} is NOT listening on configured port {port}")
            continue
        foreign = sorted(h for h in listeners if h.lower() not in LOOPBACK_HOSTS)
        if foreign:
            problems.append(f"{name} port {port} is bound outside loopback on {', '.join(foreign)}")
    if problems:
        return CheckResult("ports", False, "; ".join(problems))
    return CheckResult(
        "ports",
        True,
        f"postgres/redis/api listening on loopback ports {state.postgres_port}/{state.redis_port}/{state.api_port} as configured",
    )


def check_postgres(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 3 — bundled Postgres reachable + role posture (boot predicates)."""
    if state is None:
        return CheckResult("postgres", False, "state.json unreadable — cannot verify postgres port/posture")
    if not probes.launcher_running():
        return CheckResult("postgres", True, "launcher not running — postgres posture check skipped")
    try:
        probes.probe_postgres()
    except Exception as exc:
        return CheckResult(
            "postgres",
            False,
            f"not reachable on 127.0.0.1:{state.postgres_port}: {exc} — is the launcher running?",
        )
    try:
        violations = probes.role_violations()
    except Exception as exc:
        return CheckResult("postgres", False, f"role-posture probe failed: {exc}")
    if violations:
        return CheckResult(
            "postgres",
            False,
            f"reachable on 127.0.0.1:{state.postgres_port} but role posture DRIFTED: " + "; ".join(violations) + ". The application must connect as farna_control_app (NOSUPERUSER, NOBYPASSRLS) with "
            "DATABASE_ADMIN_URL naming the owner/migration role (farna_control); fix DATABASE_URL, "
            "then restart `farna-control start` so the boot-time bootstrap re-applies the allow-list.",
        )
    return CheckResult(
        "postgres",
        True,
        f"reachable on 127.0.0.1:{state.postgres_port}; role posture holds (farna_control_app NOBYPASSRLS/superuser=false, farna_control_system BYPASSRLS)",
    )


def check_redis(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 4 — redis ping + auth on the configured loopback port."""
    if state is None:
        return CheckResult("redis", False, "state.json unreadable — cannot verify the configured redis port")
    if not probes.launcher_running():
        return CheckResult("redis", True, "launcher not running — redis ping skipped")
    try:
        probes.probe_redis()
    except Exception as exc:
        return CheckResult(
            "redis",
            False,
            f"redis ping failed on 127.0.0.1:{state.redis_port} (service down, wrong port or bad auth): {exc}",
        )
    return CheckResult("redis", True, f"answers PING with auth on 127.0.0.1:{state.redis_port}")


def check_migrations(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 5 — database at the alembic migration head (boot fast-path predicate)."""
    if state is None:
        return CheckResult("migrations", False, "state.json unreadable — cannot locate the bundled database")
    if not probes.launcher_running():
        return CheckResult("migrations", True, "launcher not running — migration check skipped")
    try:
        at_head = probes.migrations_at_head()
    except Exception as exc:
        return CheckResult("migrations", False, f"migration probe failed: {exc}")
    if not at_head:
        return CheckResult(
            "migrations",
            False,
            "database is NOT at the alembic head — restart `farna-control start` so the lifespan migration path runs",
        )
    return CheckResult("migrations", True, "database at the alembic migration head")


def check_cwd_env_influence(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 6 — a CWD ``.env`` must not be able to steer Settings."""
    env_file = probes.cwd_env_file
    if env_file is None:
        return CheckResult(_CHECK_ENV_INFLUENCE, True, "no .env in the launch directory")
    from farna.launcher.env_safety import _ambient_urls_from_env_file

    ambient = sorted(_ambient_urls_from_env_file(env_file))
    if not ambient:
        return CheckResult(_CHECK_ENV_INFLUENCE, True, f"{env_file} present but carries no ambient service URLs")
    if probes.env_file_pinned():
        return CheckResult(
            _CHECK_ENV_INFLUENCE,
            True,
            f"{env_file} carries {', '.join(ambient)} but the launcher pinned its config — the CWD .env cannot influence Settings",
        )
    return CheckResult(
        _CHECK_ENV_INFLUENCE,
        False,
        f"{', '.join(ambient)} in {env_file} would influence Settings (no pinned launcher config) — rename/remove the file, or start with `farna-control start`",
    )


def check_privileges(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 7 — root/sudo refusal + data-dir ownership mismatch."""
    uid = probes.effective_uid()
    if uid is None:
        return CheckResult("privileges", True, "uid unavailable on this platform (TODO(P3) Windows equivalents)")
    if uid == 0:
        return CheckResult(
            "privileges",
            False,
            "running as root/sudo — the bundled postgres refuses a root-owned data dir; start `farna-control start` as an unprivileged user",
        )
    me = probes.username_of_uid(uid)
    owner = probes.file_owner(data_dir)
    if me is not None and owner is not None and owner != me:
        return CheckResult(
            "privileges",
            False,
            f"data dir {data_dir} is owned by '{owner}' but the launcher runs as '{me}' — chown -R {me} {data_dir} (an ownership flip bricks the bundled Postgres on restart)",
        )
    who = f"'{me}'" if me is not None else f"uid {uid}"
    return CheckResult("privileges", True, f"running unprivileged as {who}; data-dir ownership consistent")


# ---------------------------------------------------------------------------
# Full-doctor checks (FAR-676)
# ---------------------------------------------------------------------------


def check_secrets_permissions(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 9 — the secrets file is 0600 owner-only (POSIX)."""
    secrets_path = data_dir / _SECRETS_FILENAME
    if not secrets_path.is_file():
        return CheckResult(_CHECK_SECRETS_PERMISSIONS, True, "no secrets file (data dir not initialized)")
    try:
        mode = probes.secrets_mode(data_dir)
    except Exception as exc:
        return CheckResult(_CHECK_SECRETS_PERMISSIONS, False, f"secrets-permission probe failed: {exc}")
    if mode is None:
        return CheckResult(
            _CHECK_SECRETS_PERMISSIONS,
            True,
            "permission bits unavailable on this platform (TODO(P3) Windows ACL equivalents)",
        )
    if mode != 0o600:
        return CheckResult(
            _CHECK_SECRETS_PERMISSIONS,
            False,
            f"secrets.json permissions are {oct(mode)} — the launcher credentials must be owner-only: chmod 600 {secrets_path}",
        )
    return CheckResult(_CHECK_SECRETS_PERMISSIONS, True, "secrets.json is 0600 owner-only")


#: Credential-bearing files whose Windows DACL the launcher pins owner-only.
#: Sourced from their single definitions so this check cannot drift from the
#: filenames the launcher actually writes.
_ACL_GUARDED_FILENAMES = (_SECRETS_FILENAME, CONFIG_ENV_FILENAME, EVIDENCE_SIGNING_KEY_FILENAME)


def check_acl_permissions(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 9b — Windows owner-only DACLs on the credential-bearing files.

    POSIX enforces ``0o600`` bits (check 9); Windows has no such bits, so the
    launcher pins an owner-only, inheritance-disabled DACL on each credential
    file and this check reads it back. A widened or inherited DACL FAILS. On
    POSIX the probe returns ``None`` for every file (not applicable), so the
    check is a transparent pass there and POSIX behaviour is unchanged.
    """
    seen_file = False
    checked = 0
    for name in _ACL_GUARDED_FILENAMES:
        path = data_dir / name
        if not path.is_file():
            continue
        seen_file = True
        try:
            verdict = probes.acl_owner_only(path)
        except Exception as exc:
            return CheckResult(_CHECK_ACL_PERMISSIONS, False, f"ACL probe failed for {name}: {exc}")
        if verdict is None:
            continue
        if not verdict:
            return CheckResult(
                _CHECK_ACL_PERMISSIONS,
                False,
                f"{name} has an inherited or widened Windows DACL — the launcher credentials must be owner-only; re-run the launcher to re-pin the DACL",
            )
        checked += 1
    if not seen_file:
        return CheckResult(_CHECK_ACL_PERMISSIONS, True, "no credential files (data dir not initialized)")
    if checked == 0:
        return CheckResult(_CHECK_ACL_PERMISSIONS, True, "owner-only ACLs are not applicable on this platform (POSIX 0600 bits are enforced)")
    return CheckResult(_CHECK_ACL_PERMISSIONS, True, f"{checked} credential file(s) have an owner-only, non-inherited DACL")


def check_ambient_pg_env(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 10 — WARNING: ambient PG*/URL variables could hijack bundled invocations."""
    try:
        names = probes.ambient_env_names()
    except Exception as exc:
        return CheckResult(_CHECK_AMBIENT_PG_ENV, False, f"env probe failed: {exc}")
    if not names:
        return CheckResult(_CHECK_AMBIENT_PG_ENV, True, "no launcher-hostile service variables in the environment")
    return CheckResult(
        _CHECK_AMBIENT_PG_ENV,
        True,
        f"{', '.join(sorted(names))} present in the inherited environment — the launcher scrubs them at boot (they would otherwise hijack bundled-binary invocations); find and unset the sources",
        warning=True,
    )


def check_settings_source(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 11 — FARNA_CONTROL_DB named check + env-vs-state.json conflict."""
    try:
        moduledb = probes.env_value("FARNA_CONTROL_DB")
        db_url = probes.env_value("DATABASE_URL")
    except Exception as exc:
        return CheckResult(_CHECK_SETTINGS_SOURCE, False, f"env probe failed: {exc}")
    problems: list[str] = []
    if moduledb is not None and moduledb.strip().lower() != "postgres":
        problems.append(f"FARNA_CONTROL_DB={moduledb!r} would route Settings away from the bundled postgres — PostgreSQL 16 is the only supported runtime database (ADR 068); unset it for the bundled/native install")
    if db_url is not None and state is not None:
        host, port = _host_port_from_database_url(db_url)
        if port is not None and port != state.postgres_port:
            problems.append(f"ambient DATABASE_URL points at {host}:{port} but state.json pins postgres port {state.postgres_port} — an explicit env URL overrides the pinned launcher config; unset DATABASE_URL unless you intend the documented override")
    if problems:
        return CheckResult(_CHECK_SETTINGS_SOURCE, True, "; ".join(problems), warning=True)
    return CheckResult(
        _CHECK_SETTINGS_SOURCE,
        True,
        "FARNA_CONTROL_DB is unset (postgres default) and no ambient DATABASE_URL conflicts with state.json",
    )


def _host_port_from_database_url(url: str) -> tuple[str, int | None]:
    """(host, port) of an ambient DATABASE_URL (('unknown', None) when unparseable).

    ``parsed.port`` validates the port range and raises ``ValueError`` for an
    out-of-range port (e.g. ``99999``); that must degrade to an honest
    ``('unknown', None)`` skip per the docstring — never a crash that surfaces
    as a failed ``settings-source`` check (exit 1).
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
        host = parsed.hostname or "unknown"
        default_port = None if host in LOOPBACK_HOSTS else 5432
        port = default_port if parsed.port is None else parsed.port
    except ValueError:
        return "unknown", None
    return host, port


def check_cloud_sync_root(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 12 — WARNING: the data dir must not live inside a cloud-sync folder."""
    try:
        hit = probes.cloud_sync_hit(data_dir)
    except Exception as exc:
        return CheckResult(_CHECK_CLOUD_SYNC_ROOT, False, f"cloud-sync probe failed: {exc}")
    if hit is None:
        return CheckResult(_CHECK_CLOUD_SYNC_ROOT, True, "data dir is not inside a cloud-sync vendor folder")
    return CheckResult(
        _CHECK_CLOUD_SYNC_ROOT,
        True,
        f"data dir sits under {hit} — cloud-syncing a live Postgres data dir corrupts the cluster; stop the launcher, move the data dir outside the synced tree, and restore from backup",
        warning=True,
    )


def check_service_identity(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 13 — service identity: unit enabled + linger active when installed.

    Reports the current ``farna-control.service`` unit and notes a pre-rename
    legacy unit when one is still present (FAR-3046); it is migrated by the next
    ``farna-control service install``.
    """
    try:
        installed = probes.service_installed()
        legacy = probes.service_legacy_unit()
    except Exception as exc:
        return CheckResult("service", False, f"service probe failed: {exc}")
    if not installed:
        detail = "launcher not installed as a service (no unit/linger requirement) — install with `farna-control service install`"
        if legacy:
            detail += f"; a legacy `{LEGACY_UNIT_FILENAME}` unit is still present — run `farna-control service install` to migrate it to `farna-control.service`"
        return CheckResult("service", True, detail)
    try:
        enabled = probes.service_enabled()
        linger = probes.service_linger()
    except Exception as exc:
        return CheckResult("service", False, f"service probe failed: {exc}")
    problems: list[str] = []
    if not enabled:
        problems.append("the service unit is NOT enabled (systemctl enable farna-control.service)")
    if not linger:
        problems.append("the service account has NO lingering (loginctl enable-linger <user>)")
    if legacy:
        problems.append(f"a legacy `{LEGACY_UNIT_FILENAME}` unit is still present — run `farna-control service install` to migrate it to `farna-control.service`")
    if problems:
        return CheckResult("service", False, f"service installed but degraded posture: {'; '.join(problems)}")
    return CheckResult("service", True, "service enabled for farna-control.service; lingering active")


def check_memory_headroom(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 14 — available memory vs the documented envelope."""
    try:
        available = probes.available_memory_bytes()
    except Exception as exc:
        return CheckResult("memory", False, f"memory probe failed: {exc}")
    if available is None:
        return CheckResult("memory", True, "available memory unknown on this platform — honest skip")
    mib = available / MB
    if available < MIN_AVAILABLE_MEMORY_BYTES:
        return CheckResult(
            "memory",
            False,
            f"only {mib:.0f} MiB available (floor {MIN_AVAILABLE_MEMORY_BYTES // MB} MiB) — the bundled Postgres + Redis + API + workers cannot run",
        )
    if available < COMFORT_MEMORY_BYTES:
        return CheckResult(
            "memory",
            True,
            f"{mib:.0f} MiB available — within the floor but below the {COMFORT_MEMORY_BYTES // MB} MiB comfortable envelope; expect pressure under load",
            warning=True,
        )
    return CheckResult("memory", True, f"{mib / 1024:.1f} GiB available (comfortable envelope met)")


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for token in version.strip().split("."):
        digits = "".join(ch for ch in token if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def check_bundle_versions(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 15 — data-dir PG_VERSION vs bundle (drift) + last-run persisted."""
    try:
        data_version = probes.data_dir_pg_version()
        bundle_version = probes.bundle_pg_version()
        installed_version = probes.installed_bundle_pg_version()
    except Exception as exc:
        return CheckResult(_CHECK_BUNDLE_VERSION, False, f"bundle-version probe failed: {exc}")
    if data_version is None:
        return CheckResult(
            _CHECK_BUNDLE_VERSION,
            True,
            "no PG_VERSION cluster data (not initialized or launcher not running) — check skipped",
        )
    if bundle_version is None:
        return CheckResult(
            _CHECK_BUNDLE_VERSION,
            True,
            "bundled postgres version unresolvable (no bundle resolved) — drift check skipped",
        )
    data_tuple = _version_tuple(data_version)
    bundle_tuple = _version_tuple(bundle_version)
    # `initdb` writes PG_VERSION as MAJOR-ONLY ("16"), while the bundled binary
    # reports "16.4". Compare on the shared prefix so a healthy install
    # (data "16" vs bundle "16.4") is not flagged as drift; a true major or
    # minor mismatch still fails.
    common = min(len(data_tuple), len(bundle_tuple))
    if data_tuple[:common] != bundle_tuple[:common]:
        return CheckResult(
            _CHECK_BUNDLE_VERSION,
            False,
            f"bundled postgres is {bundle_version} but the data-dir cluster was inited at {data_version} (bundle-minor/major drift) — match the binaries before upgrading or rebuilding the data dir",
        )
    if installed_tuple := _version_tuple(installed_version or ""):
        if installed_tuple > bundle_tuple:
            return CheckResult(
                _CHECK_BUNDLE_VERSION,
                False,
                f"the bundled binary is OLDER than the cluster's last-run version ({bundle_version} < {installed_version}) — a downgrade must be refused: restore the matching binaries",
            )
        if installed_tuple < bundle_tuple:
            return CheckResult(
                _CHECK_BUNDLE_VERSION,
                True,
                f"available upgrade: data dir last ran {installed_version}, the bundle now ships {bundle_version} — restart `farna-control start` to upgrade",
                warning=True,
            )
    return CheckResult(
        _CHECK_BUNDLE_VERSION,
        True,
        f"data-dir PG_VERSION {data_version} matches the bundled binary {bundle_version}",
    )


def check_bundled_binaries(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 16 — AV-block detection: missing / zero-byte / non-executable bundle."""
    try:
        binaries = probes.bundled_binaries()
    except Exception as exc:
        return CheckResult("binaries", False, f"bundle probe failed: {exc}")
    if not binaries:
        return CheckResult(
            "binaries",
            True,
            "no bundled binaries resolved — real-machine-only audit (AV quarantine markers) skipped",
        )
    problems: list[str] = []
    for binary in binaries:
        stat = binary.stat()
        if stat.st_size == 0:
            problems.append(f"{binary} is ZERO bytes (likely AV-quarantined) — reinstall the bundle")
        elif sys.platform != "win32" and not stat.st_mode & 0o111:
            # Deferred P3: Windows quarantine detection (MotW zone identifier).
            problems.append(f"{binary} is present but NOT executable — restore the exec bit")
    if problems:
        return CheckResult(
            "binaries",
            False,
            "bundled binaries are blocked/absent: " + "; ".join(problems),
        )
    return CheckResult("binaries", True, f"{len(binaries)} bundled binaries present and executable")


def check_port_collisions(_data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 17 — compose coexistence + system PG/Redis with attribution."""
    try:
        if not probes.launcher_running():
            return CheckResult(_CHECK_PORT_COLLISIONS, True, "launcher not running — live collision attribution skipped")
    except Exception as exc:
        return CheckResult(_CHECK_PORT_COLLISIONS, False, f"launcher-state probe failed: {exc}")
    if state is None:
        return CheckResult(_CHECK_PORT_COLLISIONS, False, "state.json unreadable — no ports to audit for collisions")
    problems: list[str] = []
    for name, port in (("postgres", state.postgres_port), ("redis", state.redis_port)):
        try:
            description = probes.port_owner_description(port)
        except Exception as exc:
            return CheckResult(_CHECK_PORT_COLLISIONS, False, f"port-owner probe failed: {exc}")
        if description is not None:
            problems.append(f"{name}'s configured port {port} is ALSO used by {description} — port collision when the launcher boots: free the port or reassign state.json (documented state.json port edit)")
    if problems:
        return CheckResult(_CHECK_PORT_COLLISIONS, False, "; ".join(problems))
    return CheckResult(
        _CHECK_PORT_COLLISIONS,
        True,
        "no compose/system PG or Redis service owns the configured bundles' ports",
    )


def check_install_shadows(data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 18 — second native install + PATH shadowing detection."""
    try:
        on_path = probes.modulo_on_path()
        root = probes.install_root()
        hint = probes.second_install_hint()
    except Exception as exc:
        return CheckResult(_CHECK_INSTALL_SHADOWS, False, f"install-shadow probe failed: {exc}")
    problems: list[str] = []
    if on_path is not None and root is not None and Path(on_path).resolve().parent != Path(root).resolve():
        problems.append(f"the first 'modulo' on PATH is {on_path} but this install lives in {root} — PATH shadowing can run a different install against this data dir")
    if hint is not None:
        problems.append(hint)
    if problems:
        return CheckResult(
            _CHECK_INSTALL_SHADOWS,
            True,
            "; ".join(problems),
            warning=True,
        )
    return CheckResult(
        _CHECK_INSTALL_SHADOWS,
        True,
        f"the resolved modulo on PATH matches this install; only one native install found ({data_dir.name})",
    )


def check_degraded(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 19 — surface the supervisor's persisted degraded flag."""
    try:
        reason = probes.degraded_reason()
    except Exception as exc:
        return CheckResult("degraded", False, f"degraded-state probe failed: {exc}")
    if reason is None:
        return CheckResult("degraded", True, "supervisor is not in a degraded state")
    return CheckResult(
        "degraded",
        False,
        f"the supervisor tripped its terminal degraded state: {reason} — inspect `farna-control status` and the app log (`farna-control logs`), clear the underlying fault, then restart `farna-control start`",
    )


def check_tls_expiry(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 20 — TLS keypair near-expiry (when one exists in the data dir)."""
    try:
        expiry = probes.tls_expiry()
    except Exception as exc:
        return CheckResult("tls", False, f"tls probe failed: {exc}")
    if expiry is None:
        return CheckResult(
            "tls",
            True,
            "no TLS keypair in the data dir — expiry check skipped (modulo does not ship a TLS keypair generator yet; wire tls_expiry to surface a real near-expiry WARNING once one lands)",
        )
    now = time.time()
    remaining = expiry - now
    if remaining <= 0:
        return CheckResult(
            "tls",
            False,
            "the data-dir TLS keypair has EXPIRED — regenerate the keypair before clients reconnect",
        )
    if remaining < TLS_NEAR_EXPIRY_SECONDS:
        return CheckResult(
            "tls",
            True,
            f"TLS keypair expires in {remaining / 86400:.0f} days (< {TLS_NEAR_EXPIRY_SECONDS // 86400}d) — schedule regeneration",
            warning=True,
        )
    return CheckResult("tls", True, f"TLS keypair valid for {remaining / 86400:.0f} more days")


def check_stale_backup(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 21 — stale-backup warning (no backup newer than 7d)."""
    try:
        last_backup = probes.last_backup_at()
    except Exception as exc:
        return CheckResult(_CHECK_STALE_BACKUP, False, f"backup probe failed: {exc}")
    if last_backup is None:
        return CheckResult(
            _CHECK_STALE_BACKUP,
            True,
            "no last-backup timestamp recorded (state.json schema v1 does not record one yet) — skipped",
        )
    age = time.time() - last_backup
    if age > STALE_BACKUP_SECONDS:
        return CheckResult(
            _CHECK_STALE_BACKUP,
            True,
            f"the last recorded backup is {age / 86400:.0f} days old (> {STALE_BACKUP_SECONDS // 86400}d) — run `farna-control backup` and point it at the fixed data dir to refresh",
            warning=True,
        )
    return CheckResult(_CHECK_STALE_BACKUP, True, f"last recorded backup is {age / 86400:.0f} days old")


# ---------------------------------------------------------------------------
# check 22: provider reachability (FAR-2316)
#
# The probe deliberately drives the CONFIGURED BACKEND'S OWN health check
# (``ModelBackendBase.health_check`` / ``openai_compatible_health_check``)
# instead of re-deriving an endpoint here. That machinery already owns the
# correct base URL and auth header for every provider, so the doctor can never
# send a stored credential to a guessed host. A provider whose adapter has no
# health probe (the base class would perform a real inference call) is
# reported as ``skipped (no probe)`` — never pointed at a default endpoint.
# A backend that cannot be CONSTRUCTED from its stored configuration is a
# failed check (``error configuration``), never a skip: silently skipping it
# would report the doctor healthy while every model call for that backend
# fails. Only a provider with no adapter in this process is exonerated.
# ---------------------------------------------------------------------------

# Clock drift (local UTC vs the provider's ``Date`` header) above this is a WARNING.
PROVIDER_CLOCK_DRIFT_WARNING_SECONDS = 5.0

# Providers with no external endpoint worth probing (the fixture/stub backend).
NO_PROBE_PROVIDERS = frozenset({"custom", "stub"})

SKIPPED_NO_PROBE = "skipped (no probe)"

# Markers from ``farna.core.ssrf``'s fail-closed messages: a backend that
# cannot even be constructed because its host does not resolve (or resolves to
# an internal address) is UNREACHABLE, not "no probe" — conflating the two
# would let the doctor report healthy while every model call fails.
_UNREACHABLE_BUILD_MARKERS: tuple[str, ...] = (
    "DNS resolution failed",
    "DNS resolution timed out",
    "private/internal network address",
)

# ``_build_backend`` raises this when no adapter — built-in or plugin — handles
# the provider in THIS process. That is not a configuration failure: a plugin
# provider may be installed in the launcher but not loaded by the doctor, so it
# cannot be verified here and is reported as an honest skip, never failed.
_NO_ADAPTER_BUILD_MARKER = "Unknown model backend provider"


def _provider_result(
    name: str,
    *,
    status: str,
    ok: bool = False,
    skipped: bool = False,
    drift: float | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    """One per-backend probe row (the shape ``_summarise_provider_results`` reads)."""
    return {"name": name, "ok": ok, "status": status, "skipped": skipped, "drift": drift, "proxy": proxy}


def check_provider_reachability(data_dir: Path, state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 22 (FAR-2316) — configured model backends are reachable.

    Runs each configured backend's OWN health check (the provider's correct
    endpoint and auth header) and reports per backend: ``ok`` /
    ``error HTTP <code>`` / ``timeout`` / ``unreachable`` / ``error
    credentials`` / ``error configuration`` / ``skipped (no probe)``, with a
    clock-drift reading from the provider's ``Date`` header when it sends one.

    A backend that could not be reached, whose credentials are unusable, or
    that cannot be built from its stored configuration at all fails the check;
    clock drift and a detected proxy are WARNINGs. Only a provider with no
    adapter in this process or no dedicated health probe is reported as
    skipped. Response bodies and credentials are never printed.
    """
    if state is None:
        return CheckResult(
            _CHECK_PROVIDER_REACHABILITY,
            True,
            "state.json unreadable — cannot verify model backends (launcher not running)",
            warning=True,
        )
    if not probes.launcher_running():
        return CheckResult(
            _CHECK_PROVIDER_REACHABILITY,
            True,
            "launcher not running — provider reachability check skipped",
        )

    if probes.provider_reachability is None:
        return CheckResult(
            _CHECK_PROVIDER_REACHABILITY,
            True,
            "provider reachability probe not wired — check skipped",
        )

    try:
        results = probes.provider_reachability()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Never a silent pass. The composed database URL carries a password, so
        # only the exception type is safe to echo into the check detail.
        _log.warning("provider_reachability probe failed", exc_info=True)
        return CheckResult(
            _CHECK_PROVIDER_REACHABILITY,
            False,
            f"reachability probe failed: {type(exc).__name__}",
        )

    return _summarise_provider_results(results)


def _summarise_provider_results(results: list[dict[str, Any]]) -> CheckResult:
    """Fold per-backend probe results into one check result (pure)."""
    if not results:
        return CheckResult(_CHECK_PROVIDER_REACHABILITY, True, "no model backends configured — check skipped")

    lines: list[str] = []
    any_failed = False
    any_warning = False
    for result in results:
        line = f"{result['name']}: {result['status']}"
        drift = result.get("drift")
        if drift is not None:
            line += f" (drift {drift:.1f}s)"
            if drift > PROVIDER_CLOCK_DRIFT_WARNING_SECONDS:
                any_warning = True
        proxy = result.get("proxy")
        if proxy:
            line += f" [proxy: {proxy}]"
            any_warning = True
        if not result["ok"] and not result.get("skipped", False):
            any_failed = True
        lines.append(line)

    detail = "; ".join(lines)
    if any_failed:
        return CheckResult(_CHECK_PROVIDER_REACHABILITY, False, detail)
    return CheckResult(_CHECK_PROVIDER_REACHABILITY, True, detail, warning=any_warning)


def _runner_network_probes(probes: DoctorProbes) -> list[tuple[str, Callable[[], "WorkspaceNetworkReport"]]]:
    configured = [
        ("workspace", probes.runner_workspace_network),
        ("mediated", probes.runner_mediated_network),
    ]
    return [(label, probe) for label, probe in configured if probe is not None]


def _probe_runner_network(label: str, probe: Callable[[], "WorkspaceNetworkReport"]) -> tuple[CheckResult, "WorkspaceNetworkReport | None"]:
    try:
        report = probe()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning("runner_%s_network probe failed", label, exc_info=True)
        phrase = "workspace-network" if label == "workspace" else "mediated-network"
        return CheckResult(_CHECK_RUNNER_NETWORK, False, f"runner {phrase} probe failed: {type(exc).__name__}"), None
    return _runner_network_result(report), report if label == "mediated" else None


def _runner_mediation_required() -> bool:
    from farna.core.egress_mediation import EgressMediationMode, egress_mediation_mode

    try:
        return egress_mediation_mode() is EgressMediationMode.REQUIRED
    except Exception:
        return True


def _mediator_probe_label(gateway: str) -> str:
    import os

    from farna.core.egress_mediation import EGRESS_MEDIATOR_PROBE_URL_ENV
    from farna.core.egress_mediator import LISTEN_PORT

    explicit = os.environ.get(EGRESS_MEDIATOR_PROBE_URL_ENV, "").strip()
    return explicit.rstrip("/") if explicit else f"{gateway}:{LISTEN_PORT}"


def _append_runner_mediator_result(results: list[tuple[str, CheckResult]], mediated_report: "WorkspaceNetworkReport | None", probes: DoctorProbes) -> None:
    if mediated_report is None or mediated_report.state not in ("present", "created") or not probes.launcher_running() or not _runner_mediation_required():
        return

    gateway = mediated_report.gateway
    if not gateway:
        results.append(("mediator", CheckResult(_CHECK_RUNNER_NETWORK, False, "mediated network has no bridge gateway - the native egress mediator cannot start and mediated Docker jobs will fail closed")))
        return
    if probes.runner_mediator_health is None:
        return
    try:
        healthy = probes.runner_mediator_health(gateway)
    except Exception:
        _log.warning("runner_mediator_health probe failed", exc_info=True)
        healthy = False
    label = _mediator_probe_label(gateway)
    if healthy:
        results.append(("mediator", CheckResult(_CHECK_RUNNER_NETWORK, True, f"egress mediator healthy on {label}")))
    else:
        results.append(("mediator", CheckResult(_CHECK_RUNNER_NETWORK, False, f"egress mediator is not healthy on {label} - mediated Docker jobs will fail closed")))


def _combine_runner_network_results(results: list[tuple[str, CheckResult]]) -> CheckResult:
    if len(results) == 1:
        return results[0][1]
    detail = "; ".join(f"{label}: {result.detail}" for label, result in results)
    if any(not result.ok for _label, result in results):
        return CheckResult(_CHECK_RUNNER_NETWORK, False, detail)
    if any(result.warning for _label, result in results):
        return CheckResult(_CHECK_RUNNER_NETWORK, True, detail, warning=True)
    return CheckResult(_CHECK_RUNNER_NETWORK, True, detail)


def check_runner_workspace_network(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    active = _runner_network_probes(probes)
    if not active:
        return CheckResult(_CHECK_RUNNER_NETWORK, True, "runner workspace-network probe not wired - check skipped")
    results: list[tuple[str, CheckResult]] = []
    mediated_report: WorkspaceNetworkReport | None = None
    for label, probe in active:
        result, report = _probe_runner_network(label, probe)
        results.append((label, result))
        if report is not None:
            mediated_report = report
    _append_runner_mediator_result(results, mediated_report, probes)
    return _combine_runner_network_results(results)


def _runner_network_result(report: "WorkspaceNetworkReport") -> CheckResult:
    """Map one workspace-network report onto a doctor check result (pure)."""
    if report.state in ("present", "created"):
        # The doctor only ever inspects; an `created` report can only come from
        # a caller that reused the mapping on an ensure result.
        return CheckResult(_CHECK_RUNNER_NETWORK, True, report.detail)
    if report.state in ("missing", "misconfigured"):
        return CheckResult(_CHECK_RUNNER_NETWORK, False, report.detail)
    if report.state == "not_applicable":
        return CheckResult(
            _CHECK_RUNNER_NETWORK,
            True,
            f"no Docker engine configured - the Bundled Runner tier is unavailable and there is no workspace network to verify ({report.detail})",
            warning=True,
        )
    if report.state == "unreachable":
        return CheckResult(_CHECK_RUNNER_NETWORK, True, f"could not verify the runner workspace network - {report.detail}", warning=True)
    return CheckResult(_CHECK_RUNNER_NETWORK, False, report.detail)


def _runner_workspace_network_probe() -> "WorkspaceNetworkReport":
    """Synchronous default probe: read-only inspect in a temporary loop.

    Never raises for an engine problem: the inspect reports
    ``not_applicable``/``unreachable`` itself, so a stopped Docker Desktop is
    a reported state rather than a crashed check.
    """
    from farna.core.bundled_runner.workspace_network import inspect_workspace_network, run_workspace_network

    return run_workspace_network(inspect_workspace_network)


def _runner_mediated_network_probe() -> "WorkspaceNetworkReport":
    from farna.core.bundled_runner.workspace_network import inspect_mediated_network

    return inspect_mediated_network()


def _mediator_probe_target(explicit: str, gateway: str) -> "tuple[str, bool, int, str] | None":
    """Resolve the mediator health-probe host, scheme, port and path."""
    from ipaddress import ip_address
    from urllib.parse import urlsplit

    from farna.core.egress_mediation import MEDIATOR_HEALTH_PATH
    from farna.core.egress_mediator import LISTEN_PORT

    if explicit:
        parsed = urlsplit(explicit)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        https = parsed.scheme == "https"
        port = parsed.port or (443 if https else 80)
        base_path = parsed.path.rstrip("/")
        path = f"{base_path}{MEDIATOR_HEALTH_PATH}" if base_path else MEDIATOR_HEALTH_PATH
        return host, https, port, path
    try:
        address = ip_address(gateway)
    except ValueError:
        return None
    host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return host, False, LISTEN_PORT, MEDIATOR_HEALTH_PATH


def _read_mediator_health(host: str, https: bool, port: int, path: str) -> "tuple[int, object] | None":
    """Perform one mediator health request; return (status, body) or None on error."""
    import http.client
    import json

    connection_cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
    connection = connection_cls(host, port=port, timeout=3.0)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _runner_mediator_health_probe(gateway: str) -> bool:
    import http.client
    import os

    from farna.core.egress_mediation import EGRESS_MEDIATOR_PROBE_URL_ENV, MEDIATOR_SERVICE_NAME

    explicit = os.environ.get(EGRESS_MEDIATOR_PROBE_URL_ENV, "").strip()
    target = _mediator_probe_target(explicit, gateway)
    if target is None:
        return False
    health = _read_mediator_health(*target)
    if health is None:
        return False
    status, body = health
    return status == http.client.OK and isinstance(body, dict) and body.get("service") == MEDIATOR_SERVICE_NAME and body.get("status") == "ok"


def _provider_reachability_probe(data_dir: Path, state: Any) -> list[dict[str, Any]]:
    """Synchronous default probe: run the async DB read in a temporary loop."""
    return asyncio.run(_probe_provider_reachability(data_dir, state))


async def _probe_provider_reachability(data_dir: Path, state: Any) -> list[dict[str, Any]]:
    """Probe every configured model backend in every organisation.

    Reads the configured rows with the admin connection, resolves each row's
    credentials through the same helper the run-time hub uses (secrets row
    first, encrypted ``credentials_ciphertext`` fallback), and drives the
    backend's own ``health_check``. The engine is always disposed.
    """
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    composed = _build_composed_config(data_dir, state)
    admin_url = composed.get("DATABASE_ADMIN_URL") or ""
    fernet_key = composed.get("FERNET_KEY") or ""
    if not admin_url:
        raise RuntimeError("no composed DATABASE_ADMIN_URL (state/secrets unavailable)")
    if not fernet_key:
        raise RuntimeError("no composed FERNET_KEY (secrets unavailable)")

    from farna.db.models.model_backend import ModelBackend
    from farna.db.models.organisation import REGISTRY_ORG_ID, SYSTEM_ORG_ID
    from farna.db.rls import set_rls_org
    from farna.db.url_utils import split_engine_sslmode

    engine_url, ssl_arg = split_engine_sslmode(admin_url)
    connect_args: dict[str, Any] = {"ssl": ssl_arg} if ssl_arg is not None else {}
    engine = create_async_engine(engine_url, connect_args=connect_args)
    results: list[dict[str, Any]] = []
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            # ``organisations`` is not RLS-scoped, so it can be read before an
            # org context exists; the reserved instance orgs own no backends.
            org_rows = await session.execute(
                text("SELECT id FROM organisations WHERE deleted_at IS NULL AND id NOT IN (:system, :registry) ORDER BY created_at ASC"),
                {"system": str(SYSTEM_ORG_ID), "registry": str(REGISTRY_ORG_ID)},
            )
            org_ids = [row[0] for row in org_rows]
            if not org_ids:
                return []

            secrets_backend = _build_doctor_secrets_backend(fernet_key, session)
            for org_id in org_ids:
                # The secrets table is RLS-scoped; the fernet backend reads the
                # org from the session, so set it before any credential read.
                await set_rls_org(session, org_id)
                rows = (
                    await session.execute(
                        select(ModelBackend)
                        .where(
                            ModelBackend.organisation_id == org_id,
                            ModelBackend.tier != "in_dev",
                        )
                        .order_by(ModelBackend.name)
                    )
                ).scalars()
                results.extend([await _probe_backend_row(row, secrets_backend) for row in rows])
        return results
    finally:
        await engine.dispose()


def _build_doctor_secrets_backend(fernet_key: str, session: "AsyncSession") -> "SecretsBackend":
    """Build the configured secrets backend, falling back to the DB fernet store.

    The native launcher always stores secrets encrypted in the ``secrets``
    table, so a deployment whose configured external backend cannot initialise
    here is still readable — fail open with a log, never with an empty
    credential dict.
    """
    from farna.core.secrets_backend import create_secrets_backend
    from farna.core.secrets_backend.fernet import FernetSecretsBackend

    try:
        return create_secrets_backend(fernet_key=fernet_key, session=session)
    except Exception as exc:
        _log.warning(
            "provider_reachability: configured secrets backend unavailable (%s); reading the DB secrets table directly",
            type(exc).__name__,
        )
        return FernetSecretsBackend(fernet_key=fernet_key, session=session)


def _build_failure_means_unreachable(exc: Exception) -> bool:
    """True when a backend could not be built because its endpoint is unreachable."""
    message = str(exc)
    return any(marker in message for marker in _UNREACHABLE_BUILD_MARKERS)


async def _probe_backend_row(row: Any, secrets_backend: "SecretsBackend") -> dict[str, Any]:
    """Resolve one configured row's credentials and run its own health check."""
    from farna.core.model_backend_hub import _instantiate_backend, _resolve_backend_credentials

    name = f"{row.provider}/{row.name}"
    if row.provider in NO_PROBE_PROVIDERS:
        return _provider_result(name, status=SKIPPED_NO_PROBE, skipped=True)

    try:
        creds = await _resolve_backend_credentials(row, secrets_backend)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning("provider_reachability: credentials unavailable for %s (%s)", name, type(exc).__name__)
        return _provider_result(name, status=f"error credentials ({type(exc).__name__})")
    if creds is None:
        _log.warning("provider_reachability: credentials unresolved for %s", name)
        return _provider_result(name, status="error credentials (unresolved)")

    try:
        backend = _instantiate_backend(row, creds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # An unresolvable/blocked host is a real reachability failure. A
        # provider with no adapter in this process cannot be verified here, so
        # it is an honest skip (a plugin may supply it in the launcher). Every
        # OTHER construction failure — a missing credential field, a broken
        # plugin build — means the configured backend is unusable at run time
        # too; surfacing it as a failed check is the point of this probe, so
        # never downgrade it to a silent "no probe" skip.
        if _build_failure_means_unreachable(exc):
            _log.warning("provider_reachability: endpoint unresolvable for %s (%s)", name, type(exc).__name__)
            return _provider_result(name, status=f"unreachable ({type(exc).__name__})")
        if _NO_ADAPTER_BUILD_MARKER in str(exc):
            _log.warning("provider_reachability: no adapter for %s (%s)", name, type(exc).__name__)
            return _provider_result(name, status=SKIPPED_NO_PROBE, skipped=True)
        _log.warning("provider_reachability: backend not constructible for %s (%s)", name, type(exc).__name__)
        return _provider_result(name, status=f"error configuration ({type(exc).__name__})")

    return await _run_backend_health_check(backend, name)


async def _run_backend_health_check(backend: "ModelBackendBase", name: str) -> dict[str, Any]:
    """Run one built backend's health check and map it to a body-free status."""
    from farna.model_backends.base import HEALTH_CHECK_TIMEOUT, ModelBackendBase

    if type(backend).health_check is ModelBackendBase.health_check:
        # The base implementation invokes the model (a real completion), not a
        # reachability probe — skip rather than spend tokens or guess an endpoint.
        return _provider_result(name, status=SKIPPED_NO_PROBE, skipped=True)

    try:
        health = await asyncio.wait_for(backend.health_check(), timeout=HEALTH_CHECK_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        return _provider_result(name, status="timeout")
    except Exception as exc:
        _log.warning("provider_reachability: health check raised for %s (%s)", name, type(exc).__name__)
        return _provider_result(name, status=f"unreachable ({type(exc).__name__})")
    finally:
        await _close_backend(backend)

    drift: float | None = None
    if health.server_time is not None:
        drift = abs((datetime.now(UTC) - health.server_time).total_seconds())
    proxy = sanitise_log_value(health.proxy_via, limit=120) if health.proxy_via else None

    if health.ok:
        return _provider_result(name, status="ok", ok=True, drift=drift, proxy=proxy)
    if health.error_kind == "timeout":
        status = "timeout"
    elif health.status_code is not None:
        # Status only: the provider's response body is never echoed (it can
        # contain request details the credential was attached to).
        status = f"error HTTP {health.status_code}"
    else:
        status = "unreachable"
    return _provider_result(name, status=status, drift=drift, proxy=proxy)


async def _close_backend(backend: "ModelBackendBase") -> None:
    """Close a backend's owned HTTP client/transport; a failure is logged, not raised."""
    close = getattr(backend, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        _log.warning("provider_reachability: backend close failed (%s)", type(exc).__name__)


def check_local_runner(_data_dir: Path, _state: Any, probes: DoctorProbes) -> CheckResult:
    """Check 24 (local runner) - the OS-sandboxed local runner's state.

    Consumes the SAME shared ``LocalRunnerStatus.state`` vocabulary the Runners
    route uses (:func:`farna.core.runtime_provider.process_sandbox.local_runner_status`),
    so doctor and route never classify one host state two ways:

    - **available** (and proven): the current executor resolved AND its host
      probe succeeded - the Docker-less local runner can dispatch a
      ``sandbox_agent`` node;
    - **executor_missing**: no MXC executor on this host - an informational pass
      (Docker/E2B remain the execution path), never a silent claim of support;
    - **executor_unusable**: an executor resolved but its probe failed - a
      FAILURE, because a broken executor is a real fault, not an absence.
    """
    probe = probes.local_runner_status
    if probe is None:
        return CheckResult(_CHECK_LOCAL_RUNNER, True, "local OS-sandbox probe not wired — check skipped")
    try:
        status = probe()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning("local_runner_status probe failed", exc_info=True)
        return CheckResult(_CHECK_LOCAL_RUNNER, False, f"local OS-sandbox probe failed: {type(exc).__name__}")
    state = getattr(status, "state", "executor_missing")
    detail = getattr(status, "detail", "")
    if state == "available":
        return CheckResult(_CHECK_LOCAL_RUNNER, True, f"OS-sandboxed local runner available ({detail})")
    if state == "executor_unusable":
        return CheckResult(_CHECK_LOCAL_RUNNER, False, f"OS-sandbox executor is unusable: {detail}")
    return CheckResult(
        _CHECK_LOCAL_RUNNER,
        True,
        "no OS-sandbox executor on this host — sandbox nodes run on Docker or E2B only (install the MXC executor to enable the OS-sandboxed local runner)",
    )


_CHECKS: tuple[Callable[[Path, Any, DoctorProbes], CheckResult], ...] = (
    check_data_dir,
    check_ports,
    check_postgres,
    check_redis,
    check_migrations,
    check_cwd_env_influence,
    check_privileges,
    check_secrets_permissions,
    check_acl_permissions,
    check_ambient_pg_env,
    check_settings_source,
    check_cloud_sync_root,
    check_service_identity,
    check_memory_headroom,
    check_bundle_versions,
    check_bundled_binaries,
    check_port_collisions,
    check_install_shadows,
    check_degraded,
    check_tls_expiry,
    check_stale_backup,
    check_provider_reachability,
    check_runner_workspace_network,
    check_local_runner,
)

# crash-time check names must match the names the checks themselves emit.
_CRASH_NAMES: dict[str, str] = {
    "check_data_dir": _CHECK_DATA_DIR,
    "check_ports": "ports",
    "check_postgres": "postgres",
    "check_redis": "redis",
    "check_migrations": "migrations",
    "check_cwd_env_influence": _CHECK_ENV_INFLUENCE,
    "check_privileges": "privileges",
    "check_secrets_permissions": _CHECK_SECRETS_PERMISSIONS,
    "check_acl_permissions": _CHECK_ACL_PERMISSIONS,
    "check_ambient_pg_env": _CHECK_AMBIENT_PG_ENV,
    "check_settings_source": _CHECK_SETTINGS_SOURCE,
    "check_cloud_sync_root": _CHECK_CLOUD_SYNC_ROOT,
    "check_service_identity": "service",
    "check_memory_headroom": "memory",
    "check_bundle_versions": _CHECK_BUNDLE_VERSION,
    "check_bundled_binaries": "binaries",
    "check_port_collisions": _CHECK_PORT_COLLISIONS,
    "check_install_shadows": _CHECK_INSTALL_SHADOWS,
    "check_degraded": "degraded",
    "check_tls_expiry": "tls",
    "check_stale_backup": _CHECK_STALE_BACKUP,
    "check_provider_reachability": _CHECK_PROVIDER_REACHABILITY,
    "check_runner_workspace_network": _CHECK_RUNNER_NETWORK,
    "check_local_runner": _CHECK_LOCAL_RUNNER,
}

_KIND_CHECK_NAME = "state-integrity"


# ---------------------------------------------------------------------------
# Default probes (the real launcher runtime wiring)
# ---------------------------------------------------------------------------


def _build_composed_config(data_dir: Path, state: Any) -> dict[str, str]:
    """Parse the secrets file and compose config from state + secrets.

    READ-ONLY: never creates or rewrites data-dir artefacts.
    """
    from farna.launcher import secrets_file as secrets_file_module
    from farna.launcher.config_source import compose_config
    from farna.launcher.secrets_file import SecretsFileError

    if state is None:
        return {}
    try:
        secrets = secrets_file_module._parse((data_dir / _SECRETS_FILENAME).read_bytes())
        return compose_config(state, secrets)
    except (SecretsFileError, OSError):
        return {}


def _owner_admin_urls(admin_url: str) -> list[str]:
    """The canonical admin URL followed by the pre-FAR-2570 legacy-owner fallback.

    A native install upgraded in place still has the legacy ``modulo`` owner
    role until the launcher's next boot adopts it (renames it to
    ``farna_control``). The doctor is READ-ONLY, so it probes the canonical
    role first and falls back to the legacy name instead of performing the
    rename itself — it must be able to report on a cluster whose next boot has
    not happened yet.
    """
    from urllib.parse import urlsplit, urlunsplit

    from farna.db.url_utils import LEGACY_OWNER_ROLE, OWNER_ROLE

    parts = urlsplit(admin_url)
    userinfo, sep, hostport = parts.netloc.rpartition("@")
    if not sep:
        return [admin_url]
    username, colon, password = userinfo.partition(":")
    if username != OWNER_ROLE:
        return [admin_url]
    legacy_url = urlunsplit(parts._replace(netloc=f"{LEGACY_OWNER_ROLE}{colon}{password}@{hostport}"))
    return [admin_url, legacy_url]


async def _connect_owner(admin_url: str) -> Any:
    """Connect as the cluster OWNER, falling back once to the legacy role.

    The canonical owner (``farna_control``) is tried first. When that connect
    is rejected the pre-FAR-2570 legacy owner (``modulo``) is tried — its
    rename happens on the next boot, and the doctor must still report on a
    not-yet-adopted cluster. Both rejection codes must trigger the fallback:
    under ``initdb --auth=scram-sha-256`` an ABSENT role is reported as
    ``28P01`` invalid password, not ``28000`` invalid authorization, so
    re-raising ``InvalidPasswordError`` early would make the legacy fallback
    unreachable for exactly the cluster it exists for. When neither name is
    accepted the last auth error is surfaced (the secrets file matches neither
    role).
    """
    import asyncpg  # asyncpg does not publish a py.typed marker

    from farna.db.bootstrap_role import _asyncpg_admin_connect

    candidates = _owner_admin_urls(admin_url)
    last_exc: Exception | None = None
    for candidate in candidates:
        dsn, ssl_arg = _asyncpg_admin_connect(candidate)
        try:
            return await asyncpg.connect(dsn, ssl=ssl_arg, timeout=5)
        except asyncpg.InvalidAuthorizationSpecificationError as exc:
            # ``InvalidPasswordError`` subclasses this, so both 28P01 (absent
            # role under scram) and 28000 are handled here.
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _probe_postgres_admin(composed: dict[str, str]) -> None:
    """Admin probe: raise when the bundled Postgres is not reachable."""
    admin_url = composed.get("DATABASE_ADMIN_URL") or ""
    if not admin_url:
        raise RuntimeError("no composed DATABASE_ADMIN_URL (state/secrets unavailable)")

    async def _go() -> None:
        conn = await _connect_owner(admin_url)
        try:
            await conn.fetchval("SELECT 1")
        finally:
            await conn.close()

    asyncio.run(_go())


def _probe_role_posture_violations(composed: dict[str, str]) -> list[str]:
    """Role-posture probe: the bootstrap role allow-list violations."""
    admin_url = composed.get("DATABASE_ADMIN_URL") or ""
    app_url = composed.get("DATABASE_URL") or ""
    if not admin_url or not app_url:
        raise RuntimeError("no composed database URLs (state/secrets unavailable)")
    from farna.db.bootstrap_role import _find_allow_list_violations, _parse_role

    async def _go() -> list[str]:
        conn = await _connect_owner(admin_url)
        try:
            return list(await _find_allow_list_violations(conn, _parse_role(app_url)))
        finally:
            await conn.close()

    return asyncio.run(_go())


def _probe_redis_ping(redis_port: int, redis_url: str) -> None:
    """Redis probe: raise when ping/auth fails on the configured port."""
    if not redis_url:
        raise RuntimeError("no composed REDIS_URL (state/secrets unavailable)")
    import redis

    client = redis.Redis(
        host="127.0.0.1",
        port=redis_port,
        password=_password_from_url(redis_url),
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    if not client.ping():
        raise RuntimeError("redis PING failed")


def _probe_db_migrations_at_head(composed: dict[str, str]) -> bool:
    """Migration probe: True when the DB is at the alembic head."""
    database_url = composed.get("DATABASE_URL") or ""
    if not database_url:
        raise RuntimeError("no composed DATABASE_URL (state/secrets unavailable)")

    from farna.db.health_checks import db_is_at_migration_head

    async def _go() -> bool:
        from sqlalchemy.ext.asyncio import create_async_engine

        from farna.db.url_utils import split_engine_sslmode

        # FAR-1440: the composed DATABASE_URL preserves ``sslmode`` end to
        # end, so translate it before building the probe engine — the raw
        # URL raises TypeError at first connect on a TLS deploy, which the
        # doctor would misreport as "not at head".
        engine_url, ssl_arg = split_engine_sslmode(database_url)
        connect_args: dict[str, Any] = {"ssl": ssl_arg} if ssl_arg is not None else {}
        engine = create_async_engine(engine_url, connect_args=connect_args)
        try:
            return bool(await db_is_at_migration_head(engine))
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def _build_database_probes(
    composed: dict[str, str],
    redis_port: int,
    redis_url: str,
) -> tuple[
    Callable[[], None],
    Callable[[], list[str]],
    Callable[[], None],
    Callable[[], bool],
]:
    """Return (probe_postgres, role_violations, probe_redis, migrations_at_head).

    Each probe reads from the pre-composed config dict and raises on failure;
    the composed config / ports are bound here so the returned callables take
    no arguments.
    """
    return (
        partial(_probe_postgres_admin, composed),
        partial(_probe_role_posture_violations, composed),
        partial(_probe_redis_ping, redis_port, redis_url),
        partial(_probe_db_migrations_at_head, composed),
    )


# ---------------------------------------------------------------------------
# System probes — data-driven registry
# ---------------------------------------------------------------------------
#
# Every system probe is a module-level function whose FIRST argument is the
# doctor's data dir (bound once by ``_build_system_probes``; probes that do
# not read it name it ``_data_dir`` — the uniform signature is what lets the
# registry bind them all identically). The remaining parameters, if any, are
# supplied at call time by the check (e.g. ``cloud_sync_hit(root)``).

# A registered system probe: data dir first, any call-time arguments after.
_SystemProbe = Callable[..., Any]

# (name, probe) pairs, in registration order — append, never reorder or
# rename: ``_build_system_probes`` keys its bound probes by these names and
# its return tuple (the shape ``default_probes`` unpacks) must name each one.
_PROBE_REGISTRY: list[tuple[str, _SystemProbe]] = []


def _register_probe(name: str, probe: _SystemProbe) -> None:
    """Register *probe* under *name* in ``_PROBE_REGISTRY``.

    Fails loud on a duplicate name: ``_build_system_probes`` keys bound
    probes by name, so a duplicate would silently shadow its predecessor.
    """
    if any(existing == name for existing, _ in _PROBE_REGISTRY):
        raise ValueError(f"duplicate system-probe name: {name!r}")
    _PROBE_REGISTRY.append((name, probe))


def _probe_ambient_env_names(_data_dir: Path) -> list[str]:
    from farna.launcher.env_safety import AMBIENT_SERVICE_URL_VARS, _is_scrubbed

    source = dict(os.environ)
    hostile = {name for name in source if _is_scrubbed(name)}
    hostile.update(name for name in AMBIENT_SERVICE_URL_VARS if source.get(name))
    return sorted(name for name in hostile if source.get(name))


def _probe_available_memory_bytes(_data_dir: Path) -> int | None:
    try:
        # psutil ships types on some installs (typeshed) and is untyped on
        # others, so this ignore is required by CI and unused locally —
        # `unused-ignore` keeps both environments green.
        import psutil  # type: ignore[import-untyped, unused-ignore]

        return int(psutil.virtual_memory().available)
    except Exception as exc:  # psutil unavailable: fall through to /proc (honest None)
        _log.warning("doctor.memory_psutil_unavailable reason=%r", exc)
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except Exception:
        return None
    return None


def _probe_data_dir_pg_version(data_dir: Path) -> str | None:
    version_path = data_dir / PGDATA_DIRNAME / "PG_VERSION"
    try:
        return version_path.read_text(encoding="ascii").strip() if version_path.is_file() else None
    except OSError:
        return None


def _probe_bundle_pg_version(_data_dir: Path) -> str | None:
    from farna.launcher.entry import resolve_bin_dir

    binary = resolve_bin_dir() / ("postgres.exe" if sys.platform == "win32" else "postgres")
    if not binary.is_file():
        return None
    try:
        result = subprocess.run(  # noqa: S603 — argv fully pinned
            [str(binary), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # "postgres (PostgreSQL) 16.4 (Ubuntu ...)" -> "16.4"
    for token in result.stdout.split():
        if token and token[0].isdigit() and "." in token:
            return token
    return None


def _probe_installed_bundle_pg_version(data_dir: Path) -> str | None:
    from farna.launcher.supervisor import RUNTIME_FILENAME, _read_manifest_fields

    extra = _read_manifest_fields(data_dir / RUNTIME_FILENAME).get("extra")
    if not isinstance(extra, dict):
        return None
    version = extra.get("installed_bundle_pg_version")
    return version if isinstance(version, str) else None


def _probe_bundled_binaries(_data_dir: Path) -> list[Path]:
    from farna.launcher.entry import REQUIRED_BUNDLED_BINARIES, resolve_bin_dir

    bin_dir = resolve_bin_dir()
    suffix = ".exe" if sys.platform == "win32" else ""
    return [bin_dir / f"{name}{suffix}" for name in REQUIRED_BUNDLED_BINARIES if (bin_dir / f"{name}{suffix}").is_file()]


def _probe_cloud_sync_hit(_data_dir: Path, root: Path) -> str | None:
    current = root
    for _depth in range(5):
        for marker in CLOUD_SYNC_VENDOR_MARKERS:
            if marker in current.name.lower():
                return f"{current} (matched cloud-sync marker {marker!r})"
        if current.parent == current:
            break
        current = current.parent
    return None


def _probe_modulo_on_path(_data_dir: Path) -> str | None:
    return shutil.which("modulo")


def _probe_install_root(_data_dir: Path) -> str | None:
    return str(Path(sys.executable).parent)


def _probe_second_install_hint(data_dir: Path) -> str | None:
    siblings = [sibling for sibling in data_dir.parent.iterdir() if sibling.is_dir() and sibling != data_dir and (sibling / "state.json").is_file() and (sibling / _SECRETS_FILENAME).is_file()]
    if not siblings:
        return None
    return f"a second native install lives at {siblings[0]} — two launcher data dirs can shadow each other's state; confirm which install you are operating"


@lru_cache(maxsize=1)
def _registered_system_probes() -> list[tuple[str, _SystemProbe]]:
    """Populate and return ``_PROBE_REGISTRY``, once, on first use.

    Lazy by design: registration runs on the first call, not at import time,
    so importing this module executes no code (the architecture suite forbids
    module-level calls). ``_build_system_probes`` calls this before keying its
    bound probes by name. Registration order mirrors the tuple
    ``_build_system_probes`` returns; the exact names/order are locked by
    test_probe_registry_names_and_order.
    """
    _register_probe("ambient_env_names", _probe_ambient_env_names)
    _register_probe("available_memory_bytes", _probe_available_memory_bytes)
    _register_probe("data_dir_pg_version", _probe_data_dir_pg_version)
    _register_probe("bundle_pg_version", _probe_bundle_pg_version)
    _register_probe("installed_bundle_pg_version", _probe_installed_bundle_pg_version)
    _register_probe("bundled_binaries", _probe_bundled_binaries)
    _register_probe("cloud_sync_hit", _probe_cloud_sync_hit)
    _register_probe("modulo_on_path", _probe_modulo_on_path)
    _register_probe("install_root", _probe_install_root)
    _register_probe("second_install_hint", _probe_second_install_hint)
    return _PROBE_REGISTRY


def _build_system_probes(
    data_dir: Path,
) -> tuple[
    Callable[[], list[str]],
    Callable[[], int | None],
    Callable[[], str | None],
    Callable[[], str | None],
    Callable[[], str | None],
    Callable[[], list[Path]],
    Callable[[Path], str | None],
    Callable[[], str | None],
    Callable[[], str | None],
    Callable[[], str | None],
]:
    """Bind every registered system probe to *data_dir*.

    Built from ``_registered_system_probes()`` (the registry is populated
    lazily on first use, never at import time); the returned tuple's order is
    the contract ``default_probes`` unpacks positionally: ambient_env_names,
    available_memory_bytes, data_dir_pg_version, bundle_pg_version,
    installed_bundle_pg_version, bundled_binaries, cloud_sync_hit,
    modulo_on_path, install_root, second_install_hint.
    """
    probes = {name: partial(probe, data_dir) for name, probe in _registered_system_probes()}
    return (
        probes["ambient_env_names"],
        probes["available_memory_bytes"],
        probes["data_dir_pg_version"],
        probes["bundle_pg_version"],
        probes["installed_bundle_pg_version"],
        probes["bundled_binaries"],
        probes["cloud_sync_hit"],
        probes["modulo_on_path"],
        probes["install_root"],
        probes["second_install_hint"],
    )


def _probe_data_dir_writable(root: Path) -> None:
    probe_path = root / f".doctor-write-probe-{os.getpid()}"
    probe_path.write_text("ok", encoding="utf-8")
    probe_path.unlink()


def _effective_uid() -> int | None:
    return os.getuid() if hasattr(os, "getuid") else None


def _probe_username_of_uid(uid: int) -> str | None:
    # sys.platform (not os.name) so mypy narrows the non-Windows branch:
    # the stdlib `pwd` module has no attributes in typeshed on win32, and
    # `warn_unused_ignores` (strict) forbids a platform-specific type:ignore.
    if sys.platform == "win32":
        return None  # Deferred P3: Windows SID account mapping
    try:
        import pwd
    except ImportError:
        return None
    try:
        # getattr - not a direct attribute access (`pwd.getpwuid`): typeshed
        # exposes pwd only on POSIX, so the direct bind fails mypy on
        # Windows builds while CI's Linux run has the full module.
        record: Any = getattr(pwd, "getpwuid")(uid)  # noqa: B009 - see comment
        name = getattr(record, "pw_name", None)
        return str(name) if name else None
    except KeyError:
        return None


def _probe_file_owner(path: Path) -> str | None:
    if not path.exists():
        return None
    return _probe_username_of_uid(path.stat().st_uid)


def _probe_listening_on(port: int) -> list[str] | None:
    """Addresses with a LISTEN socket on *port*, or ``None`` when uninspectable.

    ``[]`` means the platform's socket table was really inspected and holds no
    listener on the port (the ports check then FAILS, exactly as on Linux).
    ``None`` means this host cannot be inspected at all — the check reports an
    honest skip instead of claiming the port is bound. Linux reads
    ``/proc/net/tcp{,6}``; macOS shells out to the system ``lsof``; Windows has
    no listener-table probe wired yet, so it is honestly unknown there.
    """
    if sys.platform == "linux":
        return _parse_listeners_from_proc(port)
    if sys.platform == "darwin":
        return _listener_hosts_via_lsof(port)
    return None  # no listener-table probe on this platform (honest unknown)


def _listener_hosts_via_lsof(port: int) -> list[str] | None:
    """LISTEN hosts on *port* from macOS/BSD ``lsof``; ``None`` when untrusted.

    Returns ``[]`` only when ``lsof`` actually ran and reported no matching
    socket (its exit status for "nothing found"), so a genuine empty result
    still FAILS the ports check. Returns ``None`` — never a silent pass — when
    ``lsof`` is absent, exited for a reason other than "nothing matched", or
    printed rows this parser cannot read. Never raises: a probe failure must
    surface as an unsupported check, not as an exception escape or a pass.
    """
    run = run_lsof_listeners(port, timeout=10)
    if run is None:
        return None
    if run.returncode != 0:
        # lsof exits 1 when it finds no matching open file — a genuine empty
        # result. Any other non-zero status (permission denied, bad option) is
        # untrusted: report unknown, never "nothing is listening".
        return [] if run.returncode == 1 else None
    data_rows = [line for line in run.stdout.splitlines()[1:] if line.strip()]
    hosts: set[str] = set()
    for line in data_rows:
        host = _lsof_listen_host(line, port)
        if host is not None:
            hosts.add(host)
    if data_rows and not hosts:
        # lsof matched something but no row parsed: do not claim "nothing bound".
        return None
    return sorted(hosts)


def _lsof_listen_host(line: str, port: int) -> str | None:
    """The bound host in one ``lsof`` row, or ``None`` if it is not a LISTEN
    socket on *port* (the shared parser owns the row format).
    """
    listener = parse_lsof_listen_row(line, port)
    return listener.host if listener is not None else None


def _probe_launcher_running(data_dir: Path) -> bool:
    from farna.launcher.supervisor import launcher_is_running

    return launcher_is_running(data_dir)


def _probe_env_file_pinned() -> bool:
    from farna.settings import pinned_env_file

    return pinned_env_file() is not None


def _probe_secrets_mode(root: Path) -> int | None:
    # Windows ACL equivalence (icacls) is not implemented; the POSIX stat bits
    # are the P1a source of truth.
    if sys.platform == "win32":
        return None
    secrets_path = root / _SECRETS_FILENAME
    if not secrets_path.is_file():
        return None
    return secrets_path.stat().st_mode & 0o777


def _probe_acl_owner_only(path: Path) -> bool | None:
    """Windows owner-only DACL verdict for *path* (None = not applicable).

    POSIX (and any non-Windows host) enforces 0600 bits instead, so this returns
    ``None`` and the ACL check reports "not applicable". On Windows it reads the
    DACL back through :mod:`farna.launcher.win_acl` and returns ``False`` for a
    widened or inherited DACL (the check then fails), never raising for a
    verdict that is the answer.
    """
    if sys.platform != "win32":
        return None
    if not path.is_file():
        return None
    from farna.launcher import win_acl

    try:
        win_acl.verify_owner_only(path)
    except win_acl.WindowsAclError:
        return False
    return True


def _probe_degraded_reason(data_dir: Path) -> str | None:
    from farna.launcher.supervisor import RUNTIME_FILENAME, read_degraded_reason

    return read_degraded_reason(data_dir / RUNTIME_FILENAME)


def _probe_port_owner_description(port: int) -> str | None:
    owners = _port_owner_descriptions(port)
    return "; ".join(owners) if owners else None


def _probe_last_backup_at(state: Any) -> float | None:
    if state is None or state.last_backup_at is None:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(state.last_backup_at).timestamp()
    except (ValueError, TypeError):
        return None


def _probe_tls_keypair_expiry(data_dir: Path) -> float | None:
    return _tls_keypair_expiry(data_dir)


def _probe_env_value(env_snapshot: dict[str, str], name: str) -> str | None:
    return env_snapshot.get(name)


def _probe_legacy_service_unit() -> bool:
    """True when a pre-rename legacy unit file is still present."""
    from farna.launcher.service import default_legacy_unit_path

    return default_legacy_unit_path().is_file()


def _local_runner_status_probe() -> Any:
    """Run the ONE shared OS-sandbox status function (live probe) for doctor.

    ``use_cache=False`` forces a fresh platform probe of the current executor;
    the vocabulary (available / executor_missing / executor_unusable) is the
    same one the Runners route consumes from ``local_runner_status``.
    """
    from farna.core.runtime_provider.process_sandbox import local_runner_status

    return asyncio.run(local_runner_status(use_cache=False))


def default_probes(data_dir: Path, state: Any) -> DoctorProbes:
    """Build the probe set used by ``run_doctor`` outside unit tests.

    READ-ONLY like ``collect_status``: the secrets file is parsed without the
    create-if-missing behaviour; a doctor run must never create or rewrite
    data-dir artefacts.
    """
    composed = _build_composed_config(data_dir, state)

    # --- Database probes (depend on composed config) ---

    (
        _probe_postgres,
        _probe_role_violations,
        _probe_redis,
        _probe_migrations_at_head,
    ) = _build_database_probes(
        composed,
        redis_port=state.redis_port if state is not None else 0,
        redis_url=composed.get("REDIS_URL") or "",
    )

    # --- System / environment probes ---

    (
        _probe_ambient_env_names,
        _probe_available_memory_bytes,
        _probe_data_dir_pg_version,
        _probe_bundle_pg_version,
        _probe_installed_bundle_pg_version,
        _probe_bundled_binaries,
        _probe_cloud_sync_hit,
        _probe_modulo_on_path,
        _probe_install_root,
        _probe_second_install_hint,
    ) = _build_system_probes(data_dir)

    env_snapshot = dict(os.environ)

    return DoctorProbes(
        disk_free_bytes=lambda root: shutil.disk_usage(str(root)).free,
        assert_writable=_probe_data_dir_writable,
        listening_on=_probe_listening_on,
        probe_postgres=_probe_postgres,
        role_violations=_probe_role_violations,
        probe_redis=_probe_redis,
        migrations_at_head=_probe_migrations_at_head,
        effective_uid=_effective_uid,
        username_of_uid=_probe_username_of_uid,
        file_owner=_probe_file_owner,
        secrets_mode=_probe_secrets_mode,
        acl_owner_only=_probe_acl_owner_only,
        ambient_env_names=_probe_ambient_env_names,
        env_value=partial(_probe_env_value, env_snapshot),
        service_installed=lambda: False,  # FAR-674's service registry is not landed yet
        service_legacy_unit=_probe_legacy_service_unit,
        available_memory_bytes=_probe_available_memory_bytes,
        data_dir_pg_version=_probe_data_dir_pg_version,
        bundle_pg_version=_probe_bundle_pg_version,
        installed_bundle_pg_version=_probe_installed_bundle_pg_version,
        bundled_binaries=_probe_bundled_binaries,
        cloud_sync_hit=_probe_cloud_sync_hit,
        modulo_on_path=_probe_modulo_on_path,
        install_root=_probe_install_root,
        second_install_hint=_probe_second_install_hint,
        degraded_reason=partial(_probe_degraded_reason, data_dir),
        port_owner_description=_probe_port_owner_description,
        last_backup_at=partial(_probe_last_backup_at, state),
        tls_expiry=partial(_probe_tls_keypair_expiry, data_dir),
        provider_reachability=partial(_provider_reachability_probe, data_dir, state),
        cwd_env_file=_cwd_env_file(),
        env_file_pinned=_probe_env_file_pinned,
        launcher_running=partial(_probe_launcher_running, data_dir),
        runner_workspace_network=_runner_workspace_network_probe,
        runner_mediated_network=_runner_mediated_network_probe,
        runner_mediator_health=_runner_mediator_health_probe,
        local_runner_status=_local_runner_status_probe,
    )


def _password_from_url(redis_url: str) -> str:
    from urllib.parse import unquote, urlparse

    return unquote(urlparse(redis_url).password or "")


def _cwd_env_file() -> Path | None:
    candidate = Path.cwd() / ".env"
    return candidate if candidate.exists() else None


def _listen_hosts_in_table(proc_path: Path, family: int, port: int) -> set[str]:
    """Addresses with a LISTEN socket on *port* in one /proc net table."""
    hosts: set[str] = set()
    for row in read_proc_listen_rows(proc_path, port, family=family):
        try:
            hosts.add(_decode_proc_address(row.address_hex, family))
        except (ValueError, OSError):
            continue
    return hosts


def _listen_hosts_on_port(port: int) -> list[str]:
    """Every address with a LISTEN socket on *port* (Linux /proc; sorted)."""
    hosts: set[str] = set()
    for proc_path, family in ((Path("/proc/net/tcp"), socket.AF_INET), (Path("/proc/net/tcp6"), socket.AF_INET6)):
        hosts.update(_listen_hosts_in_table(proc_path, family, port))
    return sorted(hosts)


def _parse_listeners_from_proc(port: int) -> list[str]:
    """LISTEN sockets on *port* from /proc/net{,6}/tcp (Linux only)."""
    return _listen_hosts_on_port(port)


# Kept as a module attribute because tests and callers reach for the historic
# ``doctor._decode_proc_address``; the decoder itself is the shared one.
_decode_proc_address = decode_proc_address


def _port_owner_descriptions(port: int) -> list[str]:
    """Describe FOREIGN owners of *port*, or [] when none are detected.

    The bundled launcher binds its PG/Redis/API only on loopback, so a LISTEN
    socket on any non-loopback address is a genuine collision owner — a system
    service, a docker-compose stack sharing the host, or a second install bound
    to ``0.0.0.0``. Off-Linux the audit honestly returns no owners (the check
    then reports the loopback-only honest pass). This is a real probe, not a
    stub: it actually inspects the kernel socket table (no silent pass).
    """
    if sys.platform != "linux":
        return []
    foreign_hosts = [host for host in _listen_hosts_on_port(port) if host.lower() not in LOOPBACK_HOSTS]
    return [f"foreign service bound to {host}" for host in foreign_hosts]


def _tls_keypair_expiry(data_dir: Path) -> float | None:
    """Epoch seconds of the data-dir TLS keypair's earliest notAfter, or None.

    The keypair (when present) lives under ``<data_dir>/tls``. Returns the
    earliest notAfter across the PEM certificates found there, so a keypair that
    exists drives ``check_tls_expiry`` instead of an always-skip stub. No
    keypair (or no ``cryptography``) honestly returns None.
    """
    tls_dir = data_dir / "tls"
    if not tls_dir.is_dir():
        return None
    try:
        from cryptography import x509
    except ImportError:
        return None
    expiries: list[float] = []
    for path in sorted(tls_dir.iterdir()):
        if not path.is_file():
            continue
        try:
            certs = x509.load_pem_x509_certificates(path.read_bytes())
        except (ValueError, OSError) as exc:
            _log.debug("doctor.tls_cert_parse_failed path=%s error=%r", path, exc)
            continue
        for cert in certs:
            try:
                expiries.append(cert.not_valid_after_utc.timestamp())
            except Exception as exc:
                _log.debug("doctor.tls_cert_expiry_failed path=%s error=%r", path, exc)
                continue
    if not expiries:
        return None
    return min(expiries)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _load_state_readonly(data_dir: Path) -> tuple[Any, str | None]:
    """(state, error) — read-only; a missing/unverifiable state is an error, not a crash."""
    from farna.launcher.secrets_file import SecretsFileError, _parse
    from farna.launcher.state import STATE_FILENAME, StateIntegrityError, StateVersionError, load_state

    secrets_path = data_dir / _SECRETS_FILENAME
    if not secrets_path.exists():
        return None, "data dir is not initialized (no secrets file) — run `farna-control start` first"
    try:
        secrets = _parse(secrets_path.read_bytes())
    except (SecretsFileError, OSError) as exc:
        return None, f"secrets file unreadable: {exc}"
    try:
        return load_state(data_dir / STATE_FILENAME, secrets.state_hmac_key), None
    except (StateIntegrityError, StateVersionError) as exc:
        return None, f"state.json unreadable: {exc}"
    except FileNotFoundError:
        return None, f"no {STATE_FILENAME} in {data_dir} — run `farna-control start` first"


def _state_problem_kind(data_dir: Path, state_error: str | None) -> str | None:
    """DISTINCT classification for the state-integrity reporting.

    Kinds: ``None`` ok; ``missing`` (uninitialized — exit-code 3); ``corrupt``
    (state.json torn/unparseable/foreign envelope); ``hmac-mismatch``
    (tampered or keyed by a foreign secrets HMAC key); ``secrets-unreadable``
    (the 0600 secrets file itself is torn); ``schema-version`` (the
    lifecycle downgrade/upgrade boundary).
    """
    if state_error is None:
        return None
    from farna.launcher.state import STATE_FILENAME

    if "secrets file unreadable" in state_error:
        return "secrets-unreadable"
    if not (data_dir / _SECRETS_FILENAME).exists():
        return "missing"
    if "state.json unreadable" in state_error or f"no {STATE_FILENAME}" in state_error:
        # A MISSING state.json (secrets present) is uninitialized, while a
        # torn/garbage file is corrupt — distinguish so a missing file does not
        # print the misleading "state.json is CORRUPT (torn write)" language.
        if "No such file" in state_error:
            return "missing"
        return "corrupt"
    if "HMAC verification" in state_error:
        return "hmac-mismatch"
    if "schema_version" in state_error:
        return "schema-version"
    return "corrupt"


# ---------------------------------------------------------------------------
# --fix (orphan cleanup + port re-assignment guidance)
# ---------------------------------------------------------------------------


def apply_fixes(data_dir: Path) -> list[str]:
    """Apply the doctor's FIX actions; return what was done as short lines.

    Orphan cleanup reuses the supervisor's boot-time reconciliation over the
    bundled pgdata (a stale ``postmaster.pid`` is removed ONLY when provably
    not a live postgres; stale per-boot Redis confs and initdb temp debris
    are swept). A LIVE postgres still holding its pidfile is a hard refusal
    surfaced as a RuntimeError — we never race another postmaster. Port
    re-assignment is printed as documented guidance, never auto-edited:
    state.json ports are launcher-owned.
    """
    from farna.launcher.entry import PGDATA_DIRNAME
    from farna.launcher.supervisor import LauncherError, reconcile_orphans

    actions: list[str] = []
    pgdata = data_dir / PGDATA_DIRNAME
    try:
        action = reconcile_orphans(pgdata)
    except LauncherError as exc:
        raise RuntimeError(f"refused: {exc}; stop the postgres that owns the pidfile (via its owner first), then re-run `farna-control doctor --fix`") from exc
    if action is None:
        actions.append("no orphan debris found (nothing swept)")
    else:
        actions.append(f"orphan cleanup: {action}")
    if (data_dir / "state.json").exists():
        actions.append("port re-assignment: colliding ports are launcher-owned state — free the colliding user, or hand-edit state.json's *_port fields (documented edit) while the launcher is stopped")
    return actions


def run_doctor(
    data_dir: Path,
    *,
    as_json: bool = False,
    probes: DoctorProbes | None = None,
    fix: bool = False,
    sink: Callable[[str], Any] | None = None,
) -> int:
    """Run every check and emit the report (human table or --json).

    Returns the documented exit code (see the module docstring): 0 healthy,
    1 unhealthy, 2 degraded (warnings only), 3 uninitialized. ``fix=True``
    applies orphan cleanup first and retakes the checks; ``sink`` (default
    print) receives every output line — used by ``--report`` to capture the
    doctor output without a subprocess.
    """
    emit = sink if sink is not None else _print_line
    if fix:
        for action in apply_fixes(data_dir):
            emit(action)
    state, state_error = _load_state_readonly(data_dir)
    state_kind = _state_problem_kind(data_dir, state_error)
    built = probes if probes is not None else default_probes(data_dir, state)
    results: list[CheckResult] = []
    if state_error:
        info = f"state unavailable: {state_error}"
        results.append(CheckResult(_KIND_CHECK_NAME, False, _state_integrity_detail(state_error, state_kind)))
        results.extend(CheckResult(name, False, info) for name in ("ports", "postgres", "redis", "migrations"))
    for check in _CHECKS:
        try:
            results.append(check(data_dir, state, built))
        except Exception as exc:
            # `callable_label`, not `check.__name__`: a check is only known to be
            # callable, so a callable object / partial has no `__name__` and the
            # read would raise AttributeError from inside this handler — losing
            # the crash report and aborting the whole doctor run.
            check_name = callable_label(check)
            name = _CRASH_NAMES.get(check_name, check_name.removeprefix("check_"))
            results.append(CheckResult(name, False, f"check crashed: {exc}"))
    if not results:  # noqa: SIM108 — guard all() on empty iterable (semgrep all-empty-iterable)
        healthy = False
    else:
        healthy = all(result.ok for result in results)
    exit_code = _exit_code_for(healthy=healthy, results=results, state_kind=state_kind)
    if as_json:
        import json

        emit(json.dumps(_payload_json(data_dir, healthy, results, exit_code), indent=2, sort_keys=True))
    else:
        _print_report(data_dir, results, healthy, emit)
    return exit_code


def _state_integrity_detail(state_error: str, kind: str | None) -> str:
    """Distinct corrupt vs HMAC-mismatch language for the state-integrity check."""
    if kind == "hmac-mismatch":
        return f"state.json fails HMAC verification (tampered, truncated, or written by a different install's secrets key) — restore the secrets file, or reset the data dir. {state_error}"
    if kind == "corrupt":
        return f"state.json is CORRUPT (torn write or not an HMAC envelope) — restore from backup or reset the data dir. {state_error}"
    return state_error


def _exit_code_for(
    *,
    healthy: bool,
    results: list[CheckResult],
    state_kind: str | None,
) -> int:
    """Map health/warnings/uninitialized onto the documented doctor exit codes."""
    if state_kind == "missing":
        return EXIT_UNINITIALIZED
    if not healthy:
        return EXIT_UNHEALTHY
    if any(result.ok and result.warning for result in results):
        return EXIT_DEGRADED
    return EXIT_HEALTHY


def _print_line(text: str) -> None:
    print(text)  # noqa: T201 — CLI output


def _payload_json(data_dir: Path, healthy: bool, results: list[CheckResult], exit_code: int) -> dict[str, Any]:
    return {
        "data_dir": str(data_dir),
        "healthy": healthy,
        "exit_code": exit_code,
        "checks": [{"name": result.name, "ok": result.ok, "warning": result.warning, "detail": result.detail} for result in results],
    }


def _print_report(data_dir: Path, results: list[CheckResult], healthy: bool, emit: Callable[[str], Any]) -> None:
    emit(f"farna-control doctor — data dir: {data_dir}")
    width = max(len(result.name) for result in results)
    for result in results:
        if not result.ok:
            status = "FAIL"
        elif result.warning:
            status = "warn"
        else:
            status = "ok  "
        emit(f"  [{status}] {result.name:<{width}}  {result.detail}")
    if healthy:
        warn_names = sorted({r.name for r in results if r.ok and r.warning})
        if warn_names:
            emit(f"degraded: {len(warn_names)} warning(s): {', '.join(warn_names)} — nothing is failing, yet")
        else:
            emit("healthy: all checks passed")
    else:
        failed = [result.name for result in results if not result.ok]
        emit(f"unhealthy: {len(failed)} failing check(s): {', '.join(failed)}")
