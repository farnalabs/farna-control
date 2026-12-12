"""initdb orchestration for the bundled PostgreSQL (ADR 031 Decision 8).

Rules enforced here, all locked by tests:

* FIXED ``-U`` bootstrap role name (:data:`BOOTSTRAP_USERNAME`, the cluster
  OWNER / migration role) — NEVER the OS username, and NEVER the application
  role. ``initdb`` always makes its ``-U`` role a Postgres SUPERUSER, so this
  role may only own the schema and run DDL: the application connects as
  ``farna_control_app`` (NOSUPERUSER, NOBYPASSRLS — see
  ``farna.db.url_utils``). Composing the app URL with this role is the
  FAR-2570 regression: the app then ran as a superuser, RLS was bypassed, and
  the boot-time role-posture assertion failed.
* Locale pinned to ``C.UTF-8`` on POSIX. Windows PostgreSQL has no
  ``C.UTF-8`` locale name, so the Windows arm pins the portable ``C`` locale
  AND an explicit ``UTF8`` encoding (a Windows build otherwise derives the
  cluster encoding from the console code page, which can yield SQL_ASCII).
  Both arms are built by :func:`initdb_argv` from the single
  :func:`farna.launcher.platform.initdb_locale` seam (FAR-2346).
* initdb runs into a fresh temp dir inside the data-dir parent and the
  result is moved into place with an atomic rename that FAILS if the target
  exists — a kill mid-bootstrap can therefore never leave a half-initialised
  ``pgdata`` behind. Stale temp dirs from a killed attempt are swept on the
  next run (single-launcher ownership; ADR 031 Decision 5).
* NEVER initdb over a non-empty directory: missing ``PG_VERSION`` plus
  non-empty content means a corrupt/interrupted cluster — refuse with a
  clear error, never re-init over it.
* Every bundled-binary invocation goes through :func:`_run_command` with
  fully pinned arguments: initdb pins --pgdata/--username/--locale (it has
  no endpoint to bind); the postmaster builder pins --pgdata=/-h/-p and is
  consumed by the slice-2 serving step.

Deterministic test seam: setting ``FARNA_CONTROL_TEST_PAUSE_AT`` to a registered
gate name makes :func:`bootstrap_pgdata` print ``PAUSED:<gate>`` to stdout
and block reading stdin. Tests SIGKILL or resume the process from that exact
point — no timing-based kills. A value that is not a registered gate name
refuses the bootstrap (the seam must never fire by accident).
"""

import os
import secrets as _secrets
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from farna.db.url_utils import LEGACY_OWNER_ROLE, OWNER_ROLE
from farna.launcher.platform import binary_name, initdb_locale, is_windows

# The cluster OWNER / migration role initdb creates (and makes a superuser).
# Imported from the single role-name definition so it can never drift from the
# role the launcher puts in ``DATABASE_ADMIN_URL``.
BOOTSTRAP_USERNAME = OWNER_ROLE
INITDB_LOCALE = "C.UTF-8"
PG_VERSION_FILE = "PG_VERSION"

# Registered pause gates (consumed via the FARNA_CONTROL_TEST_PAUSE_AT env var).
GATE_INITDB_PRE_RENAME = "initdb_pre_rename"

_TMP_DIR_PREFIX = ".initdb-tmp-"
_PWFILE_PREFIX = ".initdb-pwfile-"

_PAUSE_ENV_VAR = "FARNA_CONTROL_TEST_PAUSE_AT"

# Registered pause gates: FARNA_CONTROL_TEST_PAUSE_AT is a test-only seam; any other
# value is a stale leak from a developer shell and must fail the boot loudly.
_REGISTERED_GATES = frozenset({GATE_INITDB_PRE_RENAME})

# The launcher-owned public surface (bootstrap_pgdata + the argv builders are
# consumed by the slice-2 serving step; vulture's dead-code gate special-cases
# __all__).
__all__ = [
    "BOOTSTRAP_USERNAME",
    "GATE_INITDB_PRE_RENAME",
    "INITDB_LOCALE",
    "InitdbError",
    "adopt_legacy_owner_role",
    "assert_supported_platform",
    "bootstrap_pgdata",
    "initdb_argv",
    "postgres_server_argv",
    "validate_target_dir",
]


class InitdbError(RuntimeError):
    """Raised when the bundled-cluster bootstrap cannot proceed safely."""


def _binary(bin_dir: Path, name: str) -> str:
    """Resolve a bundled binary path using the platform executable suffix."""
    return str(bin_dir / binary_name(name))


def _run_command(argv: list[str]) -> None:
    """Execute a bundled binary. The single seam every invocation goes through.

    Kept module-level so tests (and the subprocess-based SIGKILL test
    driver) can substitute a recorder without executing real binaries.
    A non-zero exit is surfaced as :class:`InitdbError` carrying the exit
    code (never a bare CalledProcessError leaking past the launcher).
    """
    try:
        subprocess.run(argv, check=True)  # noqa: S603 — argv is fully constructed here
    except subprocess.CalledProcessError as exc:
        raise InitdbError(f"bundled binary {argv[0]} failed with exit code {exc.returncode}") from exc


def _pause_at(gate: str) -> None:
    """Deterministic mid-bootstrap pause for tests (never active in production).

    Active only when ``FARNA_CONTROL_TEST_PAUSE_AT`` equals *gate*. Prints a
    ``PAUSED:<gate>`` marker line and then blocks on stdin — the parent test
    blocks on readline (no timing), then either writes a line to resume or
    SIGKILLs the process at exactly this point.
    """
    if os.environ.get(_PAUSE_ENV_VAR) != gate:
        return
    print(f"PAUSED:{gate}", flush=True)  # noqa: T201 — the parent test reads this line
    sys.stdin.readline()


def validate_target_dir(pgdata: Path) -> None:
    """Refuse any target that is not a missing path or a truly empty dir.

    * missing → fresh install, proceed.
    * existing empty dir → proceed.
    * existing dir WITH ``PG_VERSION`` → already an initialised cluster;
      re-initdb over it is forbidden (ADR 031 Decision 8).
    * existing NON-EMPTY dir WITHOUT ``PG_VERSION`` → corrupt/interrupted
      content; refuse with a clear error instead of guessing.

    Hidden/dot entries count as content — a dotfiles-only directory is NOT
    empty (the sweep prefixes live in the parent, so nothing legitimate
    ever leaves a dot entry inside a fresh pgdata target).
    """
    if not pgdata.exists():
        return
    if not pgdata.is_dir():
        raise InitdbError(f"Refusing to initdb: {pgdata} exists and is not a directory")
    entries = list(pgdata.iterdir())
    if not entries:
        return
    if (pgdata / PG_VERSION_FILE).exists():
        raise InitdbError(f"Refusing to initdb: {pgdata} already contains an initialised cluster ({PG_VERSION_FILE} present). Upgrades go through the pg-upgrade helper; never re-initdb an existing cluster.")
    raise InitdbError(f"Refusing to initdb: {pgdata} is non-empty but has no {PG_VERSION_FILE} — corrupt or interrupted cluster state. Remove the directory manually after inspecting it; initdb will never overwrite it.")


def initdb_argv(tmp_pgdata: Path, bin_dir: Path, username: str, pwfile: Path) -> list[str]:
    """Build the pinned initdb invocation (every argument explicit).

    The POSIX bundle's ``C.UTF-8`` locale already selects UTF8, so its argv is
    unchanged. The Windows build derives its default encoding from the console
    code page, so the Windows arm additionally pins ``--encoding UTF8`` next to
    the ``C`` locale — a cluster initialised as SQL_ASCII would accept the
    schema but reject non-ASCII data later (FAR-2346).

    Every value is passed as its own argv element (never a shell string), so a
    data dir or pwfile under a path with spaces is quoted by the process
    launcher, not by hand. The binary resolves through
    :func:`farna.launcher.platform.binary_name`, giving ``initdb.exe`` on
    Windows and ``initdb`` on POSIX.
    """
    argv = [
        _binary(bin_dir, "initdb"),
        "--pgdata",
        str(tmp_pgdata),
        "--username",
        username,
        "--locale",
        initdb_locale(),
        "--auth=scram-sha-256",
        "--pwfile",
        str(pwfile),
    ]
    if is_windows():
        argv.extend(["--encoding", "UTF8"])
    return argv


def postgres_server_argv(pgdata: Path, host: str, port: int, bin_dir: Path) -> list[str]:
    """Build the pinned postmaster invocation (consumed by the slice-2 serving step).

    Every bundled-binary invocation pins its endpoint arguments — the
    postmaster binds ONLY the launcher-owned host/port persisted in
    state.json, never defaults. PostgreSQL's long-form command-line parser
    interprets server options as
    valueless GUC-style arguments in this invocation, so use the unambiguous
    short forms for the data directory, host, and port.

    """
    return [
        _binary(bin_dir, "postgres"),
        # PostgreSQL server (postgres) accepts -D /path or --pgdata /path (with space)
        # for the data directory. Using --pgdata=/path with = is parsed as a GUC
        # and produces "unrecognized configuration parameter". The -D short option
        # is unambiguous and universally accepted.
        "-D",
        str(pgdata),
        "-h",
        host,
        "-p",
        str(port),
        # NO Unix-domain socket (FAR-2581). The compiled-in default
        # unix_socket_directories is /tmp, so the postmaster created
        # /tmp/.s.PGSQL.<port>(.lock) — a path shared by every user on the
        # host. With the fixed default port, a stale or other-user lock file
        # there was a FATAL "could not open lock file ... Permission denied"
        # and the stack never started. Every launcher client (pg_isready
        # probe, CREATE DATABASE, migrations, the API/SAQ engines, pg_dump in
        # upgrade/backup) connects over TCP to 127.0.0.1, and initdb runs the
        # bootstrap backend in single-user mode, so nothing needs the socket:
        # an empty value disables Unix sockets entirely rather than inventing
        # a per-data-dir path that must also fit the 107-byte sun_path limit.
        "-k",
        "",
    ]


def _sweep_stale_tmp_dirs(parent: Path) -> None:
    """Remove temp dirs AND plaintext pwfiles left by a killed previous attempt.

    Both the ``.initdb-tmp-*`` cluster dirs and the ``.initdb-pwfile-*``
    credential files are SIGKILL debris — a surviving pwfile is a plaintext
    bootstrap password sitting on disk and must never outlive the next run.
    Safe under single-launcher ownership (slice 2 adds the exclusive data-dir
    lock, ADR 031 Decision 5; until then a concurrent bootstrap sharing this
    parent dir is unsupported).
    """
    for entry in parent.glob(f"{_TMP_DIR_PREFIX}*"):
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
    for entry in parent.glob(f"{_PWFILE_PREFIX}*"):
        if entry.is_file():
            entry.unlink(missing_ok=True)


def _validate_pause_env() -> None:
    """Fail fast when ``FARNA_CONTROL_TEST_PAUSE_AT`` names an unregistered gate.

    The variable is a test-only seam; a stale value inherited from a
    developer shell would silently block a production bootstrap mid-run.
    """
    value = os.environ.get(_PAUSE_ENV_VAR)
    if value is not None and value not in _REGISTERED_GATES:
        raise InitdbError(f"{_PAUSE_ENV_VAR}={value!r} is not a registered pause gate (registered: {sorted(_REGISTERED_GATES)}) — refusing to bootstrap")


def assert_supported_platform() -> None:
    """Validate the platform contract before touching a bundled cluster.

    Both supported platforms are boot-capable: POSIX uses the ``C.UTF-8``
    locale, Windows uses ``C`` with an explicit UTF8 encoding (FAR-2346). This
    hook stays as the single place a future platform precondition belongs; it
    is intentionally a no-op today and every caller keeps calling it, so adding
    a precondition later needs no caller change.
    """
    return


def _promote_cluster(tmp_pgdata: Path, pgdata: Path) -> None:
    """Atomically move the fresh cluster into place (fails if the target exists).

    ``os.replace`` is atomic on both platforms. On Windows a concurrent
    directory that appears between the caller's existence check and the move
    surfaces as an ``OSError`` (WinError 5/183) rather than the POSIX
    ``ENOTEMPTY``; map it to the same clear :class:`InitdbError` the caller
    raises for the checked case, instead of leaking a raw traceback through the
    boot. The POSIX failure path is left exactly as it was.
    """
    try:
        tmp_pgdata.replace(pgdata)
    except OSError as exc:
        if not is_windows():
            raise
        raise InitdbError(f"could not promote the fresh cluster from {tmp_pgdata} to {pgdata}: {exc} (check no other process or scanner is using the path)") from exc


def bootstrap_pgdata(
    pgdata: Path,
    *,
    password: str,
    username: str = BOOTSTRAP_USERNAME,
    bin_dir: Path | None = None,
    pause_hook: Callable[[str], None] | None = None,
) -> Path:
    """Initialise a fresh bundled cluster at *pgdata*, atomically.

    Steps: validate the target → sweep stale temp dirs → initdb into a fresh
    temp dir → verify ``PG_VERSION`` → deterministic pause gate → atomic
    rename into place (fails if the target now exists). ``password`` feeds
    initdb's ``--pwfile`` (scram-sha-256, ADR 031 Decision 8 — credentials
    are generated by the caller from the launcher secrets file, never
    hardcoded here). The pwfile is removed afterwards.
    """
    assert_supported_platform()
    _validate_pause_env()
    if not pgdata.parent.exists():
        pgdata.parent.mkdir(parents=True)
    validate_target_dir(pgdata)
    _sweep_stale_tmp_dirs(pgdata.parent)
    effective_bin_dir = bin_dir if bin_dir is not None else pgdata.parent
    tmp_pgdata = pgdata.parent / f"{_TMP_DIR_PREFIX}{_secrets.token_hex(8)}"
    tmp_pgdata.mkdir()
    pwfile = pgdata.parent / f"{_PWFILE_PREFIX}{_secrets.token_hex(8)}"
    # O_BINARY keeps the Windows CRT from rewriting the password's ``\n`` into
    # ``\r\n`` (which initdb would read as part of the password). On POSIX the
    # flag does not exist and ``getattr`` yields 0, so the open is unchanged.
    # The 0o600 mode is the POSIX restriction; on Windows the file inherits the
    # per-user data-dir ACL (ADR 031 Decision 9), which is the boot-relevant
    # restriction — explicit DACL hardening is FAR-3123.
    fd = os.open(str(pwfile), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, f"{password}\n".encode())
    finally:
        os.close(fd)
    try:
        _run_command(initdb_argv(tmp_pgdata, effective_bin_dir, username, pwfile))
        if not (tmp_pgdata / PG_VERSION_FILE).exists():
            raise InitdbError(f"initdb reported success but {PG_VERSION_FILE} is missing in {tmp_pgdata} — refusing to promote")
        if pause_hook is not None:
            pause_hook(GATE_INITDB_PRE_RENAME)
        else:
            _pause_at(GATE_INITDB_PRE_RENAME)
        if pgdata.exists():
            raise InitdbError(f"Refusing to promote the fresh cluster: {pgdata} appeared mid-bootstrap")
        _promote_cluster(tmp_pgdata, pgdata)
    finally:
        pwfile.unlink(missing_ok=True)
        if tmp_pgdata.exists():
            # Uniform cleanup on every failure path (a successful rename
            # moved the dir, so the exists() check only trips on failure).
            shutil.rmtree(tmp_pgdata, ignore_errors=True)
    return pgdata


async def adopt_legacy_owner_role(
    *,
    host: str,
    port: int,
    password: str,
    connect: Callable[..., Awaitable[Any]] | None = None,
) -> bool:
    """Rename a pre-FAR-2570 ``initdb -U modulo`` owner role to ``OWNER_ROLE``.

    Existing native installs were initialised by a shipped bundle with
    ``initdb -U modulo`` (see :data:`farna.db.url_utils.LEGACY_OWNER_ROLE`).
    ``initdb`` only runs when ``PG_VERSION`` is absent, so an in-place upgrade
    leaves that legacy role in place while the FAR-2570 launcher composes every
    owner connection as ``farna_control``: the role does not exist and boot
    fails. Renaming the role — rather than recreating it — preserves its OID,
    so object ownership, grants, the SUPERUSER attribute and the credential all
    carry across without an ownership sweep.

    Idempotent and safe on every boot:

    * fresh install (only ``farna_control`` exists) → the canonical owner
      connects, so this returns ``False`` without touching anything;
    * already adopted (the rename happened on an earlier boot) → same;
    * legacy cluster (only ``modulo`` exists) → the role is renamed, returns
      ``True``.

    The canonical owner is probed FIRST and the legacy role is only tried when
    that connect is rejected: under ``initdb --auth=scram-sha-256`` (how the
    bundle initialises the cluster) an ABSENT role and a wrong password are
    indistinguishable — both surface as ``28P01`` invalid password, not the
    ``28000`` invalid-authorization a trust/md5 cluster would return. Treating
    ``28P01`` as a hard credential error, or trying the legacy role first,
    makes a fresh install fail to boot. If neither role accepts the
    secrets-file password the boot fails loudly rather than guessing the
    owner credential. A cluster with BOTH names, where only the legacy one
    accepts the password, cannot be adopted (a rename cannot overwrite a taken
    name) and refuses with the reconciliation. ``connect`` is a test seam for
    ``asyncpg.connect``.
    """
    import asyncpg  # asyncpg does not publish a py.typed marker

    from farna.db.url_utils import split_postgres_sslmode

    connector = connect if connect is not None else asyncpg.connect

    async def _connect_as(role: str) -> Any | None:
        """Connect as ``role``; ``None`` when the credential is rejected.

        ``InvalidPasswordError`` subclasses
        ``InvalidAuthorizationSpecificationError``, so this one handler covers
        both ``28P01`` and ``28000``.
        """
        url = f"postgresql://{role}:{quote_plus(password)}@{host}:{port}/postgres"
        dsn, ssl = split_postgres_sslmode(url)
        try:
            return await connector(dsn, ssl=ssl)
        except asyncpg.InvalidAuthorizationSpecificationError:
            return None

    # The canonical owner exists on a fresh install and on a cluster adopted by
    # an earlier boot: nothing to migrate.
    conn = await _connect_as(OWNER_ROLE)
    if conn is not None:
        await conn.close()
        return False

    # Canonical owner absent (or its credential rejected). A pre-FAR-2570
    # cluster still has the legacy ``modulo`` owner, so try it before deciding
    # the secrets file is wrong.
    conn = await _connect_as(LEGACY_OWNER_ROLE)
    if conn is None:
        raise InitdbError(f"Neither the canonical owner role {OWNER_ROLE!r} nor the legacy bundle owner role {LEGACY_OWNER_ROLE!r} accepted the secrets-file password. Refusing to guess the owner credential: reconcile the secrets file with the cluster owner before booting.")
    try:
        canonical_exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", OWNER_ROLE)
        if canonical_exists:
            # Both names exist, and the canonical role did NOT accept the
            # secrets-file password — that rejection is why this legacy
            # connection is the live one. A rename is impossible while the
            # target name is taken, so the cluster cannot be adopted
            # automatically: fail with the reconciliation instead of letting
            # the boot die later on a bare authentication error.
            raise InitdbError(
                f"The bundled cluster has BOTH owner roles ({OWNER_ROLE!r} and the pre-FAR-2570 "
                f"{LEGACY_OWNER_ROLE!r}), but only {LEGACY_OWNER_ROLE!r} accepted the secrets-file "
                f"password, and {OWNER_ROLE!r} cannot be renamed onto. Reconcile the cluster: either "
                f"drop the stray {OWNER_ROLE!r} role and re-run `farna-control start` (the boot then renames "
                f"{LEGACY_OWNER_ROLE!r}), or point the data dir's secrets file at the existing "
                f"{OWNER_ROLE!r} credential."
            )
        # nosemgrep: raw-sql-fstring (both names are module constants)
        await conn.execute(f'ALTER ROLE "{LEGACY_OWNER_ROLE}" RENAME TO "{OWNER_ROLE}"')
        return True
    finally:
        await conn.close()
