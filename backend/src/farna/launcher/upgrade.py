"""Installer-enforced pre-upgrade pg_dump orchestration (FAR-672 / ADR 031 Decision 7).

P1a upgrade flow = rerun the installer. The installer ENFORCES a pre-upgrade
pg_dump before it touches anything version-specific: it calls the OLD
installation's bundled runtime here (``python -m farna.launcher.upgrade``),
which resolves the BUNDLED pg_dump client, dumps the bundled app database to
a versioned snapshot directory inside the data dir, verifies the dump is
non-empty, and prints the snapshot path as its final stdout line.

On ANY dump failure the helper raises :class:`UpgradeError` and the installer
ABORTS — no binary swap happens without a verified snapshot. ``--skip-backup``
in install.sh is the operator's loud, explicit escape hatch for the SECOND
installer run (the dump already succeeded; the stack must stay stopped for
the swap — see the install.sh comment block).

The bundled stack must be REACHABLE while dumping (pg_dump talks to a live
Postgres): run this BEFORE stopping the launcher. The swap phase in
install.sh separately refuses to proceed while the data-dir lock is held
(destructive steps never race a live launcher); :func:`assert_not_held`
implements the same refusal for programmatic callers.

Platform: Linux-first (P1a). The secrets file and the data-dir lock refuse
Windows loudly on their own (TODO(P3) seams); this module degrades nothing
silently.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess  # nosec B404 — every exec is a fully argv-pinned call (never shell=True)
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import IO, Any

from farna.launcher import env_contract
from farna.launcher import manifest as manifest_module
from farna.launcher.entry import APP_DB_NAME
from farna.launcher.env_safety import scrub_os_environment
from farna.launcher.initdb import _binary
from farna.launcher.manifest import ManifestSecurityError, ReleaseManifest
from farna.launcher.platform import binary_name
from farna.launcher.port_holder import find_port_holder, loopback_port_is_free
from farna.launcher.supervisor import (
    RUNTIME_FILENAME,
    HeldSystemPort,
    ProcessIdentity,
    _descendant_identities,
    _identity_is_current,
    _kill_quietly,
    _lock_is_free,
    _parent_of,
    _read_lock_holder,
    _signal_quietly,
    held_system_port_message,
    read_proc_starttime,
    request_stop,
    snapshot_launcher_children,
    system_worker_port,
    wait_for_system_port_free,
)
from farna.launcher.supervisor import (
    _pid_alive as _pid_alive,  # noqa: PLC0414 - explicit re-export (farna.cli.backup imports it from here)
)
from farna.schema_release.distance import DIRECTION_AHEAD, release_distance
from farna.schema_release.query import normalise_version, release_for_revision

_log = logging.getLogger(__name__)

SNAPSHOT_PREFIX = "pre-upgrade-dump-"
SNAPSHOT_MANIFEST_NAME = "manifest.json"
SNAPSHOT_MANIFEST_VERSION = 1
#: Marker written into a snapshot directory while it is being produced. A
#: directory carrying a LIVE-pid marker is another process's in-flight write and
#: is never deleted; the snapshot lock makes that rare, this makes it safe.
SNAPSHOT_IN_PROGRESS_NAME = ".in-progress"
#: The lock file that serialises snapshot creation and pruning inside one
#: output directory (two concurrent boots must not delete each other's work).
SNAPSHOT_LOCK_NAME = ".snapshot.lock"
# ---- FAR-2667: the snapshot is proven complete at dump time ----------------
# Retention keeps this many VERIFIED snapshots (Hopper, FAR-2667 note item 3).
RETENTION_COUNT = 2
# The disk guard: free bytes at the output filesystem must be at least
# max(SNAPSHOT_MIN_FREE_BYTES, SNAPSHOT_HEADROOM_FACTOR x pg_database_size).
SNAPSHOT_MIN_FREE_BYTES = 2 * 1024**3
SNAPSHOT_HEADROOM_FACTOR = 1.25
# Completeness proof and replay-compatibility rewrite live in
# farna.db.plain_dump — ONE implementation shared with `farna-control backup`.
_GIB = 1024**3
# The restore-side manifest: `farna-control restore` hard-requires backup-info.json
# (shape-validated, checksum-verified). The snapshot carries BOTH manifest
# files so the installer's printed command works verbatim.
_RESTORE_MANIFEST_NAME = "backup-info.json"
_DUMP_NAME = "database.sql"
_PGDATA_DIRNAME = "pgdata"
_PG_VERSION_FILE = "PG_VERSION"
_POSTGRES_HOST = "127.0.0.1"
# APP_DB_NAME (the app database name) is imported from farna.launcher.entry — the
# single definition (FAR-2561). The pre-upgrade dump must target the SAME
# database the launcher creates; a local copy here was one of three independent
# literals that could drift.
_SECRETS_FILENAME = "secrets.json"
_STATE_FILENAME = "state.json"
_PRIVATE_MODE = 0o600
_DIR_PRIVATE_MODE = 0o700
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:")

# The launcher-owned public surface (consumed by install.sh via the bundled
# runtime; vulture's dead-code gate special-cases __all__).
__all__ = [
    "RETENTION_COUNT",
    "SNAPSHOT_MANIFEST_NAME",
    "SNAPSHOT_PREFIX",
    "PreUpgradeSnapshot",
    "SnapshotRef",
    "UpgradeError",
    "UpgradeResult",
    "assert_not_held",
    "atomic_symlink_swap",
    "check_no_downgrade",
    "clear_restore_schema_pin",
    "default_install_root",
    "enforce_snapshot_disk_headroom",
    "extract_and_verify_bundle",
    "fetch_release_assets",
    "live_database_revisions",
    "main",
    "migration_pending",
    "perform_upgrade",
    "pre_upgrade_dump",
    "prune_snapshots",
    "prune_versions",
    "repair_current_symlink",
    "required_snapshot_free_bytes",
    "restore_guidance",
    "snapshot_dir_lock",
    "sweep_upgrade_caches",
    "take_upgrade_snapshot",
    "update_upgrade_marker",
    "verify_dump_complete",
    "verify_existing_snapshot_stopped",
    "write_upgrade_marker",
]


class UpgradeError(RuntimeError):
    """Raised when the enforced pre-upgrade dump cannot be produced safely."""


def _decredential_url(raw_url: str) -> tuple[str, str | None]:
    """Split the password out of the dump URL (never bare in /proc cmdline).

    Delegates to :func:`farna.db.url_utils.split_postgres_credentials` — the ONE
    implementation the backup CLI and the psycopg connect path share, so a
    password containing ``#``, ``?``, ``/`` or ``%`` cannot reparse to a
    different target in one producer and not the other.
    """
    from farna.db.url_utils import split_postgres_credentials

    return split_postgres_credentials(raw_url)


@dataclass(frozen=True)
class SnapshotRef:
    """One VERIFIED pre-upgrade snapshot (the installer aborts without one).

    Returned by :func:`take_upgrade_snapshot` — the single callable both the
    native launcher and the container entrypoint use (FAR-2667).
    """

    directory: Path
    dump_path: Path
    checksum: str
    bytes: int
    schema_heads: list[str]
    created_at: str


# The pre-FAR-2667 name; kept as the same type so every existing caller and
# the installer's printed command keep working unchanged.
PreUpgradeSnapshot = SnapshotRef

# ``_pid_alive`` is the ONE zombie-aware liveness predicate, imported from the
# supervisor (FAR-3095). A local copy that only checked the /proc entry's
# existence counted a ZOMBIE as alive, so a stop/upgrade that SIGKILLed a
# wedged (or already-exited) launcher could still see it "alive", refuse the
# destructive step, and skip reaping its children.


def assert_not_held(data_dir: Path) -> None:
    """Refuse destructive upgrade steps while the data dir is locked.

    Reads the ``<datadir>.lock`` sibling holder record and, on POSIX, checks
    the holder's /proc entry: a LIVE holder refuses (named by PID + mode);
    a dead holder's record is stale — the kernel released the flock when the
    process died — and is only logged. Windows cannot verify flock state
    until its P3 seam: refuse loudly instead of proceeding destructively.

    NOTE: the DUMP wants the bundled stack running (pg_dump talks to live
    Postgres), so the launcher legitimately holds the lock while dumping.
    This refusal is for the SWAP phase, once the snapshot is safe on disk.
    """
    holder = _read_lock_holder(data_dir.parent / (data_dir.name + ".lock"))
    if holder is None:
        return
    if sys.platform == "win32":
        # Deferred P3: holder liveness must be verified with the Windows lock
        # primitive before any destructive step can run unguarded.
        raise UpgradeError(f"The data-dir lock record exists (holder PID {holder.pid}, mode {holder.mode!r}) and holder liveness cannot be verified on Windows yet (TODO(P3)). Stop the launcher, clear the stale lock record only if the holder process is confirmed dead, then retry.")
    if _pid_alive(holder.pid):
        raise UpgradeError(f"Refusing: data dir {data_dir} is locked by another launcher (holder PID {holder.pid}, mode {holder.mode!r}). Stop that launcher first ('farna-control stop'), then re-run — the snapshot survives; pass --skip-backup on the re-run.")
    _log.info("upgrade.stale_lock_record_ignored holder_pid=%s (process is gone)", holder.pid)


def _adopt_legacy_owner_for_dump(*, port: int, password: str) -> None:
    """Adopt a pre-FAR-2570 cluster owner before the pre-upgrade dump connects.

    A shipped bundle before FAR-2570 initialised the cluster with
    ``initdb -U modulo``; the dump must adopt (rename) that owner before
    connecting as the canonical role. Idempotent and a no-op on
    fresh/already-adopted installs. An adoption REFUSAL (:class:`InitdbError` —
    neither owner role accepts the credential, or both names exist and only the
    legacy one does) IS the diagnosis the dump would otherwise report generically
    as an authentication failure, so it aborts the upgrade with that text. Any
    other failure (an unreachable cluster) stays best effort: pg_dump below
    reports it with its own actionable error.
    """
    import asyncio

    from farna.launcher.initdb import InitdbError, adopt_legacy_owner_role

    try:
        asyncio.run(adopt_legacy_owner_role(host=_POSTGRES_HOST, port=port, password=password))
    except InitdbError as exc:
        raise UpgradeError(f"the bundled cluster's owner role cannot be resolved for the pre-upgrade dump — upgrade ABORTED, no binary swap was made: {exc}") from exc
    except Exception as exc:
        _log.warning("upgrade.owner_role_adoption_skipped error=%s", exc)


def _owner_database_url(data_dir: Path) -> tuple[str, Any]:
    """The bundled cluster's OWNER-role URL from the data dir (HMAC-verified).

    Refuses (``UpgradeError``) when the data dir is not bootstrapped. The
    password is URL-quoted: libpq reparses the URL, so a generated password
    containing ``#``, ``?``, ``/``, ``%`` or ``@`` would otherwise reparse to a
    different target — a wrong database (or a wrong password) in exactly the
    step that is supposed to protect the data.

    Run as the cluster OWNER (initdb's bootstrap role), never the application
    role: farna_control_app is NOBYPASSRLS, so a dump (or a revision probe)
    through it would read only what its session can see and could produce a
    silently incomplete picture (FAR-2570).
    """
    from urllib.parse import quote

    from farna.launcher.secrets_file import SecretsFileError, _load_existing
    from farna.launcher.state import load_state

    state_path = data_dir / _STATE_FILENAME
    if not state_path.exists():
        raise UpgradeError(f"No state.json at {state_path} — the data dir is not bootstrapped; nothing to upgrade")
    pgdata = data_dir / _PGDATA_DIRNAME
    if not (pgdata / _PG_VERSION_FILE).exists():
        raise UpgradeError(f"No initialised bundled cluster at {pgdata} — nothing to dump; upgrade aborted")

    secrets_path = data_dir / _SECRETS_FILENAME
    if not secrets_path.exists():
        # Load-ONLY: a dump helper that could GENERATE credentials would, on
        # a missing file, silently mint a fresh secrets.json and then fail on
        # state.json HMAC verification — leaving an orphan secrets file that
        # bricks the next boot. Refuse with the remedial message instead.
        raise UpgradeError(
            f"Refusing to dump: the secrets file {secrets_path} is MISSING — the pre-upgrade dump "
            "must never generate credentials. If this data dir was restored from an archive, use the "
            "archive's include-secrets bundle; otherwise the data dir is not bootstrapped. "
            "Do NOT create a secrets.json by hand."
        )
    try:
        secrets = _load_existing(secrets_path)
    except SecretsFileError as exc:
        raise UpgradeError(f"secrets file cannot be READ for the pre-upgrade dump (never generated here): {exc}") from exc
    try:
        state = load_state(state_path, secrets.state_hmac_key)
    except Exception as exc:
        raise UpgradeError(f"state.json at {state_path} cannot be verified: {exc}") from exc

    # Adopt a pre-FAR-2570 cluster before connecting as the canonical owner
    # role; the helper owns the refusal/attestation semantics.
    _adopt_legacy_owner_for_dump(port=state.postgres_port, password=secrets.postgres_password)

    from farna.launcher.initdb import BOOTSTRAP_USERNAME

    quoted_user = quote(BOOTSTRAP_USERNAME, safe="")
    quoted_password = quote(secrets.postgres_password, safe="")
    url = f"postgresql://{quoted_user}:{quoted_password}@{_POSTGRES_HOST}:{state.postgres_port}/{APP_DB_NAME}"
    return url, state


def live_database_revisions(data_dir: Path) -> list[str]:
    """The DATABASE's recorded revisions, read from the live bundled cluster.

    This is the DB side of the pre-flight checks on the ``--skip-backup`` path,
    which has no snapshot to read. Probing the DATABASE (rather than the old
    bundle's script heads) is the difference between "the revision the code
    ships" and "the revision that is actually applied" — a database already
    migrated ahead is only detectable by asking it.
    """
    url, _state = _owner_database_url(data_dir)
    return _database_revisions(url)


def pre_upgrade_dump(
    data_dir: Path,
    *,
    bin_dir: Path | None = None,
    output_dir: Path | None = None,
    release: str | None = None,
    target_heads: list[str] | None = None,
    target_bundle: Path | None = None,
) -> PreUpgradeSnapshot | None:
    """Perform and verify the NATIVE pre-upgrade pg_dump (FAR-672 / FAR-2667).

    Resolves the bundled cluster's owner-role URL from the data dir's
    HMAC-verified state.json + secrets.json, then hands off to
    :func:`take_upgrade_snapshot` — the SAME callable the container
    entrypoint uses, so the native and container paths cannot drift.

    THE PENDING CHECK LIVES HERE, not in the callers. A snapshot is owed only
    when the boot that follows can actually change the schema; taking one on
    every installer re-run rotated the recovery points away for no gain, and
    leaving the decision to each caller is how one of them (``install.sh``)
    ended up dumping unconditionally. Returns ``None`` when no migration is
    pending; every caller must report that skip.

    The comparison is against the TARGET release's revisions — ``target_heads``
    when the caller knows them, else the migration tree under *target_bundle*
    (the extracted NEW bundle, which is what ``install.sh`` has), else this
    runtime's own code. A named target whose heads cannot be read reads as
    "undecidable", which takes the snapshot: an unproven "nothing to do" must
    never cost the recovery point.

    ADR 072: a readable database ahead of the target is REPORTED here (direction
    and release distance through the shared distance definition) before the
    dump, because `install.sh` calls this helper directly and a readable skew
    must never refuse. Unreadable state stays fail-closed (reported by
    :func:`check_no_downgrade` when readability cannot be established).

    Produces ``<data-dir>/pre-upgrade-dump-[<release>-]<timestamp>/`` beside
    the cluster (never inside ``pgdata/``), containing the pg_dump SQL file,
    a versioned snapshot manifest and the restore-compatible
    ``backup-info.json``. A dump that cannot be PROVEN complete (no
    pg_dump completion trailer) is swept and the upgrade aborts.
    """
    from farna.launcher.env_safety import scrub_os_environment

    # FIRST ACTION — the dump must never inherit a launcher-hostile PG*
    # variable (a stale PGPASSWORD/PGHOST would silently redirect it to a
    # foreign endpoint: same contract as the native boot, ADR 031 Decision 2).
    scrub_os_environment()

    url_with_password, state = _owner_database_url(data_dir)

    # ADR 072 Decision 6: the launcher preflight runs BEFORE the dump on EVERY
    # native caller (`scripts/install.sh` drives this helper directly). It
    # reports the release distance (direction + how many releases) for a
    # readable database that is ahead of the target bundle and never refuses
    # readable skew; it stays fail-closed when the live state cannot be read.
    if target_bundle is not None:
        _report_live_skew(_database_revisions(url_with_password), target_bundle, target_release=release)

    if _pending_for_target(url_with_password, target_heads=target_heads, target_bundle=target_bundle) is False:
        _log.info("upgrade.pre_upgrade_dump_skipped (no migration pending) data_dir=%s", data_dir)
        return None

    # `parent` is the operator-chosen data/snapshot directory, supplied by the
    # bundled installer via the local `farna-control upgrade --data-dir` CLI -- never an
    # HTTP request or agent input. The block above has already refused unless the
    # directory holds a bootstrapped state.json (HMAC-verified against the
    # secrets file) plus a secrets.json, so the path is trusted by construction,
    # not attacker-arbitrary, and no privilege boundary is crossed (the process
    # runs as the same operator that chose the path).
    parent = output_dir if output_dir is not None else data_dir
    return take_upgrade_snapshot(
        url_with_password,
        parent,
        release=release,
        bin_dir=bin_dir,
        extra_manifest={"postgres_port": state.postgres_port},
    )


def _pending_for_target(
    url: str,
    *,
    target_heads: list[str] | None,
    target_bundle: Path | None,
) -> bool | None:
    """Is a migration pending against the CODE THAT IS ABOUT TO BOOT?

    Never against the helper's own code: the installer runs the OLD
    installation's helper against the NEW bundle, and the old code's heads are
    exactly the revisions the live database already records — comparing those
    would report "nothing pending" for every real upgrade and silently drop
    the recovery point.
    """
    if target_heads is not None:
        return migration_pending(url, code_heads=list(target_heads))
    if target_bundle is not None:
        heads = sorted(_bundle_alembic_heads(target_bundle))
        return migration_pending(url, code_heads=heads) if heads else None
    return migration_pending(url)


# ---------------------------------------------------------------------------
# FAR-2667 — the ONE snapshot callable both deployment paths use
# ---------------------------------------------------------------------------


def _gib(value: float) -> str:
    """Human GB figure (one decimal) for the disk-guard message."""
    return f"{value / _GIB:.1f}"


def required_snapshot_free_bytes(database_bytes: int) -> int:
    """Free bytes the snapshot needs: max(2 GiB, 1.25 x database size).

    Hopper's FAR-2667 rule. The 1.25 x term is the dump itself plus the
    WAL/temp headroom the write costs; the 2 GiB floor keeps a tiny database
    from producing an unusably small margin.
    """
    return max(SNAPSHOT_MIN_FREE_BYTES, math.ceil(database_bytes * SNAPSHOT_HEADROOM_FACTOR))


def _database_size_bytes(db_url: str, *, timeout_seconds: int = 15) -> int:
    """``pg_database_size(current_database())`` for the dump target.

    Fails CLOSED: an unmeasurable database refuses the upgrade rather than
    skipping the disk guard (a guard that silently passes is not a guard).

    The URL is normalised to libpq and its password is moved OUT of the DSN, so
    a connection failure's error text (which quotes the DSN) can never carry
    the superuser password — and a ``postgresql+asyncpg://`` URL, which libpq
    rejects, works here.
    """
    import psycopg

    from farna.db.url_utils import psycopg_connect_args

    try:
        dsn, password = psycopg_connect_args(db_url)
        with psycopg.connect(dsn, connect_timeout=timeout_seconds, password=password) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_database_size(current_database())")
            row = cur.fetchone()
    except Exception as exc:
        raise UpgradeError(f"Refusing to upgrade: cannot measure the database size for the snapshot disk guard ({exc}). Nothing has been changed.") from exc
    if not row or not isinstance(row[0], (int, float)):
        raise UpgradeError("Refusing to upgrade: the database size query returned no usable figure, so the snapshot disk guard cannot run. Nothing has been changed.")
    return int(row[0])


def _database_revisions(db_url: str, *, timeout_seconds: int = 15, strict: bool = False) -> list[str]:
    """The revisions recorded in the target database's ``alembic_version``.

    This is the DATABASE side of the pre-upgrade decision: retained snapshots
    are compared against it, and it is what the snapshot records as the schema
    it captured (the dump's contents, not the code's heads). An absent table is
    a fresh database — ``[]`` — while any read failure reads as ``['unknown']``
    so the caller fails closed instead of guessing. ``strict`` re-raises that
    read failure instead (the post-restore schema pin needs the reason).
    """
    import psycopg

    from farna.db.url_utils import psycopg_connect_args

    try:
        dsn, password = psycopg_connect_args(db_url)
        with psycopg.connect(dsn, connect_timeout=timeout_seconds, password=password) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alembic_version') IS NOT NULL")
            present = cur.fetchone()
            if not present or not present[0]:
                return []
            cur.execute("SELECT version_num FROM alembic_version")
            rows = cur.fetchall()
    except Exception as exc:
        if strict:
            raise UpgradeError(f"could not read the database's recorded revisions: {exc}") from exc
        _log.warning("upgrade.database_revisions_unreadable error=%s", exc)
        return ["unknown"]  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)
    return sorted({str(row[0]) for row in rows if row and row[0]})


def _nearest_existing_path(path: Path) -> Path:
    """*path* if it exists, else its nearest existing ancestor (for statfs)."""
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def enforce_snapshot_disk_headroom(db_url: str, output_dir: Path, *, current_heads: list[str] | None = None) -> int:
    """Refuse the upgrade unless the snapshot's filesystem has room.

    Requirement: free bytes at the OUTPUT filesystem >= max(2 GiB,
    1.25 x pg_database_size(current_database())) PLUS the bytes of every
    existing snapshot retention will keep. Without that last term the guard can
    pass and the write still hits ENOSPC, because retention keeps the two newest
    snapshots plus the one recording the database's current schema (a bounded
    set — see :func:`_retention_keep_set`). Returns the required byte count when
    the guard passes. The message names the required space, the available
    space, the shortfall and that nothing has been changed.
    """
    database_bytes = _database_size_bytes(db_url)
    retained = _retained_snapshot_bytes(output_dir, current_heads)
    required = required_snapshot_free_bytes(database_bytes) + retained
    probe = _nearest_existing_path(output_dir)
    try:
        free = shutil.disk_usage(str(probe)).free
    except OSError as exc:
        raise UpgradeError(f"Refusing to upgrade: cannot measure free space at {output_dir} ({exc}). Nothing has been changed.") from exc
    if free < required:
        shortfall = required - free
        retained_note = f" ({_gib(retained)} GB of it is snapshots retention keeps)" if retained else ""
        raise UpgradeError(f"Refusing to upgrade: the snapshot needs about {_gib(required)} GB free at {output_dir}{retained_note}; {_gib(free)} GB is available. Free {_gib(shortfall)} GB and re-run. Nothing has been changed.")
    return required


def verify_dump_complete(dump_path: Path) -> int:
    """Prove a plain-format pg_dump finished; return its size in bytes.

    A truncated plain SQL dump replays as a shorter but syntactically valid
    script, so "non-empty" is not proof. pg_dump writes its completion trailer
    LAST, so its presence is the dump-time completeness proof (the -Fc
    equivalent is ``pg_restore --list``). Delegates to
    :mod:`farna.db.plain_dump` so the container/backup path cannot disagree.
    """
    from farna.db import plain_dump

    try:
        return plain_dump.assert_complete(dump_path)
    except ValueError as exc:
        raise UpgradeError(str(exc)) from exc


def _snapshot_created_at(directory: Path) -> str:
    """Best-effort creation stamp for retention ordering (manifest first)."""
    try:
        manifest = json.loads((directory / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    created = manifest.get("created_at") if isinstance(manifest, dict) else None
    if isinstance(created, str) and created:
        return created
    try:
        return datetime.fromtimestamp(directory.stat().st_mtime, UTC).isoformat()
    except OSError:
        return ""


def _dump_matches_manifests(dump_path: Path, manifest: dict[str, Any], expected_checksum: str) -> bool:
    """Does the dump on disk match the size and sha256 the manifests recorded?

    The dump is re-hashed (streamed, in 1 MiB chunks), so a corruption that
    preserved the size is still caught; an unreadable or truncated dump is a
    mismatch, never a raised error.
    """
    try:
        if dump_path.stat().st_size != manifest.get("dump_bytes"):
            return False
        verify_dump_complete(dump_path)
        if _sha256_file(dump_path) != expected_checksum:
            _log.warning("upgrade.snapshot_checksum_mismatch dir=%s", dump_path.parent)
            return False
    except (OSError, UpgradeError):
        return False
    return True


def snapshot_is_intact(directory: Path) -> bool:
    """Is *directory* a usable snapshot — structurally AND by checksum?

    Retention DELETES on this answer, so it must be at least as strict as the
    restore it is protecting: a snapshot whose dump has been corrupted must be
    the one that is pruned, not the good older one beside it. The check is
    therefore: both manifests parse and describe this directory's own dump,
    they agree on its size and sha256, and the dump still ends with pg_dump's
    completion trailer.

    The dump is re-hashed (streamed, in 1 MiB chunks) — one sequential read of
    the file just written, once per upgrade, which is the cost of not keeping a
    corrupt recovery point.
    """
    if not (directory / SNAPSHOT_MANIFEST_NAME).is_file():
        return False
    if not (directory / _RESTORE_MANIFEST_NAME).is_file():
        return False
    try:
        manifest = json.loads((directory / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
        restore_manifest = json.loads((directory / _RESTORE_MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict) or not isinstance(restore_manifest, dict):
        return False
    if manifest.get("snapshot_for_upgrade") is not True:
        return False
    dump_name = manifest.get("dump_name")
    if not isinstance(dump_name, str) or not dump_name:
        return False
    checksums = restore_manifest.get("file_checksums")
    if not isinstance(checksums, dict) or not isinstance(checksums.get(dump_name), str):
        return False
    expected_checksum = checksums[dump_name]
    if isinstance(manifest.get("dump_sha256"), str) and manifest["dump_sha256"] != expected_checksum:
        return False
    dump_path = directory / dump_name
    if not dump_path.is_file():
        return False
    return _dump_matches_manifests(dump_path, manifest, expected_checksum)


def snapshot_in_progress(directory: Path) -> bool:
    """True when another LIVE process is still writing *directory*.

    The snapshot lock already serialises writers, so this is the secondary
    guard for a process that died between creating the directory and taking the
    lock, or for an operator running outside the lock: a marker naming a live
    pid means the directory is in flight and prune must leave it alone.
    """
    marker = directory / SNAPSHOT_IN_PROGRESS_NAME
    if not marker.is_file():
        return False
    try:
        owner = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return owner.isdigit() and _pid_alive(int(owner))


@contextlib.contextmanager
def snapshot_dir_lock(output_dir: Path) -> Any:
    """Serialise snapshot creation and pruning inside *output_dir*.

    Two concurrent boots (or a boot racing an operator's snapshot) must never
    prune each other's in-flight directory. The lock is an advisory exclusive
    lock on ``<output_dir>/.snapshot.lock``: ``flock`` on POSIX, ``msvcrt`` on
    Windows, both released by the kernel when the holder dies — so a crashed
    snapshot never wedges the next boot.
    """
    lock_path = output_dir / SNAPSHOT_LOCK_NAME
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, _PRIVATE_MODE)
    try:
        if os.name == "posix":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        else:  # pragma: no cover - exercised on Windows CI/dev only
            _win_lock(fd, unlock=False)
        yield
    finally:
        with contextlib.suppress(OSError):
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover
                _win_lock(fd, unlock=True)
        os.close(fd)


def _win_lock(fd: int, *, unlock: bool) -> None:  # pragma: no cover - Windows only
    """Blocking 1-byte msvcrt lock on *fd* (the Windows half of the snapshot lock)."""
    import msvcrt
    import time as _time

    if unlock:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
            return
        except OSError:
            _time.sleep(0.1)


def _recorded_heads(directory: Path) -> list[str]:
    """The schema heads a snapshot recorded (restore manifest first)."""
    for name in (_RESTORE_MANIFEST_NAME, SNAPSHOT_MANIFEST_NAME):
        path = directory / name
        if not path.is_file():
            continue
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        versions = body.get("schema_versions") if isinstance(body, dict) else None
        if isinstance(versions, list) and versions:
            return [str(entry) for entry in versions]
    return []


def _records_schema_state(heads: list[str], current_heads: list[str] | None) -> bool:
    """Does a snapshot's recorded schema EQUAL the database's current one?

    Unknown on either side is NOT a match: a snapshot whose schema state cannot
    be compared cannot be proven to be the recovery point this database
    depends on, and a recovery path that guesses is worse than one that
    refuses.
    """
    if not current_heads or not heads:
        return False
    if "unknown" in heads or "unknown" in current_heads:
        return False
    return set(heads) == set(current_heads)


def _snapshot_dirs(output_dir: Path) -> list[Path]:
    """Every snapshot directory, newest first."""
    if not output_dir.is_dir():
        return []
    return sorted(
        (entry for entry in output_dir.iterdir() if entry.is_dir() and entry.name.startswith(SNAPSHOT_PREFIX) and not entry.is_symlink()),
        key=_snapshot_created_at,
        reverse=True,
    )


def _snapshot_bytes(directory: Path) -> int:
    total = 0
    for entry in directory.rglob("*"):
        try:
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def _retention_keep_set(
    intact_newest_first: list[Path],
    *,
    retain: int,
    current_heads: list[str] | None,
    protect: Path | None,
) -> set[Path]:
    """The snapshots retention keeps: two verified snapshots + the recovery point.

    The bounded contract (FAR-2667):

    * the newest *retain* INTACT snapshots — the interchangeable recent recovery
      points;
    * plus *protect*, the snapshot just written (never deleted);
    * plus the newest intact snapshot recording EXACTLY the database's current
      revision(s) — the recovery point for a schema that has not moved since
      the snapshot (a migration that failed before applying, or a rollback).
      Without it an operator could hold two newer snapshots of a later schema
      and no way back to the state this database is actually in.

    Everything else is superseded: an older-head snapshot is strictly worse
    than the newest snapshot that already contains its data, and keeping every
    generation is what let snapshots accumulate until the disk guard refused
    every upgrade. At most ``retain + 1`` directories survive.
    """
    keep: set[Path] = {entry.resolve() for entry in intact_newest_first[:retain]}
    if protect is not None:
        keep.add(protect.resolve())
    if current_heads:
        for entry in intact_newest_first:
            if _records_schema_state(_recorded_heads(entry), current_heads):
                keep.add(entry.resolve())
                break
    return keep


def _intact_newest_first(output_dir: Path) -> list[Path]:
    """Every INTACT snapshot directory, newest first (checksum-verified)."""
    return [entry for entry in _snapshot_dirs(output_dir) if snapshot_is_intact(entry)]


def _retained_snapshot_bytes(output_dir: Path, current_heads: list[str] | None) -> int:
    """Bytes of existing snapshots retention will KEEP (they need disk too)."""
    try:
        intact = _intact_newest_first(output_dir)
    except OSError:
        return 0
    keep = _retention_keep_set(intact, retain=RETENTION_COUNT, current_heads=current_heads, protect=None)
    return sum(_snapshot_bytes(entry) for entry in intact if entry.resolve() in keep)


def prune_snapshots(
    output_dir: Path,
    *,
    retain: int = RETENTION_COUNT,
    protect: Path | None = None,
    current_heads: list[str] | None = None,
    _lock_held: bool = False,
) -> list[str]:
    """Keep the recovery points that matter; delete only the interchangeable rest.

    Ordering contract (Hopper, FAR-2667 item 3): the caller runs this only
    AFTER the new snapshot has verified, so a run can never delete a recovery
    point before its replacement exists. *protect* is the snapshot just written
    and is never deleted.

    Keep rules (see :func:`_retention_keep_set`): the two newest intact
    snapshots, plus the newest one recording the database's CURRENT schema —
    bounded at ``retain + 1`` directories.

    * a directory another LIVE process is still writing is never touched;
    * anything left that is not intact (partial write, interrupted run, corrupt
      checksum) is debris and is swept;
    * everything else is a superseded generation and is deleted.

    Concurrent boots serialise on :func:`snapshot_dir_lock`. ``_lock_held``
    lets :func:`take_upgrade_snapshot` prune under the lock it already holds.
    """
    if not output_dir.is_dir():
        return []
    if _lock_held:
        return _prune_snapshots_locked(output_dir, retain=retain, protect=protect, current_heads=current_heads)
    with snapshot_dir_lock(output_dir):
        return _prune_snapshots_locked(output_dir, retain=retain, protect=protect, current_heads=current_heads)


def _prune_snapshots_locked(
    output_dir: Path,
    *,
    retain: int,
    protect: Path | None,
    current_heads: list[str] | None,
) -> list[str]:
    candidates = _snapshot_dirs(output_dir)
    # Verify each candidate ONCE: `snapshot_is_intact` re-hashes the dump, and
    # retention must not pay that twice per directory.
    intact = {entry: snapshot_is_intact(entry) for entry in candidates}
    keep = _retention_keep_set([entry for entry in candidates if intact[entry]], retain=retain, current_heads=current_heads, protect=protect)
    pruned: list[str] = []
    for entry in candidates:
        if entry.resolve() in keep:
            continue
        if snapshot_in_progress(entry):
            _log.info("upgrade.snapshot_kept_in_flight dir=%s", entry)
            continue
        shutil.rmtree(entry, ignore_errors=True)
        pruned.append(entry.name)
        _log.info("upgrade.snapshot_pruned%s dir=%s", "" if intact[entry] else "_debris", entry)
    return pruned


def _harden_snapshot_permissions(snapshot_dir: Path, dump_path: Path) -> None:
    """Restrict the snapshot directory and its files to the owner (POSIX only).

    Deferred P3: Windows ACL hardening (chmod is a silent no-op there).
    DIRECTORIES get the private dir mode — the e(xecute) bit is the DIRECTORY
    search bit: at the file mode the snapshot dir is unsearchable and even the
    dump (written moments earlier) can no longer be RESOLVED to read it.
    """
    if os.name != "posix":
        return
    try:
        snapshot_dir.chmod(_DIR_PRIVATE_MODE)
        for entry in (dump_path, snapshot_dir / SNAPSHOT_MANIFEST_NAME, snapshot_dir / _RESTORE_MANIFEST_NAME):
            entry.chmod(_PRIVATE_MODE)
    except OSError as exc:
        _log.warning("upgrade.snapshot_mode_failed path=%s error=%s", snapshot_dir, exc)


def take_upgrade_snapshot(
    db_url: str,
    output_dir: Path,
    *,
    release: str | None = None,
    bin_dir: Path | None = None,
    retain: int = RETENTION_COUNT,
    extra_manifest: dict[str, Any] | None = None,
) -> SnapshotRef:
    """The ONE pre-upgrade snapshot callable (native launcher + container).

    1. Serialise on the snapshot lock (concurrent boots never prune each
       other's in-flight work).
    2. Refuse unless the output filesystem has max(2 GiB, 1.25 x db) free PLUS
       the bytes of the snapshots retention will keep.
    3. ``pg_dump --format=plain --clean --if-exists`` into
       ``<output_dir>/pre-upgrade-dump-[<release>-]<UTC-ts>/database.sql``, via
       the shared :func:`farna.db.plain_dump.dump_plain_sql` pipeline.
    4. Prove the dump complete (pg_dump's final completion trailer line),
       checksum it, record the DATABASE's revisions in both manifests.
    5. Prune: keep the newest *retain* intact snapshots plus the newest one
       recording the database's current schema (never the new one) — a bounded
       set, so successive upgrades cannot accumulate snapshots until the disk
       guard refuses every one of them.

    The directory must never sit inside the Postgres cluster: the callers
    pass the data dir (sibling of ``pgdata/``) or the ``/backups`` mount.

    Raises :class:`UpgradeError` on any failure — including an unusable output
    directory (whose message names the ownership fix, never a traceback); a
    failed dump leaves no directory behind, and the caller aborts the upgrade.
    """
    import shutil

    from farna.db import plain_dump

    if release is not None:
        # The token is interpolated into a DIRECTORY NAME. A value carrying a
        # separator or ".." would write outside the snapshot root, where prune
        # never looks: validate it as a single safe segment instead.
        release = _validate_version_segment(release)

    try:
        output_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR pythonsecurity:S8707 — operator-chosen snapshot dir
    except OSError as exc:
        raise UpgradeError(_output_dir_error(output_dir, exc)) from exc
    with snapshot_dir_lock(output_dir):
        current_heads = _database_revisions(db_url)
        enforce_snapshot_disk_headroom(db_url, output_dir, current_heads=current_heads)

        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        stamp_prefix = f"{SNAPSHOT_PREFIX}{release}-" if release else SNAPSHOT_PREFIX
        snapshot_dir = output_dir / f"{stamp_prefix}{stamp}"
        counter = 0
        while snapshot_dir.exists():
            counter += 1
            snapshot_dir = output_dir / f"{stamp_prefix}{stamp}-{counter}"
        try:
            snapshot_dir.mkdir(parents=True, exist_ok=False)
            (snapshot_dir / SNAPSHOT_IN_PROGRESS_NAME).write_text(str(os.getpid()), encoding="utf-8")
        except OSError as exc:
            raise UpgradeError(_output_dir_error(output_dir, exc)) from exc

        dump_path = snapshot_dir / _DUMP_NAME
        try:
            try:
                pg_dump_exe = assert_pg_dump_supports_server(db_url, _resolve_pg_dump(bin_dir))
                size = plain_dump.dump_plain_sql(db_url, dump_path, pg_dump=pg_dump_exe)
            except ValueError as exc:
                raise UpgradeError(f"pre-upgrade dump FAILED — upgrade ABORTED, no binary swap was made: {exc}") from exc
            except UpgradeError:
                raise
            except RuntimeError as exc:
                # The version guard's message names the fix (install the matching
                # client); surface it as the abort reason, not a traceback.
                raise UpgradeError(f"pre-upgrade dump FAILED — upgrade ABORTED, no binary swap was made: {exc}") from exc
            except OSError as exc:
                raise UpgradeError(_output_dir_error(snapshot_dir, exc)) from exc

            checksum = _sha256_file(dump_path)
            created_at = datetime.now(UTC).isoformat()
            schema_heads = current_heads or ["unknown"]  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)
            manifest: dict[str, Any] = {
                "manifest_version": SNAPSHOT_MANIFEST_VERSION,
                "snapshot_for_upgrade": True,
                "dump_complete": True,
                "dump_format": "plain",
                "created_at": created_at,
                "dump_name": _DUMP_NAME,
                "dump_bytes": size,
                "dump_sha256": checksum,
                "schema_heads": schema_heads,
            }
            if extra_manifest:
                manifest.update(extra_manifest)
            (snapshot_dir / SNAPSHOT_MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
            _write_restore_manifest(snapshot_dir, created_at=created_at, checksum=checksum, size=size, schema_heads=schema_heads)
            _harden_snapshot_permissions(snapshot_dir, dump_path)
        except BaseException:
            # A failed dump never leaves a half-written snapshot masquerading
            # as one, and the caller never sees a directory to trust. Retention
            # is NOT run here: nothing has been verified, so nothing may be
            # deleted.
            shutil.rmtree(snapshot_dir, ignore_errors=True)
            raise
        (snapshot_dir / SNAPSHOT_IN_PROGRESS_NAME).unlink(missing_ok=True)

        # ORDERING (Hopper, FAR-2667 item 3): dump -> verify -> prune. Reached
        # only once the new snapshot is verified on disk.
        pruned = prune_snapshots(output_dir, retain=retain, protect=snapshot_dir, current_heads=current_heads, _lock_held=True)
        if pruned:
            _log.info("upgrade.snapshots_pruned names=%s", ",".join(pruned))

    snapshot = SnapshotRef(
        directory=snapshot_dir,
        dump_path=dump_path,
        checksum=checksum,
        bytes=size,
        schema_heads=schema_heads,
        created_at=created_at,
    )
    _log.info("upgrade.snapshot_created dir=%s bytes=%s pruned=%s", snapshot_dir, size, len(pruned))
    return snapshot


def _output_dir_error(path: Path, exc: OSError) -> str:
    """The actionable abort text for an unusable snapshot/output directory.

    A bare ``PermissionError`` traceback is exactly the failure the container
    path must never produce: the operator needs to know WHICH directory, WHICH
    uid, and WHAT to run. The compose deployment pre-creates and chowns
    ``/backups`` in the image and mounts it as a named volume for this reason;
    an operator-supplied bind mount must match the container user.
    """
    uid = getattr(os, "getuid", lambda: "?")()
    return (
        f"the snapshot directory {path} is not writable by this process (uid {uid}): {exc}. "
        "The container writes snapshots as its own unprivileged user, so the directory must be writable by it — "
        "use the compose deployment's snapshot volume, or pre-create a bind-mounted directory owned by the container user "
        f"(chown -R <container-uid>:<container-gid> {path}). "
        "On Kubernetes the snapshot PersistentVolumeClaim must be writable by the migration Job's uid/fsGroup (the chart "
        "uses 1000): set migration.snapshot.existingClaim to a pre-created claim whose mounted volume is writable by "
        f"uid/group 1000, or use a StorageClass that honours fsGroup. Nothing has been changed."
    )


def _database_is_pristine(db_url: str, *, timeout_seconds: int = 15) -> bool:
    """True only for a database with NO application tables (a first install).

    A fresh ``docker compose up`` must not demand snapshot headroom or write
    a snapshot of an empty database. Ambiguity (any table present, or the
    probe failing) reads as NOT pristine, so an upgrade always takes a
    snapshot.
    """
    import psycopg

    from farna.db.url_utils import psycopg_connect_args

    try:
        dsn, password = psycopg_connect_args(db_url)
        with psycopg.connect(dsn, connect_timeout=timeout_seconds, password=password) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'")
            row = cur.fetchone()
    except Exception as exc:
        _log.warning("upgrade.pristine_probe_failed error=%s", exc)
        return False
    if not row or not isinstance(row[0], int):
        return False
    return int(row[0]) == 0


def _resolve_pg_bin_dir(bin_dir: Path | None) -> Path:
    """Resolve the bundled pg/ binaries directory (param > env > install default)."""
    if bin_dir is not None:
        return bin_dir
    from_env = os.environ.get("FARNA_CONTROL_BUNDLED_BIN_DIR")
    if from_env:
        return Path(from_env)
    return Path(sys.prefix) / "bundled" / "bin"


def _resolve_pg_dump(bin_dir: Path | None) -> str:
    """Resolve the pg_dump executable both deployment paths can reach.

    Order: an EXPLICIT bundled dir (param, then ``FARNA_CONTROL_BUNDLED_BIN_DIR``)
    — the native bundle always provides one — then the bundle's own
    ``<prefix>/bundled/bin``, then ``pg_dump`` on PATH. The container image
    installs the PostgreSQL client tools on PATH and ships no ``bundled/``
    tree, so without the PATH step the compose path could never take a
    snapshot. An explicitly given directory that lacks pg_dump is NOT a silent
    PATH fallback: naming a directory is a statement of where the binary is.
    """
    explicit = bin_dir
    if explicit is None:
        from_env = os.environ.get("FARNA_CONTROL_BUNDLED_BIN_DIR")
        explicit = Path(from_env) if from_env else None
    if explicit is not None:
        return _binary(explicit, "pg_dump")
    bundled = _resolve_pg_bin_dir(None)
    if (bundled / binary_name("pg_dump")).exists():
        return _binary(bundled, "pg_dump")
    on_path = shutil.which("pg_dump")
    if on_path is None:
        raise UpgradeError(f"no pg_dump found: neither the bundled {bundled / binary_name('pg_dump')} nor pg_dump on PATH. Install the PostgreSQL client tools (or run from a bundle that ships them) — the upgrade is refused because it cannot take a snapshot.")
    return on_path


#: ``pg_dump --version`` prints e.g. ``pg_dump (PostgreSQL) 17.2 (Debian 17.2-1)``.
_PG_DUMP_VERSION_RE = re.compile(r"pg_dump \(PostgreSQL\) (\d+)")
#: Versioned client binaries a distro installs beside the default ``pg_dump``.
_PG_DUMP_MAJOR_CANDIDATES = (
    "pg_dump{major}",
    "pg_dump-{major}",
    "/usr/lib/postgresql/{major}/bin/pg_dump",
    "/usr/pgsql-{major}/bin/pg_dump",
)


def pg_dump_client_major(executable: str) -> int | None:
    """The major of a ``pg_dump`` client, or ``None`` when it cannot be read.

    An undeterminable version never blocks a dump by itself: the caller treats
    ``None`` as "unknown" and lets pg_dump's own failure name the real problem.
    The probe exists to catch the opposite, silent case early - a client OLDER
    than the server, which pg_dump refuses part-way through a dump.
    """
    resolved = shutil.which(executable) or executable
    # Popen (not run/check_output) is deliberate: the dump producers' tests
    # patch `subprocess.run` to capture the pg_dump argv, and that patch also
    # intercepts `check_output`, so this version probe must stay off it.
    try:
        process = subprocess.Popen(  # nosec B603 — literal argv, never shell=True  # noqa: S603
            [resolved, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return None
    try:
        stdout, _ = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return None
    if not isinstance(stdout, str):
        return None
    match = _PG_DUMP_VERSION_RE.search(stdout)
    if match is None:
        return None
    return int(match.group(1))


def server_major_version(db_url: str, *, timeout_seconds: int = 5) -> int | None:
    """The target server's major (``server_version_num // 10000``), or ``None``.

    An unreachable server is NOT an error here: pg_dump would fail with the same
    connection problem and a clearer driver message, so the guard degrades to
    unknown and lets the dump be the authority.
    """
    import psycopg

    from farna.db.url_utils import psycopg_connect_args

    try:
        dsn, password = psycopg_connect_args(db_url)
        with psycopg.connect(dsn, connect_timeout=timeout_seconds, password=password) as conn, conn.cursor() as cur:
            cur.execute("SHOW server_version_num")
            row = cur.fetchone()
    except Exception as exc:
        _log.warning("upgrade.server_version_unreadable error=%s", exc)
        return None
    if not row or row[0] is None:
        return None
    try:
        return int(row[0]) // 10000
    except (TypeError, ValueError):
        return None


def _find_matching_pg_dump(server_major: int) -> str | None:
    """A discoverable pg_dump at least *server_major* new, or ``None``."""
    for template in _PG_DUMP_MAJOR_CANDIDATES:
        candidate = template.format(major=server_major)
        executable = shutil.which(candidate)
        if executable is None:
            continue
        major = pg_dump_client_major(executable)
        if major is not None and major >= server_major:
            return executable
    return None


def assert_pg_dump_supports_server(db_url: str, executable: str) -> str:
    """Return a pg_dump that can dump the target server, or raise actionably.

    A pg_dump client OLDER than the server cannot take a reliable dump (it
    refuses the unsupported major part-way), so a bundle shipping the PostgreSQL
    16 client cannot back up a 17 or 18 server. Both majors are probed up front;
    an older client is replaced by a matching versioned client on the host when
    one is discoverable, otherwise the caller fails early with the install
    command in the message rather than after a partial dump.
    """
    client_major = pg_dump_client_major(executable)
    if client_major is None:
        _log.warning("upgrade.pg_dump_version_unknown executable=%s - relying on pg_dump's own error", executable)
        return executable
    server_major = server_major_version(db_url)
    if server_major is None:
        _log.warning("upgrade.pg_server_version_unknown executable=%s - relying on pg_dump's own error", executable)
        return executable
    if client_major >= server_major:
        return executable
    replacement = _find_matching_pg_dump(server_major)
    if replacement is not None:
        _log.warning(
            "upgrade.pg_dump_client_upgraded client_major=%s server_major=%s executable=%s",
            client_major,
            server_major,
            replacement,
        )
        return replacement
    raise RuntimeError(
        f"pg_dump {client_major} (client) is OLDER than the PostgreSQL {server_major} server it must dump, so it cannot take a reliable backup. "
        f"Install the PostgreSQL {server_major} client tools (for example `apt-get install postgresql-client-{server_major}`) "
        f"or point pg_dump at a matching binary, then retry.",
    )


def _alembic_heads() -> list[str]:
    """The OLD runtime's current alembic head(s) (``["unknown"]`` placeholder).

    The ``Config`` comes from :func:`farna.db.health_checks.build_alembic_config`
    - the ONE place ``script_location`` is pinned to the installed migration
    tree. Building it here from ``alembic.ini`` alone reused that file's
    RELATIVE ``script_location``, so a native install (whose helper runs from
    whatever directory the operator is in) could not resolve
    ``src/farna/db/migrations`` and reported unknown heads. Delegating also
    keeps this resolver identical to the boot fast-path's resolution (FAR-2986).
    """
    try:
        from alembic.script import ScriptDirectory

        from farna.db.health_checks import build_alembic_config

        return sorted(ScriptDirectory.from_config(build_alembic_config()).get_heads())
    except Exception as exc:
        _log.warning("upgrade.alembic_heads_unresolved error=%s", exc)
        return ["unknown"]  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)


def migration_pending(db_url: str, *, code_heads: list[str] | None = None) -> bool | None:
    """Is the DATABASE behind the code that is about to boot?

    True  — a migration is pending: a snapshot is the recovery point.
    False — the database is already at head: nothing this boot runs can change
            the schema, so a snapshot would only churn recovery points.
    None  — the question cannot be answered (unreadable database or code tree);
            the caller takes the snapshot, because an unproven "nothing to do"
            must never cost the recovery point.

    The comparison is set equality: a database that records a revision the code
    does not ship is AHEAD (ADR 072: the boot reports the release distance and
    skips the migration it does not own - it is never silently treated as
    "pending" for migration purposes, though this conservative helper still
    treats an unequal set as taking a recovery point).
    """
    heads = code_heads if code_heads is not None else _alembic_heads()
    if not heads or "unknown" in heads:
        return None
    db_heads = _database_revisions(db_url)
    if not db_heads or "unknown" in db_heads:
        return None
    return set(db_heads) != set(heads)


def _write_restore_manifest(snapshot_dir: Path, *, created_at: str, checksum: str, size: int, schema_heads: list[str]) -> None:
    """Write the restore-compatible manifest the installer's printed command needs.

    ``farna-control restore`` hard-requires ``backup-info.json`` (shape-validated +
    checksum-verified). Without it the installer's "restore later with" hint
    refuses immediately. The snapshot is written as a legacy-shaped archive
    (no ``manifest_version`` -> accepted) carrying the dump checksum and the
    schema version at backup time (so restore's downgrade guard can warn or
    refuse). ``fernet_key_hash`` is intentionally absent: re-encryption only
    engages when ``credentials_references.json`` exists, which the snapshot
    does not carry (the full pre-restore DB lives in the SQL dump).

    ``dump_complete`` is the dump-time completeness attestation FAR-2667 adds:
    the caller has already verified pg_dump's completion trailer, so restore
    can re-verify the SAME trailer rather than trusting the checksum alone.
    """
    restore_manifest = {
        "snapshot_for_upgrade": True,
        "manifest_version": SNAPSHOT_MANIFEST_VERSION,
        "backup_type": "pre-upgrade-snapshot",
        "timestamp": created_at,
        "schema_versions": schema_heads,
        "db_version": "unknown",  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)
        "dump_name": _DUMP_NAME,
        "dump_bytes": size,
        "dump_format": "plain",
        "dump_complete": True,
        "file_checksums": {_DUMP_NAME: checksum},
    }
    # 0600 fd creation: the manifest is never briefly exposed at umask mode.
    fd = os.open(str(snapshot_dir / _RESTORE_MANIFEST_NAME), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _PRIVATE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(restore_manifest, f, indent=2, sort_keys=True)


def main(argv: list[str] | None = None) -> int:
    """CLI entry both deployment paths invoke: dump, verify, print the path.

    Two modes, one callable behind them:

    * ``--data-dir`` — the NATIVE path (install.sh). The dump URL is resolved
      from the data dir's state.json + secrets.json.
    * ``--db-url`` + ``--output-dir`` — the CONTAINER path
      (``deploy/supervisor/entrypoint.sh``, before ``alembic upgrade heads``).

    A snapshot is taken only when a migration is actually PENDING. A pristine
    database (first install) and a database already at head are both no-ops:
    one diagnostic line on stderr, nothing on stdout, exit 0. The pending
    decision is made INSIDE :func:`pre_upgrade_dump`, so the native installer
    (which runs the OLD installation's helper against the NEW bundle) cannot
    bypass it; pass ``--target-bundle`` so the comparison is against the
    release that is about to boot. That is what stops a crash-looping release —
    or a plain installer re-run — from rotating its own pre-upgrade recovery
    point away.

    STDOUT CARRIES EXACTLY ONE LINE ON SUCCESS: the snapshot directory (or
    nothing at all when no snapshot was needed). install.sh captures the whole
    stdout as the path, so every diagnostic goes to stderr.

    EVERY failure exits 1 with one actionable ``ERROR:`` line — never a
    traceback: an unusable /backups directory, a missing pg_dump and a
    half-written dump all have to be legible to whoever is watching the boot.
    """
    parser = argparse.ArgumentParser(prog="python -m farna.launcher.upgrade", description="Pre-upgrade database snapshot")
    parser.add_argument("--data-dir", type=Path, default=None, help="Bundled launcher data dir (native path)")
    parser.add_argument("--bin-dir", type=Path, default=None, help="Bundled pg/ binaries dir override (packaging seam)")
    parser.add_argument("--db-url", default=None, help="Database URL to dump — use the OWNER/admin role (container path)")
    parser.add_argument("--output-dir", type=Path, default=None, help="Directory that holds snapshot directories (container path; e.g. /backups)")
    parser.add_argument("--release", default=None, help="Release token recorded in the snapshot directory name")
    parser.add_argument(
        "--target-bundle",
        type=Path,
        default=None,
        help=("Extracted NEW bundle whose migration tree decides whether a migration is pending (native path). Without it the helper's own code is the target — wrong for the installer, which runs the OLD installation's helper against the NEW bundle."),
    )
    parser.add_argument(
        "--skip-if-pristine",
        action="store_true",
        default=False,
        help="Exit 0 without a snapshot when the database has NO application tables (a fresh install is not an upgrade)",
    )
    args = parser.parse_args(argv)
    scrub_os_environment()
    if (args.data_dir is None) == (args.db_url is None):
        parser.error("pass exactly one of --data-dir (native) or --db-url (container)")
    if args.db_url is not None and args.output_dir is None:
        parser.error("--db-url requires --output-dir")
    # Narrow the mutually-exclusive source WITHOUT an assert inside the
    # try-except below: that block catches Exception, so an assert there would
    # be swallowed (Sonar S5779). The parser above has already enforced exactly
    # one source, and --db-url requires --output-dir.
    db_url = args.db_url
    data_dir = args.data_dir
    output_dir = args.output_dir
    if db_url is not None:
        assert output_dir is not None  # parser-enforced
    else:
        assert data_dir is not None  # parser-enforced
    try:
        snapshot: SnapshotRef | None
        if db_url is not None:
            # The compose path passes a SQLAlchemy asyncpg URL; psycopg and
            # pg_dump require the libpq form. take_upgrade_snapshot normalises
            # (and strips the password) in the ONE shared place, so the probes
            # here go through the same helper rather than a second rewrite.
            if args.skip_if_pristine and _database_is_pristine(db_url):
                print("Fresh database (no application tables) — no pre-upgrade snapshot needed.", file=sys.stderr)  # noqa: T201
                return 0
            if migration_pending(db_url) is False:
                print("Database is already at the code's migration head — no migration is pending, so no pre-upgrade snapshot was taken.", file=sys.stderr)  # noqa: T201
                return 0
            snapshot = take_upgrade_snapshot(db_url, output_dir, release=args.release, bin_dir=args.bin_dir)
        else:
            snapshot = pre_upgrade_dump(
                data_dir,
                bin_dir=args.bin_dir,
                release=args.release,
                target_bundle=args.target_bundle,
            )
    except UpgradeError as exc:
        # Actionable installer/entrypoint abort text: never a bare traceback.
        print(f"ERROR: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    except Exception as exc:  # the boot must abort legibly, never trace
        _log.exception("upgrade.snapshot_unexpected_failure")
        print(f"ERROR: the pre-upgrade snapshot failed unexpectedly ({type(exc).__name__}: {exc}) — the boot is aborted and NO migration was applied. Nothing has been changed.", file=sys.stderr)  # noqa: T201
        return 1
    if snapshot is None:
        # The shared helper made the pending decision (see its docstring): no
        # migration can change this database, so no recovery point is owed.
        print("No migration is pending against the target release — no pre-upgrade snapshot was taken.", file=sys.stderr)  # noqa: T201
        return 0
    # The installer/entrypoint captures the FINAL stdout line as the snapshot path.
    print(snapshot.directory)  # noqa: T201
    return 0


# ---------------------------------------------------------------------------
# The full `farna-control upgrade` flow (FAR-675, ADR 031 Decision 7)
#
# Stage order (destructive last):
#   1. fetch the target bundle; SIGNATURE-verify the release manifest;
#      verify the tarball sha256 against it BEFORE extraction. --from-file
#      is the offline escape hatch (operator-provided manifest + sig).
#   2. Pre-flight refusals BEFORE the swap: PG major vs PG_VERSION (hard,
#      never auto-initdb; the manual pg_upgrade remediation per the ADR's
#      bundled-PG-16-only policy); readable release skew is REPORTED (ADR 072)
#      and never refused; unreadable live state stays fail-closed; quantified
#      disk incl. dump headroom.
#   3. ENFORCED pre-upgrade pg_dump (--skip-backup is the loud flag).
#   4. Service-aware stop (the FAR-674 systemd user unit when installed,
#      else the foreground lock holder) + no-live-process abort (exe/cwd
#      scan naming the PID - the locked-file failure class).
#   5. Atomic `current` symlink swap (POSIX rename(2); Windows
#      junction/rename swap = TODO(P3)) + the upgrade.json marker written
#      BEFORE the boot (the FAR-674 degraded-within-N seam).
#   6. Boot the new bundle's lifespan migrations via its own launcher
#      (`launcher start`) + /healthz gate; on failure: hard refusal
#      printing the snapshot path + the exact manual restore command
#      restoring BOTH binary AND data (forward-migrated-schema wording).
#      NO automatic restore in v1 - the fast-follow design is recorded in
#      ADR 031 Decision 7 (referenced in the message).
#   7. Retention: keep the last 2 version dirs; sweep caches; NEVER delete
#      a state.json-referenced dir; repair a dangling `current` symlink.
# ---------------------------------------------------------------------------

UPGRADE_MARKER_FILENAME = "upgrade.json"
UPGRADE_MARKER_SCHEMA_VERSION = 1
UPGRADE_MARKER_INTENT = "intent"
UPGRADE_MARKER_COMMITTED = "committed"
UPGRADE_MARKER_FALLBACK = "fallback"
UPGRADE_MARKER_ACKNOWLEDGED = "acknowledged"
#: Capability sentinel a release ships once it enforces the upgrade-marker gate
#: (and consumes the one-shot fallback token). The boot gate refuses to fall
#: back to a previous release that lacks this marker, because that release
#: cannot enforce the one-shot refusal or provide `acknowledge-upgrade-failure`.
UPGRADE_MARKER_GATE_CAPABILITY = "farna-upgrade-marker-gate-v1"
_UPGRADE_MARKER_STATES = frozenset({UPGRADE_MARKER_INTENT, UPGRADE_MARKER_COMMITTED, UPGRADE_MARKER_FALLBACK, UPGRADE_MARKER_ACKNOWLEDGED})


def clear_restore_schema_pin(data_dir: Path, *, reason: str) -> bool:
    """Clear the post-restore schema pin as part of an EXPLICIT forward upgrade.

    The pin a restore records is a migration ceiling. Only an explicit operator
    forward upgrade (``farna-control upgrade <version>`` or ``farna-control
    upgrade forward``) commits to migrating the restored schema forward and may
    clear it; a plain boot reads the pin and refuses, never clearing it.
    """
    from farna.launcher import restore

    try:
        removed = restore.clear_schema_pin(data_dir)
    except OSError as exc:
        raise UpgradeError(f"could not clear the post-restore schema pin in {data_dir}: {exc}") from exc
    if removed:
        _log.warning("upgrade.schema_pin_cleared data_dir=%s reason=%s", data_dir, reason)
    else:
        _log.info("upgrade.schema_pin_absent data_dir=%s reason=%s", data_dir, reason)
    return removed


_RETAINED_VERSIONS = 2
_CACHE_PREFIXES = (".staging-", ".downloads-", ".current.new.", ".mxc.staging.", ".mxc.previous.")
_MXC_DIRNAME = "mxc"
_MXC_BUILD_INFO_NAME = "build-info.json"
_MXC_LICENSE_NAME = "LICENSE"
_MXC_STAGING_PREFIX = ".mxc.staging."
_MXC_BACKUP_PREFIX = ".mxc.previous."
_DEFAULT_BOOT_TIMEOUT = 600.0
_BOOT_POLL_INTERVAL = 0.5
# How long the boot teardown waits for the SAQ system worker's health port to
# come free once the booted launcher and its children are confirmed gone
# (FAR-3115). A just-stopped listener releases its socket within milliseconds;
# the window is bounded so a survivor FAILS the upgrade loudly rather than
# hanging it.
_BOOT_PORT_FREE_TIMEOUT_SECONDS = 15.0
# How long the verified stop waits for the boot child itself to be reaped
# before the process-group kill takes over as the FALLBACK (FAR-3115).
_BOOT_CHILD_REAP_TIMEOUT_SECONDS = 5.0
# The MEASURED late-bind latency: canary run 48652887969 had `run_boot` report
# success ("upgraded 0.4.8 -> 0.4.8") with the port free, then ~16s LATER PID
# 100076 bound 127.0.0.1:8081. The supervisor spawns the SAQ system worker
# through a shim in its OWN session, so a boot stopped while that worker was
# still starting binds the port long after the launcher is gone. This figure is
# defined ONCE so the settle window below can be pinned against it by a test: a
# window shorter than the measured latency is what let the worker survive.
_DOCUMENTED_LATE_BIND_SECONDS = 16.0
# Margin on top of the measured latency: the reading is one sample from one
# host, and the worker's bind also waits on its own startup work (imports, DB
# pool, migration-head check), so the window must not sit exactly on the
# observed number.
_BOOT_PORT_SETTLE_MARGIN_SECONDS = 4.0
# A single "free" reading is not proof the boot left no system worker: the port
# must STAY free for this whole window, and a holder that appears inside it is
# reaped (see _settle_system_worker_port). This is deliberately at least
# _DOCUMENTED_LATE_BIND_SECONDS + _BOOT_PORT_SETTLE_MARGIN_SECONDS (20s); a
# test (test_the_settle_window_covers_the_documented_late_bind_latency) fails a
# future shrink.
_BOOT_PORT_SETTLE_SECONDS = 20.0
_BOOT_PORT_SETTLE_POLL_SECONDS = 0.2
# A late-binding worker that appears during the settle window is reaped only
# when the boot can PROVE it started it (snapshot membership, live descent, or
# a data-dir reference); the signal is then SIGTERM, this bounded grace, then an
# identity-checked SIGKILL if it survives.
_BOOT_REAP_GRACE_SECONDS = 3.0
# After the SIGKILL, how long to wait for the kernel to release the port.
_BOOT_REAP_SETTLE_SECONDS = 2.0
_RELEASES_DOWNLOAD_BASE = "https://github.com/farnalabs/farna-control/releases/download"
_RELEASE_MANIFEST_NAME = "RELEASE_MANIFEST.json"
_LAUNCHER_NAME = "launcher"
_PRESSURE_RESTORE_MANIFEST_NAME = _RESTORE_MANIFEST_NAME


def default_install_root() -> Path:
    """Per-user install root (install.sh's own default + env override)."""
    return env_contract.default_install_root()


def _strip_bundle_prefix(version_text: str) -> str:
    """The version-dir name for `bundle-v<v>` / `v<v>` / bare `<v>` targets."""
    return version_text.removeprefix("bundle-v").removeprefix("v")


_VERSION_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")


def _validate_version_segment(version_text: str) -> str:
    """Fail closed unless `version_text` is a single safe path/URL segment.

    The value is interpolated into a download filename and a release URL, so
    only `[A-Za-z0-9._-]+` is allowed; empty, dot-only (`.`/`..`), separator,
    whitespace and newline values are refused (GitHub #1176).
    """
    if _VERSION_SEGMENT_RE.fullmatch(version_text) is None or not version_text.strip("."):
        raise UpgradeError(f"invalid --version {version_text!r}: only letters, digits, '.', '_' and '-' are allowed")
    return version_text


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """0600-creation crash-atomic JSON write (temp + fsync + os.replace).

    The fsync closes the crash window: an upgrade.json marker written just
    before a power loss must be on disk when the next boot reads it (the
    FAR-674 degraded-window seam keys off exactly this file). The marker is
    written to a sibling temp file and atomically renamed over the target, so
    the new intent/committed/fallback transitions can never leave a truncated
    or unparseable marker behind. On POSIX the parent directory is fsynced
    after the rename so the new directory entry itself survives power loss
    (the same guarded directory fsync as :func:`farna.launcher.state.save_state`).
    """
    tmp_fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp_name).replace(path)
        if os.name == "posix":
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp_name).unlink()
        raise


def _sha256_file(path: Path) -> str:
    """Chunked sha256 (release artifacts exceed memory)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _version_sort_key(name: str) -> tuple[int, int, int]:
    """Numeric version ordering (1.2.10 sorts after 1.2.9)."""
    numbers: list[int] = []
    for chunk in name.split("."):
        try:
            numbers.append(int(chunk))
        except ValueError:
            numbers.append(-1)
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


@dataclass(frozen=True)
class UpgradeResult:
    """Outcome of one completed `farna-control upgrade` run."""

    previous_version: str
    version: str
    snapshot: Path | None
    marker_path: Path
    pruned: list[str]


def write_upgrade_marker(
    data_dir: Path,
    *,
    previous_version: str,
    version: str,
    pre_upgrade_snapshot: Path | None,
    upgraded_at: float,
    state: str = UPGRADE_MARKER_INTENT,
    fallback_used: bool = False,
    fallback_boot_consumed: bool = False,
    install_root: Path | None = None,
) -> Path:
    """Write the durable upgrade state marker before or after the boot gate.

    The intent marker is fsynced before the stack is stopped. A healthy boot
    changes it to ``committed``; an uncommitted native boot changes it to
    ``fallback`` exactly once. This file is the hand-off to both systemd and
    orchestrators, so a missing or incomplete transition fails closed.
    """
    if state not in _UPGRADE_MARKER_STATES:
        raise UpgradeError(f"invalid upgrade marker state: {state!r}")
    marker_path = data_dir / UPGRADE_MARKER_FILENAME
    payload = {
        "schema_version": UPGRADE_MARKER_SCHEMA_VERSION,
        "state": state,
        "upgraded_at": upgraded_at,
        "previous_version": previous_version,
        "target_version": version,
        "pre_upgrade_snapshot": str(pre_upgrade_snapshot) if pre_upgrade_snapshot is not None else None,
        "fallback_used": fallback_used,
        "fallback_boot_consumed": fallback_boot_consumed,
        "install_root": str(install_root) if install_root is not None else None,
    }
    _write_private_json(marker_path, payload)
    return marker_path


def update_upgrade_marker(
    data_dir: Path,
    *,
    state: str,
    fallback_used: bool | None = None,
    fallback_boot_consumed: bool | None = None,
) -> Path:
    """Update an existing marker without losing its recovery provenance."""
    if state not in _UPGRADE_MARKER_STATES:
        raise UpgradeError(f"invalid upgrade marker state: {state!r}")
    marker_path = data_dir / UPGRADE_MARKER_FILENAME
    from farna.launcher.supervisor import read_upgrade_marker

    marker = read_upgrade_marker(marker_path)
    if marker is None:
        raise UpgradeError(f"cannot update missing upgrade marker: {marker_path}")
    marker["state"] = state
    if fallback_used is not None:
        marker["fallback_used"] = fallback_used
    if fallback_boot_consumed is not None:
        marker["fallback_boot_consumed"] = fallback_boot_consumed
    _write_private_json(marker_path, marker)
    return marker_path


def _upgrade_marker_recovery_resolved(state: object, fallback_used: object) -> bool:
    """Single-source predicate: has the marker's recovery been resolved?

    Resolved means the operator acknowledged the failure (``acknowledged``) or
    the upgrade committed cleanly (``committed`` with ``fallback_used`` False).
    ``committed`` combined with ``fallback_used=True`` is inconsistent and is
    deliberately NOT resolved, so both the boot gate and the upgrade guard
    fail closed on it.
    """
    if state == UPGRADE_MARKER_ACKNOWLEDGED:
        return True
    return state == UPGRADE_MARKER_COMMITTED and fallback_used is False


def acknowledge_upgrade_failure(data_dir: Path) -> Path:
    """Explicitly clear the one-shot fallback refusal after operator review."""
    return update_upgrade_marker(data_dir, state=UPGRADE_MARKER_ACKNOWLEDGED)


def _refuse_upgrade_after_unacknowledged_failure(data_dir: Path) -> None:
    """Refuse a further upgrade until a prior failed upgrade is acknowledged (D2)."""
    from farna.launcher.supervisor import read_upgrade_marker

    marker_path = data_dir / UPGRADE_MARKER_FILENAME
    marker = read_upgrade_marker(marker_path)
    if marker is None:
        if marker_path.is_file():
            raise UpgradeError(f"Refusing upgrade: upgrade recovery marker {marker_path} is unreadable or not a JSON object; repair or remove the corrupt marker after review")
        return
    if "state" not in marker and "fallback_used" not in marker:
        return
    state = marker.get("state")
    fallback_used = marker.get("fallback_used", False)
    if _upgrade_marker_recovery_resolved(state, fallback_used):
        return
    raise UpgradeError(f"Refusing upgrade: the previous upgrade left {marker_path} in state {state!r} (fallback_used={fallback_used!r}); acknowledge the failed upgrade after review before upgrading again: farna-control acknowledge-upgrade-failure")


def restore_guidance(
    *,
    snapshot: Path | None,
    previous_version: str,
    install_root: Path,
    data_dir: Path,
    prior_link_target: str | None = None,
) -> str:
    """The exact manual restore command — and exactly what it restores.

    With a *snapshot*: BOTH the binary and the data. The attempted upgrade's
    boot may have forward-migrated the schema past the old bundle's head, so
    restoring the old binary ALONE is not sufficient — the snapshot carries the
    pre-migration rows AND the pre-migration ``alembic_version``.

    Without a *snapshot* (no migration was pending, or ``--skip-backup`` ran
    with its own verified snapshot elsewhere): ONLY the ``current`` symlink.
    The wording says so instead of claiming a data restore that the emitted
    command does not perform.

    NO automatic restore ran (none exists in v1; the fast-follow design -
    temp dir + verify + atomic exchange, gated on never-reached-healthy - is
    recorded in ADR 031 Decision 7, referenced here per the ADR policy).

    *prior_link_target* names the version dir that still holds the OLD
    binary's bytes: a re-run of the same version keeps the previous bytes
    at ``versions/<v>.prev-<ts>``, so the link target names THAT dir and
    never the fresh copy sitting at ``versions/<v>``.
    """
    fault = "NO automatic restore ran (none exists in v1; the fast-follow design is recorded in\nADR 031 Decision 7)."
    link_version = prior_link_target if prior_link_target is not None else previous_version
    link_cmd = f"ln -sfn versions/{link_version} {install_root / 'current'}"
    # The MXC executor tree at <install_root>/mxc is published alongside
    # `current`, so a manual rollback must restore the matching tree too: copy
    # it back from the previous version dir when that dir ships one, or remove
    # a newly installed tree when the previous version predates MXC.
    mxc_restore_cmd = ""
    old_mxc = install_root / "versions" / link_version / _MXC_DIRNAME
    current_mxc = install_root / _MXC_DIRNAME
    if old_mxc.is_dir():
        mxc_restore_cmd = f"rm -rf {shlex.quote(str(current_mxc))} && cp -a {shlex.quote(str(old_mxc))} {shlex.quote(str(current_mxc))}"
    elif current_mxc.exists() or current_mxc.is_symlink():
        mxc_restore_cmd = f"rm -rf {shlex.quote(str(current_mxc))}"
    if snapshot is None:
        body = "Manual restore - this re-points `current` back to the previous binary ONLY.\nNo pre-upgrade snapshot was taken for this attempt (no migration was pending), so the\nDATABASE IS NOT RESTORED by this command and no data restore is needed."
        command = link_cmd + (f" && {mxc_restore_cmd}" if mxc_restore_cmd else "")
        return f"{fault}\n{body}\nExact manual restore command:\n  {command}"
    head = "Manual restore - this restores BOTH the binary AND the data. The attempted upgrade's\nboot may have forward-migrated the database schema past the old bundle's migration\nhead, so restoring the old binary ALONE is not sufficient."
    # NO `--db-url`: a native operator's shell has no DATABASE_ADMIN_URL (the
    # launcher exports the bundled endpoints to its own children, never to the
    # operator), so naming `"$DATABASE_ADMIN_URL"` printed a command that could
    # not run. `restore --data-dir` resolves the bundled cluster from the data
    # dir's own config.env, stops the writers itself, brings ONLY the bundled
    # PostgreSQL back for the dump and replay, then leaves the stack stopped —
    # that is the whole copy-pasteable recovery.
    restore_cmd = f"farna-control restore {snapshot} --data-dir {data_dir} --yes"
    compound = link_cmd + (f" && {mxc_restore_cmd}" if mxc_restore_cmd else "") + " && " + restore_cmd
    return f"{fault}\n{head}\nPre-upgrade snapshot: {snapshot}\nExact manual restore command:\n  {compound}"


def _temp_owner_pid(name: str) -> int | None:
    """The trailing pid suffix of a swap/sweep temp name, or None.

    The temp names the callers build always end in the ASCII-decimal
    ``os.getpid()`` suffix (``.<link>.new.<pid>`` etc.), so only the trailing
    run of ASCII digits is inspected. Hand-rolled rather than
    ``re.search(r"(\\d+)$", name)``: that anchored unbounded quantifier makes
    the engine retry every start position when the string ends in a non-digit,
    which is super-linear on a long digit run (S8786).
    """
    trimmed = name.rstrip("0123456789")
    if len(trimmed) == len(name):
        return None
    return int(name[len(trimmed) :])


def sweep_symlink_temps(link_path: Path) -> None:
    """Remove stale `.current.new.<pid>` temps from earlier crashed swaps.

    A temp owned by a LIVE pid is another concurrent swap's in-flight link —
    never swept (only the owning process's crash leaves it stale).
    """
    with contextlib.suppress(OSError):
        for stale in link_path.parent.glob(f".{link_path.name}.new.*"):
            owner_pid = _temp_owner_pid(stale.name)
            if owner_pid is not None and _pid_alive(owner_pid):
                continue
            with contextlib.suppress(OSError):
                if stale.is_symlink() or stale.is_file():
                    stale.unlink()
                elif stale.is_dir():  # pragma: no cover - unexpected
                    shutil.rmtree(stale, ignore_errors=True)


def sweep_upgrade_caches(install_root: Path) -> list[str]:
    """Sweep stale `.staging-*` / `.downloads-*` / `.current.new.*` debris.

    The download/extract caches land here when an interrupted run dies;
    retention NEVER touches a state.json-referenced (versioned) dir. Temps
    carrying a LIVE pid suffix are concurrent runs' working state — skipped.
    """
    pruned: list[str] = []
    if not install_root.is_dir():
        return pruned
    with contextlib.suppress(OSError):
        for entry in install_root.iterdir():
            if not any(entry.name.startswith(prefix) for prefix in _CACHE_PREFIXES):
                continue
            owner_pid = _temp_owner_pid(entry.name)
            if owner_pid is not None and _pid_alive(owner_pid):
                continue
            try:
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
                elif entry.is_dir():
                    shutil.rmtree(entry)
            except OSError:
                continue
            pruned.append(entry.name)
    return pruned


def atomic_symlink_swap(link_path: Path, target_value: str) -> None:
    """The POSIX crash-safe `current` rename swap (the swap primitive).

    A temp sibling symlink is built then rename(2)'d OVER the incumbent, so
    a crash mid-swap leaves either the old or the new link - never a
    missing `current`. Stale temps from earlier crashed swaps are swept
    first; a hard failure (a locked/dead target, a full volume) RAISES
    rather than half-swapping. TODO(P3): the Windows junction/rename swap
    seam substitutes for the POSIX symlink swap here.
    """
    if sys.platform == "win32":
        raise UpgradeError("the `current` symlink swap is POSIX-only (TODO(P3): the Windows seam swaps over a junction via rename)")
    sweep_symlink_temps(link_path)
    temp_link = link_path.parent / f".{link_path.name}.new.{os.getpid()}"
    with contextlib.suppress(OSError):
        temp_link.unlink()
    temp_link.symlink_to(target_value)
    try:
        temp_link.replace(link_path)
    except OSError:
        with contextlib.suppress(OSError):
            temp_link.unlink()
        raise


def no_live_process_inside(target_root: Path) -> None:
    """Refuse when a LIVE process has exe or cwd inside *target_root*.

    Covers the locked-file failure class: a still-running binary/library
    from the version dir about to be swapped. Names every offending PID.
    The UPGRADING PROCESS ITSELF is excluded: self-upgrades re-run the CLI
    whose executable shim lives inside the scanned incumbent dir — without
    the self-exclusion every self-upgrade aborts on its own process.
    POSIX-only (the /proc scan); the flow's own platform gate refuses the
    remaining platforms before reaching here.
    """
    if os.name != "posix":
        # The flow's own platform gate refuses non-POSIX first; nothing on
        # that path reads /proc (the Linux-first P1a scan shape).
        return
    resolved_root = os.path.realpath(str(target_root))
    own_pid = os.getpid()
    own_exe = os.path.realpath(sys.executable)
    offenders: list[str] = []
    for proc_entry in Path("/proc").iterdir():
        if not proc_entry.name.isdigit():
            continue
        pid = int(proc_entry.name)
        try:
            exe = str((proc_entry / "exe").readlink())
            cwd = str((proc_entry / "cwd").readlink())
        except OSError:
            continue
        if pid == own_pid or os.path.realpath(str(exe)) == own_exe:
            continue
        cwd_real = os.path.realpath(str(cwd))
        if exe == resolved_root or exe.startswith(resolved_root + os.sep) or cwd_real == resolved_root or cwd_real.startswith(resolved_root + os.sep):
            offenders.append(f"pid {proc_entry.name} (cwd={cwd}, exe={exe})")
    if offenders:
        raise UpgradeError(f"Refusing: live processes remain inside {resolved_root} - stop them first:\n  " + "\n  ".join(offenders))


def repair_current_symlink(install_root: Path) -> str | None:
    """Repair a dangling `current` symlink to last-known-good.

    Re-points (atomic_symlink_swap) to the newest remaining version dir.
    NEVER deletes anything - the resolved `current` target is the version
    bookkeeping treats as the data dir's live companion.
    """
    link = install_root / "current"
    versioned_root = install_root / "versions"
    if not versioned_root.is_dir():
        return None
    names = sorted(
        (entry.name for entry in versioned_root.iterdir() if entry.is_dir() and not entry.name.startswith(".")),
        key=_version_sort_key,
        reverse=True,
    )
    if not names:
        return None
    if link.is_symlink():
        try:
            resolved_link = link.resolve(strict=True)
        except OSError:
            resolved_link = None
        if resolved_link is not None and resolved_link.is_dir():
            return None  # not dangling: nothing to repair
    sweep_symlink_temps(link)
    temp_link = link.parent / f".{link.name}.repair.{os.getpid()}"
    temp_link.symlink_to(f"versions/{names[0]}")
    try:
        temp_link.replace(link)
    except OSError:
        with contextlib.suppress(OSError):
            temp_link.unlink()
        raise
    return names[0]


def prune_versions(
    install_root: Path,
    *,
    current_target: Path,
    retained: int = _RETAINED_VERSIONS,
) -> list[str]:
    """Keep the newest *retained* version dirs; never delete the live one.

    `current` is RE-RESOLVED at prune time (the swap may have re-pointed it
    moments ago — pruning against the pre-swap incumbent can delete the dir
    `current` now serves) and the state.json-referenced dir
    (*current_target*) — neither is ever deleted. `.prev-<ts>` re-run
    retention dirs are pruned only at their own later cycle, never here.
    """
    versioned_root = install_root / "versions"
    protected: set[Path] = {current_target.resolve()}
    link = install_root / "current"
    if link.is_symlink():
        with contextlib.suppress(OSError):
            resolved_now = link.resolve(strict=True)
            if resolved_now.is_dir():
                protected.add(resolved_now.resolve())
    entries = sorted(
        (entry for entry in versioned_root.iterdir() if entry.is_dir() and not entry.name.startswith(".") and ".prev-" not in entry.name),
        key=lambda entry: _version_sort_key(entry.name),
        reverse=True,
    )
    pruned: list[str] = []
    walked = 0
    for entry in entries:
        if entry.resolve() in protected:
            continue
        walked += 1
        if walked <= retained:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        pruned.append(entry.name)
    return pruned


def _host_os() -> str:
    """The bundle asset's OS token (linux or darwin)."""
    return "darwin" if sys.platform == "darwin" else "linux"


def _host_arch() -> str:
    """Return the supported bundle arch token for this host.

    Unknown machine values must refuse rather than silently selecting amd64:
    downloading an artifact for the wrong architecture can pass every checksum
    gate and fail only when the native launcher is executed.
    """
    import platform

    machine = platform.machine()
    try:
        return {
            "x86_64": "amd64",
            "AMD64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
        }[machine]
    except KeyError as exc:
        raise UpgradeError(f"unsupported host architecture '{machine}'; supported architectures are x86_64/amd64 and aarch64/arm64") from exc


def _urllib_fetch(url: str, target: Path) -> None:
    """argv-free pinned-https fetch (urllib only - no shell, no curl argv)."""
    import urllib.request

    with urllib.request.urlopen(url, timeout=60) as response, target.open("wb") as handle:  # nosec B310 - pinned https release base  # noqa: S310
        shutil.copyfileobj(response, handle)


@dataclass(frozen=True)
class UpgradeDownloads:
    """The fetched, not-yet-verified release assets."""

    version: str
    tarball: Path
    manifest: Path
    signature: Path


def fetch_release_assets(
    target_version: str,
    download_dir: Path,
    *,
    fetch: Callable[[str, Path], None] | None = None,
) -> UpgradeDownloads:
    """Fetch bundle-v<v>'s tarball + signed manifest + .sig (pinned https).

    A pinned version is REQUIRED (the /releases/latest resolution is a
    TODO seam); the argv-free urllib fetch carries no shell and no curl
    argv. The signed manifest lands beside the tarball so the sha256 gate
    runs BEFORE extraction.
    """
    target_version = _validate_version_segment(target_version)
    release_tag = f"bundle-v{target_version}"
    download_dir.mkdir(parents=True, exist_ok=True)
    tarball_name = f"farna-control-{target_version}-{_host_os()}-{_host_arch()}.tar.gz"
    base = f"{_RELEASES_DOWNLOAD_BASE}/{release_tag}"
    tarball = download_dir / tarball_name
    if not tarball.resolve().is_relative_to(download_dir.resolve()):
        raise UpgradeError(f"invalid --version {target_version!r}: download path escapes the download directory")
    manifest_file = download_dir / _RELEASE_MANIFEST_NAME
    signature_file = download_dir / f"{_RELEASE_MANIFEST_NAME}.sig"
    fetch_fn = fetch if fetch is not None else _urllib_fetch
    fetch_fn(f"{base}/{tarball_name}", tarball)
    fetch_fn(f"{base}/{_RELEASE_MANIFEST_NAME}", manifest_file)
    fetch_fn(f"{base}/{_RELEASE_MANIFEST_NAME}.sig", signature_file)
    return UpgradeDownloads(version=target_version, tarball=tarball, manifest=manifest_file, signature=signature_file)


def _checksum_artifact(bundle_dir: Path, name: str) -> Path:
    """Validate a SHA256SUMS name without following untrusted path components."""
    # Native bundle checksum generators prefix every path with ./; remove
    # exactly one leading prefix before applying the path-safety validation.
    canonical_name = name.removeprefix("./")
    path = Path(canonical_name)
    raw_components = canonical_name.split("/")
    if path.is_absolute() or PureWindowsPath(name).is_absolute() or _WINDOWS_DRIVE_PATH.match(name) or "\\" in name or any(component in {"", ".", ".."} for component in raw_components):
        raise UpgradeError(f"bundle integrity check FAILED: unsafe artifact path {name!r}")

    current = bundle_dir
    for component in path.parts[:-1]:
        current = current / component
        try:
            component_stat = current.lstat()
        except OSError as exc:
            raise UpgradeError(f"bundle integrity check FAILED: unsafe artifact path {name!r}") from exc
        if stat.S_ISLNK(component_stat.st_mode) or not stat.S_ISDIR(component_stat.st_mode):
            raise UpgradeError(f"bundle integrity check FAILED: unsafe artifact path {name!r}")

    artifact = current / path.parts[-1]
    try:
        artifact_stat = artifact.lstat()
    except OSError as exc:
        raise UpgradeError(f"bundle integrity check FAILED: {name} (listed in SHA256SUMS) is missing") from exc
    if stat.S_ISLNK(artifact_stat.st_mode) or not stat.S_ISREG(artifact_stat.st_mode):
        raise UpgradeError(f"bundle integrity check FAILED: {name} (listed in SHA256SUMS) is not a regular file")
    try:
        artifact.resolve(strict=True).relative_to(bundle_dir.resolve(strict=True))
    except (OSError, ValueError) as exc:  # pragma: no cover - lstat/resolve TOCTOU guard
        raise UpgradeError(f"bundle integrity check FAILED: unsafe artifact path {name!r}") from exc
    return artifact


def extract_and_verify_bundle(tarball: Path, staging_dir: Path) -> Path:
    """Extract into *staging_dir*; assert ONE top-level dir; verify each
    file against the bundle's own SHA256SUMS (the second integrity layer)."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tarball, "r:gz") as archive:
            archive.extractall(staging_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise UpgradeError(f"could not extract {tarball.name}: {exc}") from exc
    top_levels = list(staging_dir.iterdir())
    if len(top_levels) != 1 or not top_levels[0].is_dir() or top_levels[0].is_symlink():
        raise UpgradeError(f"unexpected archive layout: expected exactly one non-symlink top-level directory in {tarball.name}, found {len(top_levels)}")
    bundle_dir = top_levels[0]
    expected_prefix = tarball.name.removesuffix(".tar.gz")
    if bundle_dir.name != expected_prefix:
        raise UpgradeError(f"archive top-level directory '{bundle_dir.name}' does not match archive identity '{expected_prefix}'")
    sums_path = bundle_dir / "SHA256SUMS"
    if not sums_path.is_file():
        raise UpgradeError(f"malformed bundle: SHA256SUMS missing from {tarball.name}")
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        expected, _separator, name = line.partition("  ")
        if len(expected) != 64 or not name:
            raise UpgradeError(f"malformed SHA256SUMS line in {tarball.name}: {line!r}")
        artifact = _checksum_artifact(bundle_dir, name)
        actual = _sha256_file(artifact)
        if actual != expected:
            raise UpgradeError(f"bundle integrity check FAILED for {name}: expected {expected}, got {actual} - do not use this download; report it at https://github.com/farnalabs/farna-control/issues")
    _log.info("upgrade.bundle_internal_checksums_verified dir=%s", bundle_dir.name)
    return bundle_dir


def _prior_pg_bin(current_target: Path) -> Path:
    """The OLD bundle's bundled pg/ binaries dir (for the enforced dump)."""
    pg_bin = current_target / "pg" / "bin"
    if not pg_bin.is_dir():
        raise UpgradeError(f"the installed bundle carries no pg/ binaries at {pg_bin}")
    return pg_bin


def stop_running_stack(data_dir: Path, *, unit_file: Path | None = None) -> None:
    """Service-aware stop: the FAR-674 systemd user unit when installed
    (stopped FIRST - a restart=on-failure unit would otherwise respawn the
    foreground holder), then the SIGTERM via the supervisor's stop;
    refuses with the holder PID when the stack is STILL live afterwards.

    One teardown with ``farna-control stop`` (FAR-3095): the supervisor's
    ``request_stop`` owns the identity-checked signal, the SIGKILL escalation
    for a launcher that ignores SIGTERM, and the descendant reaping. The
    recorded children are snapshotted HERE, while the launcher is still alive,
    because the service-unit stop below kills it first — after which the
    children are reparented and ownership can no longer be proven, so they
    would be left running (the old system worker still holding its port was
    exactly the post-upgrade failure).

    A systemctl-stop timeout is handled (logged loudly, never a traceback):
    the supervisor's own request_stop still runs. A residual live holder, a
    still-held data-dir lock, a captured child that survived, and a system
    worker port that is STILL held each refuse loudly — the destructive swap
    and the new boot must never run over a stack that did not actually stop.
    """
    from farna.launcher import service as service_module
    from farna.launcher.supervisor import request_stop

    lock_path = data_dir.parent / (data_dir.name + ".lock")
    holder_before = _read_lock_holder(lock_path)
    was_running = holder_before is not None and _pid_alive(holder_before.pid)
    captured = snapshot_launcher_children(data_dir) if was_running else []
    unit_path = unit_file if unit_file is not None else service_module.default_unit_path()
    if unit_path.is_file():
        _stop_service(unit_path)
    # Hand the live-launcher snapshot in; when none was taken, let request_stop
    # take its own (it only does so under a verified live holder).
    request_stop(data_dir, children=captured if was_running else None)
    # Verify the RESULT rather than the supervisor's printed outcome: the flock
    # is the ground truth for "the launcher is gone", and the captured
    # identities prove a child died. Either failure refuses the destructive
    # phase (FAR-3095).
    holder = _read_lock_holder(lock_path)
    if holder is not None and _pid_alive(holder.pid):
        _restart_unit_best_effort(why="post-stop abort: restoring the stopped service")
        raise UpgradeError(f"Refusing: the data dir {data_dir} is STILL locked by a live launcher (holder PID {holder.pid}) - stop it first: farna-control stop")
    if not _lock_is_free(lock_path):
        _restart_unit_best_effort(why="post-stop abort: the stack did not stop cleanly")
        raise UpgradeError(f"Refusing: the data dir {data_dir} is still LOCKED after `farna-control stop` and the holder could not be identified - nothing was swapped or rebooted. Inspect the lock ({lock_path}) and retry (the snapshot survives; pass --skip-backup on the re-run).")
    survivors = [identity for identity in captured if _identity_is_current(identity)]
    if survivors:
        _restart_unit_best_effort(why="post-stop abort: the stack did not stop cleanly")
        listed = ", ".join(f"PID {identity.pid}" for identity in survivors)
        raise UpgradeError(
            f"Refusing: `farna-control stop` left supervised process(es) running for {data_dir} ({listed}), so the next stack's system worker would collide with them. Nothing was swapped or rebooted; stop them and re-run the upgrade (the snapshot survives; pass --skip-backup on the re-run)."
        )
    if was_running or captured or (data_dir / RUNTIME_FILENAME).is_file():
        held = wait_for_system_port_free(port=system_worker_port())
        if held is not None:
            _restart_unit_best_effort(why="post-stop abort: the system worker port is still held")
            raise UpgradeError(held_system_port_message(held))


def _restart_unit_best_effort(*, why: str) -> None:
    """Best-effort restart through the host service manager."""
    try:
        unit_path = _service_unit_path()
        if not unit_path.is_file():
            return
        _restart_service(unit_path, why=why)
    except Exception:  # best-effort path, never masks the primary error
        _log.exception("upgrade.unit_restart_best_effort_failed (%s)", why)


def _snapshot_schema_versions(snapshot_dir: Path) -> list[str]:
    """The pre-upgrade snapshot's recorded alembic head(s) (restore side)."""
    recorded = snapshot_dir / _RESTORE_MANIFEST_NAME
    if not recorded.is_file():
        return []
    try:
        body = json.loads(recorded.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"cannot read the snapshot's recorded schema versions: {exc}") from exc
    versions = body.get("schema_versions")
    return [str(entry) for entry in versions] if isinstance(versions, list) else []


def _bundle_script_directory(bundle_dir: Path) -> Any | None:
    """The NEW bundle's alembic ``ScriptDirectory``, or None when unreadable.

    The ONE place the Config + ScriptDirectory wiring lives: the revisions
    and heads resolvers both need the same migrations tree, so they share
    this resolver rather than duplicating it.
    """
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        migrations_dir = bundle_dir / "backend" / "src" / "farna" / "db" / "migrations"
        if not migrations_dir.is_dir():
            return None
        config = Config()
        config.set_main_option("script_location", str(migrations_dir))
        return ScriptDirectory.from_config(config)
    except Exception as exc:
        _log.warning("upgrade.bundle_script_directory_unresolved error=%s", exc)
        return None


def _bundle_alembic_revisions(bundle_dir: Path) -> set[str]:
    """Every revision id the NEW bundle's migrations tree ships."""
    script = _bundle_script_directory(bundle_dir)
    if script is None:
        return set()
    try:
        return {revision.revision for revision in script.walk_revisions()}
    except Exception as exc:
        _log.warning("upgrade.target_heads_unresolved error=%s", exc)
        return set()


def _bundle_release(bundle_dir: Path) -> str | None:
    """The target bundle's release token from its root ``VERSION`` file, else ``None``.

    The bundle build writes ``bundle-v<version>`` at the bundle root. This is
    the release the bundle IS: a bundle ships every revision back to the
    baseline (spanning several releases) and may carry an untagged head
    revision, so the release cannot be inferred from the migration tree.
    """
    try:
        raw = (bundle_dir / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    return normalise_version(raw)


def _release_for_revisions(revisions: list[str]) -> str | None:
    """Map a revision set to ONE release via the generated record, else ``None``.

    Uses the same total revision->release map as the preflight and the boot
    guard (ADR 072 Open 2); a set naming revisions from different releases, or an
    unmapped revision, returns ``None`` rather than inventing a release.
    """
    mapped: set[str] = set()
    for revision in revisions:
        if not revision or revision == "unknown":
            continue
        release = release_for_revision(revision)
        if release is None:
            return None
        mapped.add(release)
    if len(mapped) == 1:
        return next(iter(mapped))
    return None


def check_no_downgrade(
    current_heads: list[str],
    snapshot_dir: Path | None,
    bundle_dir: Path,
    *,
    target_release: str | None = None,
) -> None:
    """Fail-closed readability preflight plus ADR 072 release-distance report.

    *current_heads* is the LIVE DB side (the caller passes the old runtime's
    live alembic probe on a skip-backup run, the snapshot's recorded heads
    otherwise).

    ADR 072 Decision 6: the launcher preflight stays FAIL-CLOSED on unreadable
    state. When neither the live probe nor the snapshot records usable
    revisions the check refuses blind rather than guessing. "unknown" is never
    pass-through: the snapshot's recorded schema versions answer instead, and
    if BOTH read unknown (or nothing at all) the check refuses.

    Readable SKEW is never refused (ADR 072 Decision 1): a database ahead of
    the target is reported with its direction and release distance through the
    ONE shared :func:`farna.schema_release.distance.release_distance` and the
    upgrade proceeds - a refusal would turn a rollback into an outage.

    An UNREADABLE target tree is a different case: with no target revisions
    nothing can be compared, so refusing would abort a legitimate install with
    a misleading error. That is undecidable, not skew: log it and proceed.

    *target_release* names the bundle being upgraded to; when omitted it is
    read from the bundle's root ``VERSION`` file. Only when that is missing does
    the target fall back to a release derived from the revision tree.
    """
    target_heads = _bundle_alembic_revisions(bundle_dir)
    if not target_heads:
        _log.warning(
            "upgrade.downgrade_check_undecidable bundle=%s reason=target_migrations_unreadable (proceeding without a skew refusal; the boot's alignment reporter logs the release distance)",
            bundle_dir,
        )
        return
    db_heads = list(current_heads)
    if snapshot_dir is not None and (not db_heads or "unknown" in db_heads):  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)
        db_heads = _snapshot_schema_versions(snapshot_dir)
    unknown = [head for head in db_heads if head == "unknown"]
    if not db_heads or len(unknown) == len(db_heads):
        raise UpgradeError("cannot verify the database's migration revision(s): neither the live probe nor the pre-upgrade snapshot recorded them - refusing the downgrade check blind")
    resolved_target = target_release if target_release is not None else _bundle_release(bundle_dir)
    _report_release_skew(db_heads, sorted(target_heads), resolved_target)


def _report_release_skew(db_heads: list[str], target_heads: list[str], target_release: str | None) -> None:
    """Log the database-vs-target release distance (ADR 072; never refuses)."""
    database_release = _release_for_revisions(db_heads)
    target = normalise_version(target_release) if target_release is not None else _release_for_revisions(target_heads)
    skew = release_distance(database_release, target)
    if skew.direction == DIRECTION_AHEAD:
        _log.warning(
            "upgrade.skew_reported direction=%s releases_apart=%s database_release=%s target_release=%s detail=%s recovery=deploy-forward-or-restore-snapshot",
            skew.direction,
            skew.releases_apart,
            database_release,
            target,
            skew.detail,
        )
    elif skew.direction == "unknown":
        _log.warning(
            "upgrade.skew_reported direction=%s database_release=%s target_release=%s detail=%s",
            skew.direction,
            database_release,
            target,
            skew.detail,
        )
    elif skew.direction == "behind":
        _log.info(
            "upgrade.skew_reported direction=%s releases_apart=%s database_release=%s target_release=%s",
            skew.direction,
            skew.releases_apart,
            database_release,
            target,
        )


def _target_pg_major(components: dict[str, str], bundle_dir: Path | None) -> int:
    """The PostgreSQL major the target bundle ships.

    The manifest's ``components.postgres`` decides when present. The published
    multi-platform manifest carries no such key, so the major is then read from
    the verified target bundle's own ``pg_dump``. A version that is present but
    unusable, or unreadable from both, refuses - it is never guessed.
    """
    if "postgres" not in components and bundle_dir is not None:
        major = pg_dump_client_major(str(bundle_dir / "pg" / "bin" / binary_name("pg_dump")))
        if major is not None:
            return major
    pg_version = str(components.get("postgres", "")).strip()
    if not pg_version or not re.fullmatch(r"\d+(?:\.\d+)*", pg_version):
        raise UpgradeError(f"the release manifest's 'components' carry no USABLE postgres version ({pg_version!r}) - refusing the upgrade (a version the pg-major gate cannot compare is never guessed)")
    return int(pg_version.split(".")[0])


def _check_pg_major(components: dict[str, str], data_dir: Path, bundle_dir: Path | None = None) -> None:
    """PG major vs the data dir's PG_VERSION - a mismatch HARD-refuses.

    Per ADR 031 Decision 7: bundled PostgreSQL is 16.x-only, never
    auto-initdb; the manual pg_upgrade remediation names the ADR policy
    (the pg-upgrade helper is a merge prerequisite of any future PG-major
    bump; the bump itself waits for PG 16 EOL ~Nov 2028 or a high-severity
    CVE).
    """
    target_major = _target_pg_major(components, bundle_dir)
    version_file = data_dir / _PGDATA_DIRNAME / _PG_VERSION_FILE
    if not version_file.exists():
        raise UpgradeError(f"no initialised bundled cluster at {data_dir / _PGDATA_DIRNAME} - refusing the upgrade (never auto-initdb over a data dir)")
    try:
        data_major = int(version_file.read_text(encoding="utf-8").strip().split(".")[0])
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"cannot read {version_file}: {exc}") from exc
    if data_major != target_major:
        raise UpgradeError(
            f"Bundled PostgreSQL major mismatch: the data dir at {data_dir} was initialised by "
            f"PostgreSQL {data_major}, but the target bundle ships PostgreSQL {target_major}.\n"
            "Per ADR 031 Decision 7, bundled PostgreSQL is 16.x-only and a PG-major mismatch is\n"
            "HARD-REFUSED - never auto-initdb. Manual remediation: run pg_upgrade against this\n"
            "data dir BEFORE upgrading (the pg-upgrade helper is a REQUIRED merge prerequisite\n"
            "of the first PG-major-bump release per the same ADR; until it ships there is no\n"
            "supported upgrade across a PG major)."
        )


def _bundled_boot_argv(install_root: Path, data_dir: Path) -> list[str]:
    """The NEW bundle's boot argv (the documented migration mechanism).

    Mechanism choice: the flow EXECs the NEW bundle's own `launcher start`
    console hook as a FOREGROUND child; the launcher's lifespan migrations
    run as part of that boot (ADR 031 Decision 2 - SAQ spawns only after
    migration-head readiness), so no separate migration exec exists. The
    /healthz gate (run_boot) decides healthy. ``--upgrade-boot`` marks this
    child as the upgrade's in-flight target-release boot, so the start gate
    lets it run to the health gate instead of treating the intent marker as
    an uncommitted swap and falling back.
    """
    launcher = install_root / "current" / _LAUNCHER_NAME  # nosemgrep: python-duplicate-string-literal (pre-existing file-wide match)
    if not launcher.is_file():
        raise UpgradeError(f"the NEW bundle carries no launcher hook ({launcher}) - refusing to boot (the FAR-671 bundle layout is in place, but the launcher hook is absent)")
    return [str(launcher), "start", "--data-dir", str(data_dir), "--upgrade-boot"]


def _spawn_boot(boot_argv: list[str]) -> tuple[subprocess.Popen[bytes], IO[bytes]]:
    """Start the boot argv in its own process group; stderr is a temp FILE.

    The file is a temp FILE (never a PIPE): a chatty child cannot fill a 64KB
    pipe and deadlock while /healthz is never served. Both handles are returned
    so the caller owns the process and can read the file for diagnostics.
    """
    launcher = Path(boot_argv[0])
    stderr_file = tempfile.TemporaryFile(prefix="modulo-upgrade-boot-stderr-")  # noqa: SIM115 - the lifetime must span Popen + the poll loop
    process = subprocess.Popen(  # noqa: S603 - pinned argv; synthesized trusted input
        boot_argv,
        cwd=str(launcher.parent),
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        start_new_session=(sys.platform != "win32"),
    )
    return process, stderr_file


def _boot_healthy(health_url: str) -> bool:
    """One health probe: True only on HTTP 200 with ``{"status": "ok"}``.

    Any probe failure is a retryable state for the poll loop, so a
    ValueError/OSError (urllib.error.URLError / HTTPError are OSError
    subclasses) returns False with no logging.
    """
    import urllib.request

    try:
        with urllib.request.urlopen(health_url, timeout=2) as response:  # noqa: S310  # nosec - loopback health probe
            if response.status == 200:
                body = json.loads(response.read().decode("utf-8", errors="replace"))
                if isinstance(body, dict) and body.get("status") == "ok":
                    return True
    except (ValueError, OSError):
        pass
    return False


def _await_boot_health(
    process: subprocess.Popen[bytes],
    health_url: str,
    *,
    timeout: float,
    poll_interval: float,
) -> bool:
    """Poll /healthz while the boot lives; True on healthy, False on timeout."""
    started_at = time.monotonic()
    while process.poll() is None:
        if _boot_healthy(health_url):
            return True
        if time.monotonic() - started_at > timeout:
            break
        time.sleep(poll_interval)
    return False


def _boot_stderr_text(stderr_file: IO[bytes], allowance: int) -> str:
    """Read up to *allowance* bytes of the boot stderr as (closed) text."""
    stderr_file.seek(0)
    stderr_text = stderr_file.read(allowance).decode("utf-8", errors="replace").strip()
    stderr_file.close()
    return stderr_text


def run_boot(
    boot_argv: list[str],
    *,
    api_port: int,
    timeout: float = _DEFAULT_BOOT_TIMEOUT,
    poll_interval: float = _BOOT_POLL_INTERVAL,
) -> int:
    """Exec the NEW bundle's launch and gate on /healthz.

    subprocess.Popen the boot argv in its OWN process group
    (``start_new_session=True``), and stderr is a temp FILE (never a PIPE): a
    chatty child cannot fill a 64KB pipe and deadlock while /healthz is never
    served - a false timeout referral - and the failure path reads the file for
    diagnostics.

    The boot's bundled children are NOT in that group: the supervisor spawns
    every child through a shim in its OWN session (``_default_spawner`` ->
    ``start_new_session=True``), so a process-group signal reaches the launcher
    only. Teardown therefore stops the boot through the verified stop path
    (:func:`request_stop` for the ``--data-dir`` the boot was started against,
    then a bounded wait for the SAQ system worker's health port to free), using
    the process-group kill only as the FALLBACK - which is also the whole
    teardown for a boot argv that carries no data dir (a synthetic boot, never
    the real launcher argv). A port that is still held at the deadline FAILS
    the upgrade, naming the holder: the previous flow reported success while a
    leaked system worker (nightly 48621693578) blocked the next start.

    Health gate = an EXACT HTTP 200 whose body is ``{"status": "ok"}``:
    /healthz is the launcher's liveness endpoint (its migration gate - the
    lifespan runs the migrations BEFORE the API serves). The current
    endpoint carries no version/head field; when the launcher ships one
    the upgrade flow should assert it here (TODO adjacent), and the boot's
    own migration readiness is additionally the launcher's OWN gate -
    /healthz freshness is honest about being liveness-only.

    The caller decides the resting state (see perform_upgrade): a healthy
    gate-restores the stack when the FAR-674 systemd unit exists (no
    systemd unit -> the flow leaves the stack stopped and says so).

    A failing boot / no health inside *timeout* -> UpgradeError; the teardown
    runs on every exit path (timeout AND crash).
    """
    stderr_allowance = 65536
    process, stderr_file = _spawn_boot(boot_argv)
    health_url = f"http://127.0.0.1:{api_port}/healthz"
    healthy = False
    teardown_error: UpgradeError | None = None
    try:
        healthy = _await_boot_health(process, health_url, timeout=timeout, poll_interval=poll_interval)
    finally:
        try:
            _stop_boot_stack(process, boot_argv)
        except UpgradeError as exc:
            teardown_error = exc
        finally:
            stderr_text = _boot_stderr_text(stderr_file, stderr_allowance)
    if teardown_error is not None:
        # The boot is not safely stopped, so the boot's own health verdict is
        # secondary: surface the loud, holder-naming teardown failure instead
        # of reporting a clean stop over a surviving system worker.
        raise teardown_error
    if not healthy:
        raise UpgradeError(f"the NEW bundle's boot did not reach a healthy /healthz (child exit code {process.returncode}): {stderr_text[-400:] if stderr_text else '(no stderr)'}")
    return int(process.returncode or 0)


def _boot_data_dir(boot_argv: list[str]) -> Path | None:
    """The ``--data-dir`` the boot argv was started against (None = absent).

    The argv is the only source: it is exactly what the booted launcher was
    told to use, so the teardown stops the SAME data dir the boot wrote its
    runtime manifest and lock into. A synthetic boot argv with no data dir is
    not a launcher boot and gets the process-group teardown only.
    """
    for index, token in enumerate(boot_argv):
        if token == "--data-dir":
            following = boot_argv[index + 1] if index + 1 < len(boot_argv) else ""
            return Path(following) if following else None
        if token.startswith("--data-dir="):
            value = token.split("=", 1)[1]
            return Path(value) if value else None
    return None


def _stop_boot_stack(process: subprocess.Popen[bytes], boot_argv: list[str]) -> None:
    """Stop the boot through the verified path, then PROVE the port is free.

    Order (FAR-3115): the supervisor's :func:`request_stop` for the data dir
    the boot was started against is the PRIMARY teardown - it is the verified
    path (identity-checked signal, child snapshot from the runtime manifest,
    descendant reaping) the ``farna-control stop`` command uses. The
    process-group kill is the FALLBACK, for the legitimate states where the
    verified path cannot own the boot: a synthetic argv with no data dir, a
    boot that died before it wrote the runtime manifest / acquired the lock,
    a boot that is not the launcher at all, and a launcher that ignored the
    stop. Both are bounded.

    Finally the system worker's health port is waited on (bounded) and a
    still-held port raises :class:`UpgradeError` naming the holder - never a
    silent success over an orphan that blocks the next start.

    The boot's descendant identities are snapshotted BEFORE the verified stop
    (FAR-3095's launch-snapshot approach): the launcher's exit reparents the
    system worker, so proving a late binder belongs to THIS boot is only
    possible from a snapshot taken while the parent link still existed.
    """
    data_dir = _boot_data_dir(boot_argv)
    boot_children = _boot_descendant_snapshot(process.pid) if data_dir is not None else []
    verified_stopped = data_dir is not None and _request_boot_stop(data_dir)
    if verified_stopped:
        verified_stopped = _await_boot_child_exit(process)
    if not verified_stopped:
        _terminate_boot_process_group(process)
    if data_dir is None:
        return
    port = system_worker_port()
    held = wait_for_system_port_free(port=port, timeout=_BOOT_PORT_FREE_TIMEOUT_SECONDS)
    if held is None:
        # The wait above proves the port is free RIGHT NOW; it cannot prove the
        # boot's system worker will not bind it moments later (FAR-3115), so
        # settle on it - and reap a late binder - before reporting a clean stop.
        held = _settle_system_worker_port(port, boot_pid=process.pid, data_dir=data_dir, boot_children=boot_children)
    if held is not None:
        raise UpgradeError(_boot_teardown_port_message(held))


def _boot_descendant_snapshot(boot_pid: int) -> list[ProcessIdentity]:
    """The boot's live descendants with their identities, for later ownership.

    ``supervisor._descendant_identities`` walks the process tree to a bounded
    depth (launcher -> supervisor shim -> service), which is enough to capture
    the SAQ system worker that a late bind comes from. Taken while the boot is
    still running: once the launcher exits, the worker is reparented and its
    descent can no longer be observed.
    """
    return _descendant_identities(boot_pid)


def _request_boot_stop(data_dir: Path) -> bool:
    """Ask the booted launcher to stop; False means the fallback must run.

    A refusal here is a legitimate state (a boot that failed before the
    manifest was written, a lock held mid-boot, or a non-POSIX host), so it is
    logged and converted to False rather than aborting the teardown: the
    process-group kill still has to run.
    """
    try:
        code = request_stop(data_dir)
    except Exception as exc:  # any refusal falls back to the group kill, loudly
        _log.warning("upgrade.boot_verified_stop_refused data_dir=%s error=%s", data_dir, exc)
        return False
    if code != 0:
        _log.warning("upgrade.boot_verified_stop_unconfirmed data_dir=%s exit=%s", data_dir, code)
        return False
    return True


def _await_boot_child_exit(process: subprocess.Popen[bytes]) -> bool:
    """Reap the boot child after the verified stop; False = the group kill must run."""
    try:
        process.wait(timeout=_BOOT_CHILD_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _log.warning("upgrade.boot_child_survived_verified_stop pid=%s", process.pid)
        return False
    return True


def _boot_teardown_port_message(held: HeldSystemPort) -> str:
    """The loud, holder-naming text for a boot teardown that left an orphan."""
    return "the post-upgrade boot was stopped, but did not release the system worker it started - nothing was left safely stopped. " + held_system_port_message(held)


def _settle_system_worker_port(
    port: int,
    *,
    boot_pid: int,
    data_dir: Path,
    boot_children: list[ProcessIdentity],
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    port_is_free: Callable[[int], bool] | None = None,
) -> HeldSystemPort | None:
    """Confirm the boot's system-worker port STAYS free; reap a late binder.

    A single free reading is what let nightly 48652887969 report a clean
    upgrade while the system worker it had started was still booting: the
    supervisor spawns that worker through a shim in its OWN session, so the
    worker outlives the stopped supervisor and binds ``127.0.0.1:8081``
    seconds later. The port must therefore stay free for a bounded settle
    window; a holder that appears inside it is reaped only when the boot can
    PROVE it started it (:func:`_reap_boot_system_worker`).

    *boot_pid*, *data_dir* and *boot_children* are the ownership evidence: the
    pid the boot was started as, the data dir it was told to use, and the
    descendant snapshot taken before the verified stop. *clock*, *sleep* and
    *port_is_free* are test seams (resolved at CALL time so the module
    attributes stay monkeypatchable).

    Returns None once the port has stayed free for the whole window, or the
    still-held port (for the caller's loud failure) when a holder survives.
    """
    monotonic = clock or time.monotonic
    wait = sleep or time.sleep
    probe = port_is_free or loopback_port_is_free
    deadline = monotonic() + _BOOT_PORT_SETTLE_SECONDS
    while True:
        if not probe(port):
            held = _reap_boot_system_worker(port, boot_pid=boot_pid, data_dir=data_dir, boot_children=boot_children)
            if held is not None:
                return held
        if monotonic() >= deadline:
            return None
        wait(_BOOT_PORT_SETTLE_POLL_SECONDS)


def _reap_boot_system_worker(
    port: int,
    *,
    boot_pid: int,
    data_dir: Path,
    boot_children: list[ProcessIdentity],
) -> HeldSystemPort | None:
    """Reap a late-binding system worker on *port*, but ONLY if the boot owns it.

    The kill shape mirrors ``supervisor._signal_holder`` /
    ``supervisor._escalate_holder`` (FAR-3095): the holder's start-time identity
    token is captured BEFORE the signal, so a PID recycled between the lookup
    and the signal is never signalled; SIGTERM gets a bounded grace and only a
    STILL-current process is SIGKILLed.

    Ownership is proven FIRST (:func:`_boot_owns_port_holder`). A port holder
    that this boot cannot prove it started is never signalled - signalling a
    foreign process would be a kill on somebody else's work - so it is reported
    as held and the caller fails loudly naming it.

    Returns None once the port is free, else the still-held port.
    """
    holder = find_port_holder(port)
    if holder is None:
        # Bound but unnamed: nothing can be signalled safely, so give it the
        # bounded grace in case it frees on its own, then report it as held.
        return None if _await_boot_port_free(port, _BOOT_REAP_GRACE_SECONDS) else HeldSystemPort(port=port, holder=None)
    identity = ProcessIdentity(pid=holder.pid, starttime=read_proc_starttime(holder.pid))
    if _identity_is_current(identity):
        if not _boot_owns_port_holder(holder.pid, identity, boot_pid=boot_pid, data_dir=data_dir, boot_children=boot_children):
            _log.warning(
                "upgrade.boot_late_system_worker_not_owned port=%s pid=%s reason=no-ownership-proof",
                port,
                holder.pid,
            )
            return HeldSystemPort(port=port, holder=holder)
        _log.warning("upgrade.boot_late_system_worker_reaped port=%s pid=%s signal=SIGTERM", port, holder.pid)
        _signal_quietly(holder.pid, signal.SIGTERM)
        if _await_boot_port_free(port, _BOOT_REAP_GRACE_SECONDS):
            return None
        if _identity_is_current(identity):
            _log.warning("upgrade.boot_late_system_worker_escalated port=%s pid=%s signal=SIGKILL", port, holder.pid)
            _kill_quietly(holder.pid)
    if _await_boot_port_free(port, _BOOT_REAP_SETTLE_SECONDS):
        return None
    return HeldSystemPort(port=port, holder=find_port_holder(port) or holder)


# How far up a holder's parent chain the descent proof walks. The boot's real
# chain is launcher -> supervisor shim -> system worker (three hops); the extra
# headroom costs nothing and covers a wrapper of its own.
_BOOT_OWNERSHIP_MAX_PARENT_HOPS = 8
_PROC_ROOT = Path("/proc")


def _boot_owns_port_holder(
    pid: int,
    identity: ProcessIdentity,
    *,
    boot_pid: int,
    data_dir: Path,
    boot_children: list[ProcessIdentity],
) -> bool:
    """True only when *pid* is provably a process THIS boot started.

    The supervisor spawns the SAQ system worker through a shim in its own
    session, so when the worker finally binds the port its launcher is already
    gone and its parent link has been reparented. Ownership is therefore proven
    by the strongest available evidence, in order:

    1. **Snapshot membership** (the FAR-3095 launch-snapshot approach): the
       worker's pid+start-time identity is in the snapshot taken while the boot
       was still alive. This is the one that survives reparenting.
    2. **Live descent**: the holder's parent chain still reaches the boot pid.
    3. **Data-dir reference**: the holder's command line or working directory
       names the data dir this boot was started against.

    Anything else is NOT owned: the caller leaves the process alone and the
    teardown fails loudly naming it (never a foreign kill).
    """
    if _matches_snapshot(pid, identity, boot_children):
        return True
    if _holder_descends_from(pid, boot_pid):
        return True
    return _holder_references_data_dir(pid, data_dir)


def _matches_snapshot(pid: int, identity: ProcessIdentity, snapshot: list[ProcessIdentity]) -> bool:
    """Is *identity* one of the snapshotted descendants (pid + start time)?

    A start-time token is required on BOTH sides: with it unreadable on one
    side, a pid-only match could be a recycled PID, which is exactly the
    guarantee the identity token exists to provide.
    """
    if identity.starttime is None:
        return False
    return any(child.pid == pid and child.starttime == identity.starttime for child in snapshot)


def _holder_descends_from(pid: int, ancestor_pid: int) -> bool:
    """Walk *pid*'s parent chain (bounded) looking for *ancestor_pid*."""
    current = pid
    for _ in range(_BOOT_OWNERSHIP_MAX_PARENT_HOPS):
        parent = _parent_of(current)
        if parent is None or parent <= 1:
            return False
        if parent == ancestor_pid:
            return True
        if parent == current:  # defensive: never loop on a self-parenting process
            return False
        current = parent
    return False


def _holder_references_data_dir(pid: int, data_dir: Path) -> bool:
    """True when *pid*'s command line or working directory names *data_dir*."""
    needles = (str(data_dir), os.path.realpath(data_dir))
    located = _process_location_strings(pid)
    return any(needle in value for value in located for needle in needles if needle)


def _process_location_strings(pid: int) -> list[str]:
    """The command line and working directory of *pid* ([] when unreadable).

    Linux reads ``/proc``: the NUL-separated argv and the cwd symlink. Other
    platforms have no equivalent here (libproc carries no argv/cwd query), so
    the proof is unavailable and the holder stays unproven - the safe outcome,
    since an unproven holder is never signalled.
    """
    if sys.platform != "linux":
        return []
    raw_argv = b""
    with contextlib.suppress(OSError):
        raw_argv = (_PROC_ROOT / str(pid) / "cmdline").read_bytes()
    values = [part.decode("utf-8", errors="replace") for part in raw_argv.split(b"\x00") if part]
    with contextlib.suppress(OSError):
        values.append(str((_PROC_ROOT / str(pid) / "cwd").readlink()))
    return values


def _await_boot_port_free(port: int, timeout: float) -> bool:
    """True once *port* is free, polling up to *timeout* (False at the deadline)."""
    deadline = time.monotonic() + timeout
    while not loopback_port_is_free(port):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_BOOT_PORT_SETTLE_POLL_SECONDS)
    return True


def _terminate_boot_process_group(process: subprocess.Popen[bytes]) -> None:
    """Ordered FALLBACK teardown of the boot child's process group.

    The boot's supervised children are NOT in this group - the supervisor
    spawns each through a shim in its own session (``_default_spawner``) - so
    this reaches the boot launcher and whatever stayed in its group, and can
    only end the children indirectly (the launcher's own shutdown, or the
    shim's parent-death watchdog). It is therefore the fallback behind
    :func:`request_stop`, not the primary teardown (FAR-3115). SIGTERM first,
    a bounded wait, then SIGKILL - on every exit path (timeout AND crash).
    """
    if process.poll() is not None:
        return
    try:
        if sys.platform != "win32":
            process_group = os.getpgid(process.pid)
            os.killpg(process_group, signal.SIGTERM)
        else:  # pragma: no cover - the platform gate refuses Windows earlier
            process.terminate()
    except OSError:  # ProcessLookupError is an OSError subclass
        pass
    try:
        process.wait(timeout=30)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if sys.platform != "win32":
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:  # pragma: no cover
            process.kill()
        process.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):  # ProcessLookupError is an OSError subclass
        _log.exception("upgrade.boot_group_kill_incomplete pid=%s", process.pid)


def _quantified_disk_preflight(tarball: Path, data_dir: Path) -> None:
    """Quantified free-space gate (bundle staging + dump headroom).

    The bound: (tarball bytes) x 2 (staging + extract) + (the pgdata
    footprint) x 2 (the enforced pg_dump plus its headroom).
    """
    pgdata = data_dir / _PGDATA_DIRNAME
    tarball_bytes = tarball.stat().st_size
    pgdata_bytes = 0
    try:
        for entry in pgdata.rglob("*"):
            if entry.is_file():
                pgdata_bytes += entry.stat().st_size
    except OSError as exc:
        raise UpgradeError(f"cannot measure the pgdata footprint for the disk preflight: {exc}") from exc
    required = 2 * tarball_bytes + 2 * pgdata_bytes
    free = shutil.disk_usage(str(data_dir)).free
    if free < required:
        raise UpgradeError(f"Insufficient disk: {required} bytes required ({2 * tarball_bytes} bundle staging + {2 * pgdata_bytes} dump headroom), {free} bytes free on the volume holding {data_dir}")


def _move_into_place(bundle_dir: Path, install_root: Path, version: str) -> tuple[Path, Path | None]:
    """Lay the staged bundle down as versions/<version> (the v1 layout).

    A re-run over the SAME version keeps the old bytes at
    ``versions/<v>.prev-<ts>`` (never destroyed before the boot gate):
    restore_guidance then names that surviving dir as the link target.
    """
    versioned_root = install_root / "versions"
    versioned_root.mkdir(parents=True, exist_ok=True)
    target = versioned_root / version
    prior_dir: Path | None = None
    if target.exists():
        timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        prior_dir = versioned_root / f"{target.name}.prev-{timestamp}"
        counter = 0
        while prior_dir.exists():
            counter += 1
            prior_dir = versioned_root / f"{target.name}.prev-{timestamp}-{counter}"
        with contextlib.suppress(OSError):
            target.rename(prior_dir)
            prior_dir = prior_dir if prior_dir.is_dir() else None
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(bundle_dir, target, symlinks=True)
    shutil.rmtree(bundle_dir, ignore_errors=True)
    _log.info("upgrade.installed_target dir=%s prior=%s", target, prior_dir)
    return target, prior_dir


def _read_mxc_sums(directory: Path, *, owner_version: str) -> set[str]:
    sums_path = directory / "SHA256SUMS"
    if sums_path.is_symlink() or not sums_path.is_file():
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/SHA256SUMS is missing")
    listed: set[str] = set()
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        expected, _separator, name = line.partition("  ")
        if len(expected) != 64 or not name:
            raise UpgradeError(f"malformed SHA256SUMS line in mxc/: {line!r}")
        artifact = _checksum_artifact(directory, name)
        actual = _sha256_file(artifact)
        if actual != expected:
            raise UpgradeError(f"MXC integrity check FAILED for mxc/{name}: expected {expected}, got {actual}")
        listed.add(name.removeprefix("./"))
    return listed


def _read_mxc_executor(directory: Path, *, owner_version: str, listed: set[str]) -> str:
    build_info_path = directory / _MXC_BUILD_INFO_NAME
    if build_info_path.is_symlink() or not build_info_path.is_file():
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/build-info.json is missing")
    try:
        build_info = json.loads(build_info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/build-info.json is unreadable: {exc}") from exc
    executor = build_info.get("executor") if isinstance(build_info, dict) else None
    if not isinstance(executor, str) or not executor:
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/build-info.json records no executor")
    if executor not in listed:
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/SHA256SUMS does not cover the executor {executor}")
    return executor


def _verify_mxc_tree_entries(directory: Path, *, owner_version: str, listed: set[str]) -> None:
    """Reject every tree entry the bundled SHA256SUMS does not vouch for."""
    expected = listed | {"SHA256SUMS", _MXC_BUILD_INFO_NAME}
    unlisted: list[str] = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise UpgradeError(f"malformed bundle {owner_version}: mxc/{relative} is a symlink, which is not allowed")
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise UpgradeError(f"malformed bundle {owner_version}: mxc/{relative} is not a regular file")
        if relative not in expected:
            unlisted.append(relative)
    if unlisted:
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/ contains unlisted file(s): {', '.join(sorted(unlisted))}")


def _verify_mxc_tree(directory: Path, *, owner_version: str) -> None:
    """Verify a bundle's ``mxc/`` tree against its own SHA256SUMS + build-info.json."""
    if directory.is_symlink():
        raise UpgradeError(f"malformed bundle {owner_version}: the MXC tree {directory} is a symlink, which is not allowed")
    if not directory.is_dir():
        raise UpgradeError(f"malformed bundle {owner_version}: the MXC executor directory mxc/ is missing")
    listed = _read_mxc_sums(directory, owner_version=owner_version)
    executor = _read_mxc_executor(directory, owner_version=owner_version, listed=listed)
    if _MXC_LICENSE_NAME not in listed:
        raise UpgradeError(f"malformed bundle {owner_version}: mxc/SHA256SUMS does not cover mxc/LICENSE")
    executor_path = directory / executor
    if os.name == "posix" and not os.access(executor_path, os.X_OK):
        raise UpgradeError(f"malformed bundle {owner_version}: the MXC executor mxc/{executor} is not executable")
    licence_path = directory / _MXC_LICENSE_NAME
    if licence_path.stat().st_size == 0:
        raise UpgradeError(f"malformed bundle {owner_version}: the MXC licence mxc/LICENSE is empty")
    _verify_mxc_tree_entries(directory, owner_version=owner_version, listed=listed)


def _stage_mxc_tree(install_root: Path, version_dir: Path) -> Path | None:
    """Copy the new version's verified ``mxc/`` tree to a staging sibling.

    Returns the staging directory, or ``None`` when the target bundle carries
    no ``mxc/`` directory (a pre-MXC bundle), in which case the live tree is
    left untouched. No live path is mutated here.
    """
    source = version_dir / _MXC_DIRNAME
    if not source.exists() and not source.is_symlink():
        _log.info("upgrade.mxc_tree_absent version_dir=%s", version_dir)
        return None
    _verify_mxc_tree(source, owner_version=version_dir.name)
    staging = install_root / f"{_MXC_STAGING_PREFIX}{os.getpid()}"
    if staging.is_symlink() or staging.is_file():
        staging.unlink()
    elif staging.exists():
        shutil.rmtree(staging)
    try:
        shutil.copytree(source, staging, symlinks=True)
        _verify_mxc_tree(staging, owner_version=version_dir.name)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging


def _publish_mxc_tree(install_root: Path, staged: Path) -> tuple[Path, Path | None]:
    """Swap *staged* into ``<install_root>/mxc``; return (destination, backup).

    The previous tree (if any) is renamed aside rather than deleted so
    :func:`_rollback_mxc_tree` can restore it when the paired ``current``
    swap fails. Raises :class:`UpgradeError` and leaves the previous tree live
    on any failure.
    """
    destination = install_root / _MXC_DIRNAME
    if destination.is_symlink():
        shutil.rmtree(staged, ignore_errors=True)
        raise UpgradeError(f"refusing to replace {destination}: it is a symlink; remove it and re-run")
    backup: Path | None = None
    if destination.exists():
        if not destination.is_dir():
            shutil.rmtree(staged, ignore_errors=True)
            raise UpgradeError(f"refusing to replace {destination}: it is not a directory")
        backup = install_root / f"{_MXC_BACKUP_PREFIX}{os.getpid()}"
        if backup.is_symlink() or backup.is_file():
            backup.unlink()
        elif backup.exists():
            shutil.rmtree(backup)
        destination.rename(backup)
    try:
        staged.rename(destination)
    except OSError as exc:
        if backup is not None:
            with contextlib.suppress(OSError):
                backup.rename(destination)
        shutil.rmtree(staged, ignore_errors=True)
        raise UpgradeError(f"could not install the MXC executor tree at {destination}: {exc}") from exc
    return destination, backup


def _rollback_mxc_tree(destination: Path, backup: Path | None) -> None:
    """Restore the pre-publish MXC tree after a failed ``current`` swap."""
    with contextlib.suppress(OSError):
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        elif destination.exists() or destination.is_symlink():
            destination.unlink()
        if backup is not None and (backup.exists() or backup.is_symlink()):
            backup.rename(destination)


def _finalize_mxc_tree(backup: Path | None) -> None:
    """Discard the previous MXC tree once ``current`` points at the new version."""
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def _api_port_of(data_dir: Path) -> int:
    """The persisted API port (state.json via the secrets-keyed loader)."""
    from farna.launcher.secrets_file import _load_existing
    from farna.launcher.state import load_state

    secrets = _load_existing(data_dir / _SECRETS_FILENAME)
    owned_state = load_state(data_dir / _STATE_FILENAME, secrets.state_hmac_key)
    return int(owned_state.api_port)


def _resolve_current_target(install_root: Path) -> Path:
    """The incumbent (state.json-referenced) version dir - never deleted.

    A DANGLING `current` is repaired first (repair_current_symlink —
    `farna-control start` runs the same repair): an operator's bricked install
    self-heals instead of dead-ending on an internal Python function.
    """
    current_link = install_root / "current"
    if not current_link.is_symlink():
        raise UpgradeError(f"no native install to upgrade under {install_root} (no resolvable `current`) - install.sh sets one up; a populated data dir alone is not an install")
    try:
        resolved_target = current_link.resolve(strict=True)
    except OSError:
        repair_state = repair_current_symlink(install_root)
        if repair_state is None:
            raise UpgradeError(f"the `current` symlink under {install_root} is DANGLING and could not be repaired (no version dir survives) - reinstall:  bash scripts/install.sh") from None
        _log.info("upgrade.current_symlink_repaired version=%s", repair_state)
        try:
            resolved_target = current_link.resolve(strict=True)
        except OSError as exc:
            raise UpgradeError(f"the repaired `current` symlink still does not resolve: {exc}") from exc
    if not resolved_target.is_dir():
        raise UpgradeError(f"the `current` symlink resolves to a non-directory ({resolved_target})")
    return resolved_target


def assert_upgrade_platform() -> None:
    if sys.platform == "darwin":
        raise UpgradeError("macOS native artifact is not yet published; the macOS service/data/launcher seam exists, but no complete signed and notarized Darwin bundle is available for upgrade")
    if sys.platform == "win32":
        raise UpgradeError("the full farna-control upgrade flow is not implemented on Windows yet (TODO(P3)): the versioned-dir/current-symlink swap is a POSIX symlink primitive today")


def _service_unit_path() -> Path:
    from farna.launcher import service as service_module

    return service_module.default_unit_path()


def _run_service_command(argv: list[str], *, why: str) -> None:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603
    except subprocess.TimeoutExpired:
        _log.warning("upgrade.service_command_timed_out argv=%s (%s)", argv, why)
        return
    if result.returncode == 0:
        _log.warning("upgrade.unit_started_after_abort argv=%s (%s)", argv, why)
        return
    detail = (result.stderr or result.stdout or "").strip()
    _log.error("upgrade.unit_restart_after_abort_FAILED rc=%s stderr=%s (%s)", result.returncode, detail[-300:], why)


def _stop_service(unit_path: Path) -> None:
    if sys.platform == "darwin":
        _run_service_command(["launchctl", "unload", "-w", str(unit_path)], why="upgrade stop")
    else:
        from farna.launcher import service as service_module

        _run_service_command(["systemctl", "--user", "stop", service_module.UNIT_FILENAME], why="upgrade stop")


def _restart_service(unit_path: Path, *, why: str) -> None:
    if sys.platform == "darwin":
        _run_service_command(["launchctl", "load", "-w", str(unit_path)], why=why)
    else:
        from farna.launcher import service as service_module

        _run_service_command(["systemctl", "--user", "start", service_module.UNIT_FILENAME], why=why)


def _resolve_upgrade_assets(
    *,
    from_file: Path | None,
    target_version: str | None,
    staging_dir: Path,
    fetch: Callable[[str, Path], None] | None,
) -> tuple[Path, str, Path, Path]:
    """(tarball, version, manifest_file, signature_file) — fetch or --from-file.

    ``--from-file`` is the offline escape hatch: the operator-provided tarball
    must sit beside its SIGNED manifest + ``.sig`` (the same embedded trust
    store verifies it). Otherwise the pinned ``target_version`` assets are
    fetched into the staging dir.
    """
    if from_file is None:
        if target_version is None:  # pragma: no cover - CLI-gated
            raise UpgradeError("a pinned target version is REQUIRED (e.g. bundle-v0.1.0)")
        downloads = fetch_release_assets(target_version, staging_dir / "downloads", fetch=fetch)
        return downloads.tarball, downloads.version, downloads.manifest, downloads.signature
    tarball = Path(from_file)
    if not tarball.is_file():
        raise UpgradeError(f"--from-file: no such file: {from_file}")
    match = re.fullmatch(
        r"(?:farna-control|modulo)-(?P<version>[A-Za-z0-9][A-Za-z0-9._-]*)-(?P<os>linux|darwin)-(?P<arch>amd64|arm64)\.tar\.gz",
        tarball.name,
    )
    if match is None:
        raise UpgradeError("--from-file archive name is malformed: expected exactly farna-control-<version>-<os>-<arch>.tar.gz (or the pre-rebrand modulo-<version>-<os>-<arch>.tar.gz for a legacy archive)")
    os_token = _host_os()
    archive_os = match.group("os")
    if archive_os != os_token:
        raise UpgradeError(f"--from-file archive OS does not match the detected host ({os_token}): {tarball.name}")
    host_arch = _host_arch()
    archive_arch = match.group("arch")
    if archive_arch != host_arch:
        raise UpgradeError(f"--from-file archive architecture '{archive_arch}' does not match the detected host architecture '{host_arch}': {tarball.name}")
    version = _validate_version_segment(match.group("version"))
    manifest_file = tarball.parent / _RELEASE_MANIFEST_NAME
    signature_file = tarball.parent / f"{_RELEASE_MANIFEST_NAME}.sig"
    if not (manifest_file.is_file() and signature_file.is_file()):
        raise UpgradeError(f"--from-file requires the SIGNED manifest beside the tarball: {manifest_file} (+ .sig) - the offline escape hatch verifies against the SAME embedded trust store (ADR 031 Decision 3)")
    return tarball, version, manifest_file, signature_file


def _bundle_alembic_heads(bundle_dir: Path) -> set[str]:
    """The NEW bundle's migration HEAD(s) (empty when it cannot be read)."""
    script = _bundle_script_directory(bundle_dir)
    if script is None:
        return set()
    try:
        return set(script.get_heads())
    except Exception as exc:
        _log.warning("upgrade.bundle_heads_unresolved error=%s", exc)
        return set()


# Possessive quantifiers keep the COPY-header check a single linear pass: the
# previous ``\s*...(?:\([^)]*\))?\s+`` let two whitespace runs compete over the
# same space run and backtrack super-linearly on a long non-matching line
# (S8786). Every quantified run here ends on a character its next token cannot
# consume, so giving characters back is never needed.
_ALEMBIC_COPY_RE = re.compile(r'^COPY\s++(?:"?[\w$]++"?\.)?"?alembic_version"?(?:\s*+\([^)]*+\))?\s++FROM\s++stdin;\s*+$')
_ALEMBIC_INSERT_RE = re.compile(r'^INSERT\s+INTO\s+(?:"?[A-Za-z_][\w$]*"?\.)?"?alembic_version"?\b')
_SQL_STRING_RE = re.compile(r"'((?:[^']|'')*)'")


def _snapshot_dump_path(directory: Path) -> Path | None:
    """The snapshot's SQL dump path as recorded in its manifest."""
    try:
        manifest = json.loads((directory / SNAPSHOT_MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    dump_name = manifest.get("dump_name") if isinstance(manifest, dict) else None
    if not isinstance(dump_name, str) or not dump_name or Path(dump_name).name != dump_name:
        return None
    return directory / dump_name


def _insert_revisions(line: str) -> set[str]:
    """The ``alembic_version`` values carried by a SQL INSERT line."""
    return {quoted.replace("''", "'") for quoted in _SQL_STRING_RE.findall(line)}


def _read_dump_schema_state(dump_path: Path) -> tuple[set[str], bool]:
    """Collect revisions from a dump; report whether a COPY block was unterminated."""
    revisions: set[str] = set()
    in_copy = False
    with dump_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.rstrip("\r\n")
            if in_copy:
                if line == "\\.":
                    in_copy = False
                    continue
                value = line.strip()
                if value:
                    revisions.add(value)
                continue
            if _ALEMBIC_COPY_RE.match(line.strip()):
                in_copy = True
            elif _ALEMBIC_INSERT_RE.match(line.strip()):
                revisions.update(_insert_revisions(line))
    return revisions, in_copy


def _dump_schema_state(directory: Path) -> list[str]:
    """The ``alembic_version`` revisions captured in a snapshot's own dump.

    Reads the snapshot's plain SQL dump (never the live database): a COPY
    block (pg_dump's default) or INSERT statements. Returns sorted distinct
    revision ids, ``[]`` when the dump carries no ``alembic_version`` rows, and
    ``['unknown']`` when the dump cannot be read or its COPY block is unterminated
    so callers fail closed instead of guessing.
    """
    dump_path = _snapshot_dump_path(directory)
    if dump_path is None:
        return ["unknown"]
    try:
        revisions, unterminated = _read_dump_schema_state(dump_path)
    except OSError:
        return ["unknown"]
    if unterminated:
        return ["unknown"]
    return sorted(revisions)


def verify_existing_snapshot_stopped(data_dir: Path) -> Path:
    """The installer ``--skip-backup`` check when the bundled stack is STOPPED.

    ``--skip-backup`` skips the DUMP, not the recovery point. The installer
    runs that path after the operator stopped the stack (a stopped stack
    cannot be dumped), so :func:`live_database_revisions` cannot reach the
    database. An INTACT snapshot must satisfy both schema checks: its recorded
    revisions must agree with the ``alembic_version`` rows contained in its own
    dump AND with the incumbent bundle's own migration-tree head(s). The latter
    rejects a stale-but-self-consistent snapshot retained from an older
    release. Unknown or unreadable state on any side is refused, never guessed.
    """
    current_heads = _alembic_heads()
    for entry in _snapshot_dirs(data_dir):
        if not snapshot_is_intact(entry):
            continue
        recorded = _recorded_heads(entry)
        dumped = _dump_schema_state(entry)
        if _records_schema_state(recorded, dumped) and _records_schema_state(recorded, current_heads):
            _log.info("upgrade.skip_backup_snapshot_found dir=%s stopped_stack=true", entry)
            return entry
        _log.info(
            "upgrade.skip_backup_snapshot_stale dir=%s recorded=%s dump=%s incumbent=%s stopped_stack=true",
            entry,
            ",".join(recorded),
            ",".join(dumped),
            ",".join(current_heads),
        )
    raise UpgradeError(
        f"Refusing --skip-backup: no verified pre-upgrade snapshot of the CURRENT schema exists under {data_dir} "
        "(the bundled stack is stopped, so the snapshot's recorded schema is checked against the alembic_version "
        "rows in its own dump AND against the incumbent bundle's migration head(s)). --skip-backup skips the DUMP, "
        "not the recovery point: an intact snapshot that records a DIFFERENT schema state cannot restore this "
        "database. Run the upgrade once with the stack live so a snapshot of the current state is taken, then "
        "re-run with --skip-backup only if the first pass stopped before the swap."
    )


def _require_existing_snapshot(data_dir: Path, *, current_heads: list[str] | None = None) -> Path:
    """A ``--skip-backup`` run must have a VERIFIED snapshot OF THE CURRENT SCHEMA.

    ``--skip-backup`` skips the DUMP, not the recovery point: it is the
    installer's second pass (the stack had to be stopped for the swap, so the
    dump taken moments earlier on the first pass is the authoritative one).
    Proceeding with no snapshot at all would remove the only way back from a
    forward-migrated schema, which is exactly what the operator is told cannot
    happen — so refuse, naming the flow.

    "Verified" now includes the SCHEMA STATE: the snapshot's recorded
    revision(s) must equal the LIVE database's current revision(s)
    (*current_heads*, read by the caller before the swap). An intact snapshot
    several migrations stale is not a recovery point for this database —
    restoring it would roll the schema back past data the database already
    holds — and returning it would point ``restore_guidance`` at an archive
    that cannot recover the current state. Unknown heads on either side cannot
    be compared, so they are refused rather than guessed.
    """
    for entry in _snapshot_dirs(data_dir):
        if not snapshot_is_intact(entry):
            continue
        recorded = _recorded_heads(entry)
        if _records_schema_state(recorded, current_heads):
            _log.info("upgrade.skip_backup_snapshot_found dir=%s", entry)
            return entry
        _log.info("upgrade.skip_backup_snapshot_stale dir=%s recorded=%s current=%s", entry, ",".join(recorded), ",".join(current_heads or []))
    raise UpgradeError(
        f"Refusing --skip-backup: no verified pre-upgrade snapshot of the CURRENT schema exists under {data_dir}"
        + (f" (the database records {', '.join(current_heads)})." if current_heads else ".")
        + " --skip-backup skips the DUMP, not the recovery point: an intact snapshot that records a DIFFERENT schema state "
        "cannot restore this database. Run the upgrade once with the stack live so a snapshot of the current state is taken, "
        "then re-run with --skip-backup only if the first pass stopped before the swap."
    )


def _run_upgrade_preflight(
    *,
    skip_backup: bool,
    data_dir: Path,
    reserve_target: Path,
    bundle_dir: Path,
    release_manifest: ReleaseManifest,
    tarball: Path,
    version: str,
) -> Path | None:
    """Pre-flight skew report + readability checks + the enforced dump; returns the snapshot dir.

    Runs BEFORE anything version-specific: the PG-major gate, the skew/readability
    check and the quantified disk preflight. The DB side of both checks is read
    from the LIVE DATABASE (never from the old bundle's script heads — a
    database already migrated ahead is only detectable by asking it).

    ORDER (FAR-2667 + ADR 072): PG-major gate -> live skew report / readability
    check -> snapshot -> disk preflight. A readable database ahead of the target
    is reported with its release distance and NOT refused (ADR 072 Decision 1);
    unreadable live state is fail-closed. The readability check re-runs after
    the snapshot, which is when it can decide from the snapshot's recorded
    heads if the live probe read "unknown".

    A snapshot is taken only when a migration is actually pending (the
    database's revisions differ from the TARGET bundle's heads). A database
    already at the target head cannot be changed by this boot, so no snapshot
    is taken and one line says so. On ``skip_backup`` a verified snapshot must
    already exist, and the live probe answers the downgrade check.
    """
    _check_pg_major(release_manifest.components, data_dir, bundle_dir)
    db_heads = live_database_revisions(data_dir)
    # ADR 072 Decision 6: report the live release skew before any snapshot
    # work. Readable skew (including a database ahead of the target) is
    # reported with direction and distance and never refused; unreadable state
    # stays fail-closed. The post-snapshot check below re-runs as the decisive
    # readability check when the live probe could not read the revision.
    _report_live_skew(db_heads, bundle_dir, target_release=version)
    if skip_backup:
        existing = _require_existing_snapshot(data_dir, current_heads=db_heads)
        snapshot_dir: Path | None = existing
    else:
        target_heads = _bundle_alembic_heads(bundle_dir)
        pending = _pending_against(db_heads, target_heads)
        if pending is False:
            _log.info("upgrade.no_migration_pending snapshot_skipped=true data_dir=%s heads=%s", data_dir, ",".join(sorted(target_heads)))
            snapshot_dir = None
        else:
            # The helper re-checks pending against the TARGET bundle's heads,
            # so this decision and its own can never disagree about which code
            # is being upgraded TO. An UNREADABLE bundle tree is passed as an
            # EMPTY list (never None): that reads as "undecidable" inside the
            # helper and takes the snapshot, where None would fall back to this
            # runtime's own heads and silently skip the recovery point.
            # `target_bundle` is passed TOO: the heads answer "is a migration
            # pending", the bundle's full revision tree is what the FAR-2659
            # guard compares the live database against.
            snapshot = pre_upgrade_dump(
                data_dir,
                bin_dir=_prior_pg_bin(reserve_target),
                release=version,
                target_heads=sorted(target_heads),
                target_bundle=bundle_dir,
            )
            snapshot_dir = snapshot.directory if snapshot is not None else None
            if snapshot is None:
                _log.warning("upgrade.snapshot_skipped_after_pending_probe data_dir=%s", data_dir)
    check_no_downgrade(db_heads, snapshot_dir, bundle_dir, target_release=version)
    _quantified_disk_preflight(tarball, data_dir)
    return snapshot_dir


def _report_live_skew(db_heads: list[str], bundle_dir: Path, *, target_release: str | None = None) -> None:
    """Report readable live skew BEFORE any snapshot is written (ADR 072).

    Kept fail-closed only for unreadable state (handled inside
    :func:`check_no_downgrade`); readable skew is reported and never refuses.
    An unknown or empty probe is not a refusal either: the decisive readability
    check re-runs after the snapshot (whose recorded heads are the documented
    fallback), so a transient probe failure cannot turn into a hard refusal
    before a recovery point exists.
    """
    if not db_heads or "unknown" in db_heads:
        return
    check_no_downgrade(db_heads, None, bundle_dir, target_release=target_release)


def _pending_against(db_heads: list[str], target_heads: set[str]) -> bool | None:
    """Is the database behind *target_heads*? ``None`` when either side is unknown."""
    if not db_heads or "unknown" in db_heads or not target_heads:
        return None
    return set(db_heads) != set(target_heads)


def perform_upgrade(
    data_dir: Path,
    *,
    install_root: Path,
    target_version: str | None = None,
    from_file: Path | None = None,
    skip_backup: bool = False,
    fetch: Callable[[str, Path], None] | None = None,
    boot: Callable[..., int] | None = None,
    now: Callable[[], float] = time.time,
) -> UpgradeResult:
    """The end-to-end `farna-control upgrade` flow (FAR-675, ADR 031 Decision 7).

    Stage order (destructive last):

    1. Refuse an upgrade while the previous upgrade marker is unacknowledged
       (intent/fallback), so a failed native fallback cannot be overwritten.
       Fetch the target bundle (or point --from-file at a local tarball);
       SIGNATURE-verify the release manifest (current+next trust store);
       verify the tarball sha256 against it BEFORE extraction.
    2. Pre-flight refusals BEFORE the swap: PG major vs PG_VERSION (hard,
       never auto-initdb - the manual pg_upgrade remediation), downgrade
       (DB revision ahead of the target head), quantified disk (incl. dump
       headroom).
    3. The ENFORCED pre-upgrade pg_dump (--skip-backup is the loud flag; a
       verified snapshot is still required, else the flow refuses).
    4. The service-aware stop (the FAR-674 systemd user unit when
       installed, else the foreground lock holder); then a live-process
       exe/cwd refusal naming every PID under the incumbent version dir.
    5. The atomic `current` symlink swap (POSIX rename(2) - Windows
       refuses at the seam, TODO(P3)) + upgrade.json written BEFORE the
       boot.
    6. Boot the new bundle's lifespan migrations via `launcher start`,
       gated on /healthz. After a HEALTHY gate the FAR-674 systemd unit is
       restarted (best-effort; without the unit the flow leaves the stack
       stopped and the refusal/runbook wording says so) - the boot child is
       stopped through the VERIFIED stop path (`request_stop` for its data
       dir, then a bounded wait proving the system worker's port is free;
       FAR-3115), so the resting state is deliberately the systemd-managed
       service, never an orphaned boot child or its leaked worker.
    7. On failure: the hard refusal prints the snapshot path + the EXACT
       manual restore command restoring BOTH binary AND data (explicit
       forward-migrated-schema wording). NO automatic restore runs (the
       fast-follow design is recorded in ADR 031 Decision 7 - the message
       references it). Every post-stop abort restarts the stopped unit
       best-effort: a refusal must never leave the stack DARK.
    8. Retention (the last 2 version dirs; sweep caches; never the
       state.json-referenced incumbent or the re-run .prev-<ts> copies).
    """
    if target_version is not None:
        target_version = _validate_version_segment(_strip_bundle_prefix(target_version))
    assert_upgrade_platform()
    _refuse_upgrade_after_unacknowledged_failure(data_dir)
    reserve_target = _resolve_current_target(install_root)
    previous_version = reserve_target.name
    scrub_os_environment()

    with tempfile.TemporaryDirectory(prefix="modulo-upgrade-") as temp:
        staging_dir = Path(temp)
        tarball, version, manifest_file, signature_file = _resolve_upgrade_assets(
            from_file=from_file,
            target_version=target_version,
            staging_dir=staging_dir,
            fetch=fetch,
        )
        release_manifest = _verify_release_stage(manifest_file, signature_file, tarball, version)

        _log.info("upgrade.release_manifest_verified release=%s", release_manifest.release)
        bundle_dir = extract_and_verify_bundle(tarball, staging_dir / "extracted")
        # Post-extraction manifest check: any entry naming a bundle member is
        # checked against the file as it sits in the extracted bundle.
        _verify_extracted_bundle_artifacts(bundle_dir, release_manifest, tarball.name)

        # -- Pre-flight refusals + enforced dump (BEFORE anything version-specific)
        snapshot_dir = _run_upgrade_preflight(
            skip_backup=skip_backup,
            data_dir=data_dir,
            reserve_target=reserve_target,
            bundle_dir=bundle_dir,
            release_manifest=release_manifest,
            tarball=tarball,
            version=version,
        )
        clear_restore_schema_pin(data_dir, reason=f"explicit forward upgrade {previous_version} -> {version}")

        # -- The DESTRUCTIVE phase (stages 4-8) ---------------------------
        # Intent is durable before the stop so a crash cannot make current look
        # authoritative on the next boot.
        marker_path = write_upgrade_marker(
            data_dir,
            previous_version=previous_version,
            version=version,
            pre_upgrade_snapshot=snapshot_dir,
            upgraded_at=now(),
            install_root=install_root,
        )
        _log.info("upgrade.marker_intent_written path=%s state=%s", marker_path, UPGRADE_MARKER_INTENT)
        stop_running_stack(data_dir)
        try:
            no_live_process_inside(reserve_target)
            assert_not_held(data_dir)
            _target_dir, prior_dir = _move_into_place(bundle_dir, install_root, version)
            # Publish the new bundle's MXC executor tree at
            # <install_root>/mxc (the resolver path) paired with the `current`
            # swap. Staging + verification happen before any live mutation; if
            # the `current` swap fails the previous tree is restored so the
            # pair never desyncs.
            mxc_staging = _stage_mxc_tree(install_root, _target_dir)
            mxc_destination: Path | None = None
            mxc_backup: Path | None = None
            if mxc_staging is not None:
                mxc_destination, mxc_backup = _publish_mxc_tree(install_root, mxc_staging)
            try:
                atomic_symlink_swap(install_root / "current", f"versions/{version}")
            except BaseException:
                if mxc_destination is not None:
                    _rollback_mxc_tree(mxc_destination, mxc_backup)
                raise
            _finalize_mxc_tree(mxc_backup)
        except UpgradeError:
            _restart_unit_best_effort(why="post-stop abort: restoring the stopped service")
            raise
        _log.info("upgrade.marker_written path=%s state=%s", marker_path, UPGRADE_MARKER_INTENT)
        boot_runner = boot or run_boot
        prior_link_target = prior_dir.name if prior_dir is not None else None
        try:
            boot_runner(_bundled_boot_argv(install_root, data_dir), api_port=_api_port_of(data_dir))
        except UpgradeError as exc:
            raise UpgradeError(
                f"{exc}\n\n"
                + restore_guidance(
                    snapshot=snapshot_dir,
                    previous_version=previous_version,
                    install_root=install_root,
                    data_dir=data_dir,
                    prior_link_target=prior_link_target,
                )
            ) from exc
        update_upgrade_marker(data_dir, state=UPGRADE_MARKER_COMMITTED, fallback_used=False)
        _log.info("upgrade.marker_committed path=%s state=%s", marker_path, UPGRADE_MARKER_COMMITTED)
        _restart_unit_best_effort(why="healthy post-upgrade boot gate passed: restoring the service")
        pruned = prune_versions(install_root, current_target=reserve_target)
        pruned += sweep_upgrade_caches(install_root)

    return UpgradeResult(
        previous_version=previous_version,
        version=version,
        snapshot=snapshot_dir,
        marker_path=marker_path,
        pruned=pruned,
    )


def _verify_release_stage(manifest_file: Path, signature_file: Path, tarball: Path, version: str) -> ReleaseManifest:
    """Signature-verify the manifest + tarball sha256; assert the release tag.

    A ManifestSecurityError (tampered/garbled/missing) surfaces as
    :class:`UpgradeError` - the CLI's error handling turns THAT into a clean
    ClickException, never a raw traceback. The manifest's release field must
    equal the requested bundle tag (never sign one version and ship another).
    """
    expected_release = f"bundle-v{version}"
    try:
        release_manifest = manifest_module.verify_manifest(manifest_file.read_bytes(), manifest_module.read_signature_file(signature_file))
        expected_tarball_sha = release_manifest.checksum_for(tarball.name)
        if release_manifest.release != expected_release:
            raise UpgradeError(f"the signed release manifest describes '{release_manifest.release}', not the requested bundle {expected_release} - refusing the cross-version mismatch")
        tarball_sha = _sha256_file(tarball)
    except ManifestSecurityError as exc:
        raise UpgradeError(f"release manifest verification FAILED: {exc}") from exc
    if tarball_sha != expected_tarball_sha:
        raise UpgradeError(f"the signed release manifest sha256 MISMATCH for {tarball.name}: expected {expected_tarball_sha}, got {tarball_sha} - do not use this download; report it at https://github.com/farnalabs/farna-control/issues")
    return release_manifest


# FAR-3216: release-side assets that are published beside the bundle but carry
# no version in their name, so the version-delimited shape below cannot
# recognise them. A manifest that lists one must not expect it inside the
# bundle tarball.
_UNVERSIONED_SIBLING_ASSETS = frozenset({"verify_evidence_pack.py"})


def _is_sibling_release_asset(name: str, release: str, bundle_dir: Path) -> bool:
    """Is *name* another download of this release, rather than a bundle member?

    A sibling release asset is a bare filename (a release asset name has no
    path) accepted in one of two shapes: a KNOWN unversioned release asset
    (:data:`_UNVERSIONED_SIBLING_ASSETS`, e.g. the standalone evidence
    verifier), or a name carrying this release's version delimited as release
    assets are named (``-<v>-`` or ``_<v>_``). In both cases nothing of that
    name may exist in the extracted bundle: a same-named file there is a bundle
    member. Anything else is a bundle member, so a missing one still refuses.
    """
    if name in _UNVERSIONED_SIBLING_ASSETS:
        return not os.path.lexists(bundle_dir / name)
    version = re.escape(release.removeprefix("bundle-v"))
    if re.fullmatch(rf"[A-Za-z0-9._-]*[-_]{version}[-_][A-Za-z0-9._-]*", name) is None:
        return False
    return not os.path.lexists(bundle_dir / name)


def _verify_extracted_bundle_artifacts(bundle_dir: Path, release_manifest: ReleaseManifest, tarball_name: str) -> None:
    """Post-extraction gate for the manifest entries that name bundle members.

    The published manifest lists the release's downloads side by side (the
    Linux tarball, DMGs, compose archive, .deb). Only the tarball is fetched,
    and it was sha256-verified before extraction; the others are not inside it
    and are skipped. A manifest may also list files inside the bundle (the
    bundle build job lists ``pg/bin/postgres``, ``redis/redis-server``, ...):
    each of those must be present and match. The bundle's own SHA256SUMS is
    checked separately by :func:`extract_and_verify_bundle`.
    """
    try:
        bundle_side_manifest = replace(
            release_manifest,
            artifact_checksums={name: entry for name, entry in release_manifest.artifact_checksums.items() if name != tarball_name and not _is_sibling_release_asset(name, release_manifest.release, bundle_dir)},
        )
        manifest_module.verify_artifacts(bundle_dir, bundle_side_manifest)
    except manifest_module.ManifestSecurityError as exc:
        raise UpgradeError(f"bundle-side manifest verification FAILED after extraction: {exc}") from exc


if __name__ == "__main__":
    sys.exit(main())
