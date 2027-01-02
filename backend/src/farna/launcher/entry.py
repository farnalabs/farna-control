"""``farna-control start`` boot orchestration (ADR 031 Decisions 1/2).

IMPORT-ORDER CONTRACT (locked by ``tests/unit/launcher/test_entry.py``):
the FIRST ``modulo`` import at module top level must be
``farna.launcher.env_safety``, no other ``farna`` import may appear at
module top level, and :func:`run_start`'s first action must be
``scrub_os_environment()``. A launcher-hostile variable inherited from the
calling shell (``PG*``, ``PYTHONPATH``, ``LD_*``, a poisoned trust store)
must never reach any project import or the bundled runtime. Every other
project import below is therefore lazy and happens only after the scrub.
The PUBLISHED console script (``farna.cli.main``) also scrubs at its own
module import — BEFORE it imports ``farna.cli.backup`` (psycopg, settings,
apply) — so the backup/restore path is covered on the real entry point too
(locked by the import-hygiene subprocess test).

Platform: the bundled runtime runs on Linux and macOS. The child-death shim
needs a process start-time identity, which the supervisor's platform seam
provides from /proc STARTTIME on Linux and from libproc's
``proc_pidinfo(PROC_PIDTBSDINFO)`` on macOS. Windows carries the TODO(P3)
seam and is refused loudly.

Boot order (ADR 031 Decision 2):

1. scrub the OS environment,
2. acquire the exclusive data-dir lock (whole lifetime),
3. verify the bundled binaries exist (fail fast with a --bin-dir hint),
4. first-boot bootstrap: 0600 secrets file, HMAC state.json, initdb,
5. spawn bundled Postgres + Redis, await health probes,
6. ensure the app database, compose + pin the config env file, build
   Settings (roles + migrations run through the promoted lifespan path via
   ``DATABASE_ADMIN_URL``),
7. spawn SAQ children once migration-head readiness is confirmed,
8. serve the API with uvicorn in-process (loopback bind, port from
   state.json), with ordered teardown on every exit path.

``--detach`` double-forks + setsid (POSIX) with logs in the data dir; the
intermediate fork waits for a readiness handshake from the detached
grandchild and forwards boot failures to the original stderr BEFORE the
caller's process exits, so a failed detached boot can never surface as a
silent success. The handshake's ``ready`` means the stack is USABLE (the API
lifespan has completed its boot guards, migrations and role bootstrap), not
that uvicorn is about to start (FAR-2850). TODO(P3): the Windows service seam.

Terminal degraded (FAR-674): a crash-cap trip is TERMINAL. The supervisor
persists the degrade record (``degraded.json`` sibling of state.json —
reason + the last crash backtraces) and the launcher exits with
``policy.DEGRADED_EXIT_CODE``; a subsequent normal start REFUSES with the
persisted reason and the resume path until ``farna-control start --clear-degraded``
(or ``farna-control clear-degraded``) clears the record. When the degrade happens
within ``policy.UPGRADE_DEGRADED_WINDOW_SECONDS`` of a recorded upgrade
boot (the ``upgrade.json`` marker FAR-675's machinery writes), the exit
and refusal messages additionally carry the refuse/restore guidance and the
pre-upgrade snapshot path.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import select
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from farna.core.bundled_runner.workspace_network import WorkspaceNetworkReport
    from farna.launcher.supervisor import ProbeOutcome

from farna.launcher import env_safety

_log = logging.getLogger(__name__)

# The ONE name every native bundle launcher must export, and the ONE name the
# resolver reads. The macOS bundle build (scripts/macos/build-native-bundle.sh)
# reads the compiled launcher's exported name back and asserts it against this
# constant at build time, so a rename on either side fails that bundle build
# instead of the installed app's first boot; the Windows launcher and the Linux
# bundle wrapper are held to the same name by unit tests, not by their builds.
# FAR-2554: the launchers kept
# exporting the pre-rebrand bin-dir name after the resolver was
# renamed, so the env value was ignored and the boot fell through to the
# ``<sys.prefix>/bundled/bin`` default that no bundle produces.
BUNDLED_BIN_DIR_ENV = "FARNA_CONTROL_BUNDLED_BIN_DIR"
# Every bundled binary the launcher resolves out of *bin_dir* at boot. The boot
# gate, the macOS bundle build and the doctor probe share these tuples so the
# layout, the verification and the diagnostics cannot drift apart.
# The Windows bundle stages them into ``<bundle>\\bin`` - the single bin
# directory its compiled launcher exports - and the PostgreSQL support trees they
# need into ``<bundle>\\share`` and ``<bundle>\\lib``, because PostgreSQL derives
# share/lib by trimming its OWN executable's bin directory. A bin-only payload
# therefore resolves here and still fails at initdb. The build-time gate that
# asserts the staged Windows tree against this tuple is
# scripts/windows/check_windows_bundle_payload.py.
# FAR-2323: Windows ships Garnet (Microsoft, MIT, native .NET) as the bundled
# Redis-compatible server instead of the MSYS2-built Valkey, whose POSIX port
# failed on Windows first on config-path translation and then on socket bind
# with EACCES. POSIX keeps its existing Redis/Valkey tuple unchanged.
POSTGRES_REQUIRED_BUNDLED_BINARIES: tuple[str, ...] = ("initdb", "postgres", "pg_isready")
POSIX_REQUIRED_BUNDLED_BINARIES: tuple[str, ...] = (*POSTGRES_REQUIRED_BUNDLED_BINARIES, "redis-server", "redis-cli")
WINDOWS_REQUIRED_BUNDLED_BINARIES: tuple[str, ...] = (*POSTGRES_REQUIRED_BUNDLED_BINARIES, "GarnetServer")
REQUIRED_BUNDLED_BINARIES: tuple[str, ...] = WINDOWS_REQUIRED_BUNDLED_BINARIES if sys.platform == "win32" else POSIX_REQUIRED_BUNDLED_BINARIES
POSTGRES_HOST = "127.0.0.1"
# THE single definition of the app database name (FAR-2561). This module CREATES
# the database (``_ensure_app_database``), so it owns the name; every composer of
# a database URL imports it from here — ``launcher.config_source`` (DATABASE_URL,
# DATABASE_ADMIN_URL and the derived system URL) and ``launcher.upgrade`` (the
# pre-upgrade dump). Never re-declare the literal in another module.
#
# It lives HERE rather than in the leaf ``launcher.config_source`` because entry's
# import-order contract (ADR 031 Decision 2, locked by tests) forbids any
# top-level project import beyond ``env_safety`` — and ``config_source`` imports
# ``farna.db.url_utils``, so importing it here would pull ``farna.db`` into the
# pre-scrub import path. The dependency therefore points config_source -> entry.
#
# The drift this closes: config_source carried its own ``APP_DB_NAME = "modulo"``
# while this module created ``farna_control``, so the API connected to a database
# first boot never created — ``database "modulo" does not exist`` — and never
# became healthy.
APP_DB_NAME = "farna_control"

# Strict grammar for any SQL identifier the launcher interpolates into DDL
# (CREATE DATABASE cannot take a bound parameter). re.ASCII pins \w to
# [A-Za-z0-9_] so the accepted set stays byte-identical to the old class.
_SQL_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*", re.ASCII)


def _validate_sql_identifier(name: str, what: str) -> str:
    """Return ``name`` if it is a safe SQL identifier, else raise BootError."""
    if not _SQL_IDENTIFIER_RE.fullmatch(name):
        raise BootError(f"{what} is not a safe SQL identifier: {name!r}")
    return name


def _announce_url(data_dir: Path) -> None:
    """Best-effort: print the ready URL to stdout (FAR-3029).

    A successful boot must never fail because its URL could not be announced, so
    a missing/unreadable ``state.json`` (or any unexpected error) is swallowed.
    """
    try:
        from farna.launcher import ui

        port = ui.read_api_port(data_dir)
        if port is None:
            return
        sys.stdout.write(f"Farna Control is running at {ui.url_for_port(port)}\n")
        sys.stdout.flush()
    except Exception:  # best-effort: the URL announcement is advisory only
        _log.debug("entry.ready_url_unavailable", exc_info=True)


def _detached_failure_hint(message: str, data_dir: Path) -> str:
    """Append the absolute launcher-log path and the ``farna-control logs`` hint.

    ``data_dir`` may be relative (a relative ``--data-dir``); the log path must
    always be ABSOLUTE so the operator can open it from anywhere.
    """
    log_path = (data_dir / LAUNCHER_LOG_FILENAME).resolve()
    return f"{message}\nSee {log_path} for details, or run `farna-control logs` with the same --data-dir."


SECRETS_FILENAME = "secrets.json"
PGDATA_DIRNAME = "pgdata"
LAUNCHER_LOG_FILENAME = "launcher.log"
PG_VERSION_FILE = "PG_VERSION"

# Bound on how long the --detach handshake waits for the grandchild's
# readiness signal (first boot runs initdb, which can take minutes).
_DETACH_HANDSHAKE_TIMEOUT_SECONDS = 300.0
_DETACHED_READY_LINE = "ready"
_DETACHED_FAILED_LINE_PREFIX = "failed: "
_DETACHED_REFUSED_LINE_PREFIX = "refused: "


class _DetachedSchemaPinRefusal(str):
    pass


def _parse_detached_handshake_line(line: str) -> str | None:
    if line == _DETACHED_READY_LINE:
        return None
    if line.startswith(_DETACHED_REFUSED_LINE_PREFIX):
        return _DetachedSchemaPinRefusal(f"detached boot failed: {line.removeprefix(_DETACHED_REFUSED_LINE_PREFIX)}")
    return f"detached boot failed: {line.removeprefix(_DETACHED_FAILED_LINE_PREFIX)}"


def _detached_outcome_exit_code(outcome: str) -> int:
    if isinstance(outcome, _DetachedSchemaPinRefusal):
        from farna.db import alignment

        return alignment.EXIT_SCHEMA_PIN_REFUSED
    return 1


# The launcher-owned public surface (consumed by the CLI group; vulture's
# dead-code gate special-cases __all__).
__all__ = [
    "APP_DB_NAME",
    "BUNDLED_BIN_DIR_ENV",
    "POSIX_REQUIRED_BUNDLED_BINARIES",
    "POSTGRES_REQUIRED_BUNDLED_BINARIES",
    "REQUIRED_BUNDLED_BINARIES",
    "WINDOWS_REQUIRED_BUNDLED_BINARIES",
    "BootError",
    "SchemaPinRefusedError",
    "default_data_dir",
    "resolve_bin_dir",
    "run_start",
]


class BootError(RuntimeError):
    """Raised when the launcher boot cannot proceed safely."""


class SchemaPinRefusedError(BootError):
    """The boot would migrate the database schema above the restored pin."""


def default_data_dir() -> Path:
    """Return the platform-native launcher data directory."""
    from farna.launcher.platform import LauncherPlatformError
    from farna.launcher.platform import default_data_dir as resolve_platform_data_dir

    try:
        return resolve_platform_data_dir()
    except LauncherPlatformError as exc:
        raise BootError(str(exc)) from exc


def resolve_bin_dir(bin_dir: Path | None = None) -> Path:
    """Resolve the bundled-binaries directory (param > env > install default).

    A native bundle's launcher exports ``BUNDLED_BIN_DIR_ENV`` and the bundle
    ships the binaries (or in-bundle symlinks) there; that export is the
    authority, because the layout differs per bundle (``<bundle>/bin`` for the
    macOS/Windows app, ``<bundle>/pg/bin`` for the Linux tarball). The final
    ``sys.prefix/bundled/bin`` arm is only an install default for a layout that
    sits beside the interpreter - no shipped bundle relies on it.
    """
    if bin_dir is not None:
        return bin_dir
    from_env = os.environ.get(BUNDLED_BIN_DIR_ENV)
    if from_env:
        return Path(from_env)
    return Path(sys.prefix) / "bundled" / "bin"


@dataclass
class _RunState:
    """Boot/serving coordination shared by signals and the serve loop."""

    shutdown_requested: threading.Event = field(default_factory=threading.Event)
    degraded: threading.Event = field(default_factory=threading.Event)
    serve_stop: threading.Event = field(default_factory=threading.Event)
    force_exit: threading.Event = field(default_factory=threading.Event)
    signal_count: int = 0
    monitor_stopper: Callable[[], None] | None = None

    def install_signal_handlers(self) -> None:
        def _handle(_signum: int, _frame: object) -> None:
            self.signal_count += 1
            self.shutdown_requested.set()
            self.serve_stop.set()
            if self.signal_count >= 2:
                # A second Ctrl-C means the operator is done waiting for
                # the graceful drain: uvicorn must force-exit.
                self.force_exit.set()
            self.stop_monitor()

        signal.signal(signal.SIGINT, _handle)
        if sys.platform == "win32":
            # The C launcher forwards Ctrl-C / Ctrl-Break to this process's
            # group as a CTRL_BREAK_EVENT, which Python delivers as SIGBREAK.
            # Without a handler the event falls through to the default
            # terminator, which kills the process instead of letting the serve
            # loop drain; wiring SIGBREAK (and SIGINT for a direct console
            # Ctrl-C) to the same ordered-teardown handler is what makes a
            # Windows stop exit 0 with every child reaped.
            sigbreak = getattr(signal, "SIGBREAK", None)
            if sigbreak is not None:
                signal.signal(sigbreak, _handle)
            return
        signal.signal(signal.SIGTERM, _handle)

    def stop_monitor(self) -> None:
        if self.monitor_stopper is not None:
            self.monitor_stopper()

    def bind_supervisor(self, supervisor: Any) -> None:
        self.monitor_stopper = supervisor.request_stop


def run_start(
    data_dir: Path | None = None,
    *,
    detach: bool = False,
    bin_dir: Path | None = None,
    clear_degraded: bool = False,
    serve: Callable[[str, int, threading.Event], None] | None = None,
    upgrade_boot: bool = False,
) -> int:
    """Boot the single-install stack and serve the API until signalled.

    Returns ``policy.DEGRADED_EXIT_CODE`` on a terminal-degraded exit, 0 on
    a clean shutdown (SIGINT/SIGTERM), 1 on a failed boot. ``serve`` is the
    uvicorn seam (tests substitute a stub); it blocks until its
    ``stop_event`` is set. ``clear_degraded`` removes a persisted
    terminal-degraded record before the boot (the resume path).
    ``upgrade_boot`` marks the upgrade flow's own health-gated boot of the
    target release, which the marker gate must let through. Raises
    :class:`SchemaPinRefusedError` when this release would migrate the database
    schema above the post-restore schema pin; a refusal raised in the detached
    grandchild is returned as :data:`farna.db.alignment.EXIT_SCHEMA_PIN_REFUSED`
    (77) instead.
    """
    # FIRST ACTION — before any other modulo import (ADR 031 Decision 2).
    env_safety.scrub_os_environment()
    effective_data_dir = data_dir if data_dir is not None else default_data_dir()
    from farna.launcher.restore import restore_is_pending

    if not restore_is_pending(effective_data_dir):
        _assert_schema_pin_allows_start(effective_data_dir)
    fallback_launcher = _assert_upgrade_marker_allows_start(effective_data_dir, upgrade_boot=upgrade_boot)
    if fallback_launcher is not None:
        _reexec_previous_release(
            fallback_launcher,
            data_dir=effective_data_dir,
            detach=detach,
            bin_dir=bin_dir,
            clear_degraded=clear_degraded,
        )
    if detach:
        return _start_detached(effective_data_dir, bin_dir, clear_degraded=clear_degraded)
    return _run_foreground(effective_data_dir, bin_dir=bin_dir, clear_degraded=clear_degraded, serve=serve)


def _start_detached(data_dir: Path, bin_dir: Path | None, *, clear_degraded: bool = False) -> int:
    """Double-fork + setsid detach; logs land in the data dir (POSIX only).

    The caller must NOT be told "success" before the detached boot has
    proven itself: the intermediate fork keeps the original stderr and a
    pipe, waits for the grandchild's readiness handshake (the grandchild
    writes ``ready`` once the API lifespan has finished starting -- migrations
    at head and the app role bootstrapped -- or ``failed`` with the error
    text), and forwards the outcome so the CLI's exit code reflects reality.
    """
    if sys.platform == "win32":
        # Deferred P3: Windows service/DETACHED_PROCESS seam.
        raise BootError("--detach is not supported on Windows yet (TODO(P3))")
    read_fd, write_fd = os.pipe()
    first_pid = os.fork()
    if first_pid > 0:
        os.close(read_fd)
        os.close(write_fd)
        _, status = os.waitpid(first_pid, 0)
        code = os.waitstatus_to_exitcode(status)
        os._exit(code if code >= 0 else 1)
    os.setsid()
    second_pid = os.fork()
    if second_pid > 0:
        os.close(write_fd)
        outcome = _await_detached_handshake(read_fd)
        if outcome is None:
            # The stack is usable: tell the operator where it is before exiting
            # (best-effort; a state.json read failure never fails the boot).
            _announce_url(data_dir)
            os._exit(0)
        sys.stderr.write(_detached_failure_hint(outcome, data_dir) + "\n")
        sys.stderr.flush()
        os._exit(_detached_outcome_exit_code(outcome))
    os.close(read_fd)
    data_dir.mkdir(parents=True, exist_ok=True)
    _redirect_stdio(data_dir / LAUNCHER_LOG_FILENAME)
    try:
        code = _run_foreground(data_dir, bin_dir=bin_dir, clear_degraded=clear_degraded, serve=None, ready_fd=write_fd)
    except SchemaPinRefusedError as exc:
        message = f"{_DETACHED_REFUSED_LINE_PREFIX}{exc}\n".encode()
        with contextlib.suppress(OSError):
            os.write(write_fd, message)
        sys.stderr.write(_detached_failure_hint(f"detached boot failed: {exc}", data_dir) + "\n")
        sys.stderr.flush()
        os.close(write_fd)
        from farna.db import alignment

        return alignment.EXIT_SCHEMA_PIN_REFUSED
    except Exception as exc:
        # Catching Exception (not BaseException) lets SystemExit/KeyboardInterrupt
        # propagate as the interpreter intends (S5754); the parent still sees the
        # closed handshake pipe and reports "died before signalling readiness".
        message = f"{_DETACHED_FAILED_LINE_PREFIX}{exc}\n".encode()
        with contextlib.suppress(OSError):
            os.write(write_fd, message)
        # Also reach the (possibly redirected) stderr so the launcher log
        # carries the failure even when no handshake reader exists.
        sys.stderr.write(_detached_failure_hint(f"detached boot failed: {exc}", data_dir) + "\n")
        sys.stderr.flush()
        os.close(write_fd)
        return 1
    except BaseException as exc:
        # SystemExit/KeyboardInterrupt must still propagate (S5754), but the
        # detached child should leave the operator a diagnostic first: write the
        # handshake line and the launcher-log line, then re-raise unchanged.
        message = f"{_DETACHED_FAILED_LINE_PREFIX}{exc}\n".encode()
        with contextlib.suppress(OSError):
            os.write(write_fd, message)
        sys.stderr.write(_detached_failure_hint(f"detached boot failed: {exc}", data_dir) + "\n")
        sys.stderr.flush()
        os.close(write_fd)
        raise
    os.close(write_fd)
    return code


def _await_detached_handshake(read_fd: int) -> str | None:
    """Read the detached boot's handshake (None = ready; str = the failure).

    Blocks until a newline-terminated line arrives or EOF. A hard crash
    (no ``failed`` line, just EOF) is reported with the launcher-log path
    so the operator knows where to look.
    """
    deadline = time.monotonic() + _DETACH_HANDSHAKE_TIMEOUT_SECONDS
    buffer = bytearray()
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        ready, _, _ = select.select([read_fd], [], [], min(remaining, 1.0))
        if not ready:
            continue
        chunk = os.read(read_fd, 4096)
        if not chunk:
            return "detached boot died before signalling readiness — check launcher.log in the data dir"
        buffer.extend(chunk)
        if b"\n" in buffer:
            line = bytes(buffer).split(b"\n", 1)[0].decode(errors="replace")
            return _parse_detached_handshake_line(line)
    return f"detached boot did not signal readiness within {_DETACH_HANDSHAKE_TIMEOUT_SECONDS:.0f}s — it may still be booting (initdb is slow on first boot) or stalled; check launcher.log in the data dir"


def _redirect_stdio(log_path: Path) -> None:  # pragma: no cover - needs a real tty teardown
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(log_fd, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    if log_fd > 2:
        os.close(log_fd)


def _shutdown_supervisor_after_boot_error(supervisor: Any) -> None:
    """Tear down a built supervisor without masking the original boot error."""
    try:
        supervisor.shutdown()
    except (OSError, RuntimeError):
        _log.exception("supervisor.shutdown_failed during boot error handling")


def _running_release_version_dir() -> str | None:
    """The ``versions/<version>`` directory name this module is executing from.

    Returns ``None`` for a dev checkout or wheel install (no ``versions``
    segment in the module's path).
    """
    resolved = Path(__file__).resolve()
    for parent in resolved.parents:
        if parent.name == "versions":
            return resolved.relative_to(parent).parts[0]
    return None


def _upgrade_marker_install_root(marker: dict[str, Any]) -> Path:
    """The install root that owns the interrupted upgrade recorded in *marker*.

    Prefer the root recorded by the upgrade in the marker (the data dir's own
    install root), then the root of the running bundle (this module resolves
    under ``<root>/versions/<version>/...``), and only then the default-root
    contract.
    """
    recorded = marker.get("install_root")
    if isinstance(recorded, str) and recorded:
        return Path(recorded)
    resolved = Path(__file__).resolve()
    for parent in resolved.parents:
        if parent.name == "versions":
            return parent.parent
    from farna.launcher.upgrade import default_install_root

    return default_install_root()


def _load_upgrade_marker(marker_path: Path) -> dict[str, Any] | None:
    """Read the upgrade marker, or ``None`` when no marker file exists."""
    from farna.launcher.supervisor import read_upgrade_marker

    marker = read_upgrade_marker(marker_path)
    if not isinstance(marker, dict):
        if marker_path.is_file():
            raise BootError(f"upgrade recovery marker {marker_path} is unreadable or not a JSON object; refusing native start")
        return None
    return marker


def _validated_upgrade_marker(marker: dict[str, Any], marker_path: Path) -> tuple[str, bool, Any]:
    """Validate the marker state and fallback flag, returning them plus previous_version."""
    from farna.launcher.upgrade import (
        UPGRADE_MARKER_ACKNOWLEDGED,
        UPGRADE_MARKER_COMMITTED,
        UPGRADE_MARKER_FALLBACK,
        UPGRADE_MARKER_INTENT,
    )

    known_states = {UPGRADE_MARKER_INTENT, UPGRADE_MARKER_COMMITTED, UPGRADE_MARKER_FALLBACK, UPGRADE_MARKER_ACKNOWLEDGED}
    state = marker.get("state")
    if not isinstance(state, str) or state not in known_states:
        raise BootError(f"upgrade recovery marker {marker_path} has invalid state {state!r}; refusing start. Repair or remove the corrupt marker after review.")
    fallback_used = marker.get("fallback_used", False)
    if not isinstance(fallback_used, bool):
        raise BootError(f"upgrade recovery marker {marker_path} has non-boolean fallback_used {fallback_used!r}; refusing native start")
    return state, fallback_used, marker.get("previous_version")


def _refuse_orchestrated_upgrade_start(state: str, marker_path: Path) -> None:
    if os.environ.get("FARNA_CONTROL_ORCHESTRATOR", "").lower() in {"1", "true", "yes"}:
        raise BootError(f"upgrade recovery state is {state!r} in {marker_path}; refusing orchestrated start. The orchestrator owns rollback; the product will not restore or roll back automatically.")


def _refuse_replayed_upgrade_fallback(state: str, fallback_used: bool, marker_path: Path) -> None:
    from farna.launcher.upgrade import UPGRADE_MARKER_FALLBACK

    if state == UPGRADE_MARKER_FALLBACK or fallback_used is True:
        raise BootError(f"upgrade recovery state is {state!r} in {marker_path}; refusing native start. A previous release already ran once; acknowledge the failed upgrade before retrying.")


def _previous_release_ships_upgrade_gate(previous_link: Path) -> bool:
    """Whether a release dir ships the marker gate and the acknowledgement CLI.

    The one-shot fallback contract is only enforceable when the release that
    ``current`` would point at ships the boot gate (which consumes the one-shot
    token) AND its CLI exposes ``acknowledge-upgrade-failure``. A release that
    predates FAR-3453 has neither, so swapping ``current`` to it would bypass
    the gate and strand the acknowledgement command the refusal names.
    """
    from farna.launcher.upgrade import UPGRADE_MARKER_GATE_CAPABILITY

    source_root = previous_link / "backend" / "src" / "farna"
    try:
        upgrade_source = (source_root / "launcher" / "upgrade.py").read_text(encoding="utf-8")
        entry_source = (source_root / "launcher" / "entry.py").read_text(encoding="utf-8")
        cli_source = (source_root / "cli" / "main.py").read_text(encoding="utf-8")
    except OSError:
        return False
    return UPGRADE_MARKER_GATE_CAPABILITY in upgrade_source and "_assert_upgrade_marker_allows_start" in entry_source and "acknowledge-upgrade-failure" in cli_source


def _refuse_unenforceable_previous_release(
    previous_version: str,
    previous_link: Path,
    marker: dict[str, Any],
    marker_path: Path,
) -> BootError:
    """Fail closed rather than fall back to a release that cannot enforce the gate."""
    snapshot = marker.get("pre_upgrade_snapshot")
    snapshot_hint = f" The pre-upgrade snapshot is at {snapshot}." if isinstance(snapshot, str) and snapshot else ""
    return BootError(
        f"upgrade recovery marker {marker_path} requires a fallback to release {previous_version!r}, but {previous_link} "
        "predates the upgrade-marker gate: it cannot enforce the one-shot refusal or provide `acknowledge-upgrade-failure`, "
        "so swapping `current` to it would bypass the gate and strand the acknowledgement. Refusing native start without "
        "changing `current`, so this release's CLI remains active."
        f"{snapshot_hint} Review the failed upgrade, then run `farna-control acknowledge-upgrade-failure` and retry "
        "`farna-control start`."
    )


def _validated_previous_version(previous_version: Any, marker_path: Path) -> str:
    """The marker's previous release, validated as one safe path segment."""
    if not isinstance(previous_version, str) or not previous_version:
        raise BootError(f"upgrade recovery marker {marker_path} has no previous release; refusing native start")
    from farna.launcher.upgrade import UpgradeError, _validate_version_segment

    try:
        _validate_version_segment(previous_version)
    except UpgradeError as exc:
        raise BootError(f"upgrade recovery marker {marker_path} names invalid previous release {previous_version!r}; refusing native start") from exc
    return previous_version


def _is_running_previous_release(previous_version: Any) -> bool:
    """Whether this process is executing the marker's previous release."""
    return isinstance(previous_version, str) and bool(previous_version) and _running_release_version_dir() == previous_version


def _is_in_flight_upgrade_boot(marker: dict[str, Any], state: str, fallback_used: bool) -> bool:
    """Whether this process is the upgrade flow's own target-release boot.

    Only an ``intent`` marker whose ``target_version`` is the release this
    process runs from qualifies; the explicit flag alone cannot bypass the
    gate for a different release or marker state.
    """
    from farna.launcher.upgrade import UPGRADE_MARKER_INTENT

    if state != UPGRADE_MARKER_INTENT or fallback_used:
        return False
    target_version = marker.get("target_version")
    return isinstance(target_version, str) and target_version == _running_release_version_dir()


def _allow_running_previous_release_start(
    *,
    data_dir: Path,
    marker: dict[str, Any],
    marker_path: Path,
    state: str,
    fallback_used: bool,
    recover: bool,
) -> bool:
    """Whether the previous release itself may start without another fallback."""
    from farna.launcher.upgrade import (
        UPGRADE_MARKER_FALLBACK,
        UPGRADE_MARKER_INTENT,
        update_upgrade_marker,
    )

    if state == UPGRADE_MARKER_INTENT and not fallback_used:
        # Pre-swap crash: `current` still points at the previous release.
        return True
    if state != UPGRADE_MARKER_FALLBACK or not fallback_used:
        return False
    consumed = marker.get("fallback_boot_consumed", False)
    if not isinstance(consumed, bool):
        raise BootError(f"upgrade recovery marker {marker_path} has non-boolean fallback_boot_consumed {consumed!r}; refusing native start")
    if consumed:
        return False
    # The one fallback boot is allowed exactly once: the real start consumes
    # the token so a later start refuses until acknowledged.
    if recover:
        update_upgrade_marker(
            data_dir,
            state=UPGRADE_MARKER_FALLBACK,
            fallback_used=True,
            fallback_boot_consumed=True,
        )
    return True


def _validated_previous_release_link(
    marker: dict[str, Any],
    marker_path: Path,
    previous_version: Any,
    install_root: Path | None,
) -> tuple[str, Path, Path]:
    """Validate the marker's previous release and locate its release directory."""
    validated_version = _validated_previous_version(previous_version, marker_path)
    resolved_root = install_root if install_root is not None else _upgrade_marker_install_root(marker)
    previous_link = resolved_root / "versions" / validated_version
    if not previous_link.is_dir():
        raise BootError(f"upgrade recovery marker names missing previous release {validated_version!r}; refusing native start")
    if not _previous_release_ships_upgrade_gate(previous_link):
        raise _refuse_unenforceable_previous_release(validated_version, previous_link, marker, marker_path)
    return validated_version, previous_link, resolved_root


def _perform_upgrade_fallback(
    *,
    data_dir: Path,
    resolved_root: Path,
    previous_version: str,
    previous_link: Path,
    marker_path: Path,
) -> Path:
    """Swap ``current`` to the previous release and record the one-shot fallback."""
    from farna.launcher.upgrade import UPGRADE_MARKER_FALLBACK, atomic_symlink_swap, update_upgrade_marker

    launcher = previous_link / "launcher"
    if not launcher.is_file():
        raise BootError(f"upgrade recovery marker names previous release {previous_version!r} with no launcher at {launcher}; refusing native start")
    atomic_symlink_swap(resolved_root / "current", f"versions/{previous_version}")
    update_upgrade_marker(
        data_dir,
        state=UPGRADE_MARKER_FALLBACK,
        fallback_used=True,
        fallback_boot_consumed=False,
    )
    from farna.util import sanitise_log_value

    _log.error(
        "launcher.upgrade_fallback_once previous_version=%s marker=%s",
        sanitise_log_value(previous_version),
        sanitise_log_value(marker_path),
    )
    return launcher


def _assert_schema_pin_allows_start(data_dir: Path) -> None:
    from farna.db import alignment
    from farna.launcher import restore
    from farna.util import sanitise_log_value

    try:
        pin = restore.load_schema_pin(data_dir)
    except restore.SchemaPinError as exc:
        _log.exception("entry.schema_pin_refused state=corrupt data_dir=%s", data_dir)
        raise SchemaPinRefusedError(
            f"Refusing to start: the post-restore schema pin at {restore.schema_pin_path(data_dir)} is unreadable "
            f"({exc}), so this boot cannot prove it would not migrate above the restored schema. Review the record, "
            f"then clear it with the explicit forward upgrade `{alignment.FORWARD_UPGRADE_COMMAND}`."
        ) from exc
    if pin is None:
        return
    try:
        report = alignment.evaluate_schema_pin(pin["pinned_revision"])
    except alignment.AlignmentCheckError as exc:
        _log.exception(
            "entry.schema_pin_refused state=%s pinned_revision=%s data_dir=%s",
            sanitise_log_value(pin["state"]),
            sanitise_log_value(pin["pinned_revision"]),
            data_dir,
        )
        raise SchemaPinRefusedError(
            f"Refusing to start: the post-restore schema pin (state={pin['state']}, revision {pin['pinned_revision']}) "
            f"cannot be checked against this release's migration tree ({exc}), so this boot cannot prove it would not "
            f"migrate above the pin. Run the explicit forward upgrade `{alignment.FORWARD_UPGRADE_COMMAND}` to clear the "
            "pin and migrate, or restore a matching snapshot."
        ) from exc
    if report.state != alignment.STATE_PIN_REFUSED:
        return
    _log.error(
        "entry.schema_pin_refused state=%s pinned_revision=%s release_head=%s data_dir=%s",
        sanitise_log_value(pin["state"]),
        sanitise_log_value(pin["pinned_revision"]),
        sanitise_log_value(report.release_head),
        data_dir,
    )
    pin_path = restore.schema_pin_path(data_dir)
    raise SchemaPinRefusedError(f"{report.message} Pin record: {pin_path} (state={pin['state']}, restored from {pin['backup_dir']}).")


def _assert_upgrade_marker_allows_start(data_dir: Path, *, recover: bool = True, install_root: Path | None = None, upgrade_boot: bool = False) -> Path | None:
    """Refuse or recover an interrupted upgrade before spawning children.

    ``recover=False`` is the read-only pre-start check (systemd ExecStartPre):
    it validates that a native start could proceed and never mutates the
    ``current`` symlink or the marker, so the real start performs the one-shot
    fallback exactly once. ``upgrade_boot`` marks the upgrade flow's own
    health-gated boot of the target release, which passes the gate while the
    marker is ``intent`` for that release.

    Returns the previous release's launcher path when the caller must re-exec
    it for the one-shot fallback boot; returns ``None`` when start may proceed
    in this process (no marker, committed/acknowledged, already the previous
    release's fallback boot, the in-flight upgrade boot, or the read-only
    pre-start check).
    """
    from farna.launcher.upgrade import (
        UPGRADE_MARKER_COMMITTED,
        UPGRADE_MARKER_FILENAME,
        _upgrade_marker_recovery_resolved,
    )

    marker_path = data_dir / UPGRADE_MARKER_FILENAME
    marker = _load_upgrade_marker(marker_path)
    if marker is None:
        return None
    if "state" not in marker and "fallback_used" not in marker:
        return None
    state, fallback_used, previous_version = _validated_upgrade_marker(marker, marker_path)
    if _upgrade_marker_recovery_resolved(state, fallback_used):
        return None
    if state == UPGRADE_MARKER_COMMITTED:
        # Cleanly committed markers resolved above, so this is the inconsistent
        # committed + fallback_used=True combination: fail closed here too, not
        # only in the upgrade guard.
        raise BootError(f"upgrade recovery marker {marker_path} is inconsistent: state 'committed' with fallback_used=True; refusing native start. A fallback boot is not a committed upgrade. Review the failed upgrade and run `farna-control acknowledge-upgrade-failure` before retrying.")
    if upgrade_boot and _is_in_flight_upgrade_boot(marker, state, fallback_used):
        return None
    _refuse_orchestrated_upgrade_start(state, marker_path)
    if _is_running_previous_release(previous_version) and _allow_running_previous_release_start(
        data_dir=data_dir,
        marker=marker,
        marker_path=marker_path,
        state=state,
        fallback_used=fallback_used,
        recover=recover,
    ):
        return None
    _refuse_replayed_upgrade_fallback(state, fallback_used, marker_path)
    validated_version, previous_link, resolved_root = _validated_previous_release_link(marker, marker_path, previous_version, install_root)
    if not recover:
        return None
    return _perform_upgrade_fallback(
        data_dir=data_dir,
        resolved_root=resolved_root,
        previous_version=validated_version,
        previous_link=previous_link,
        marker_path=marker_path,
    )


def _reexec_previous_release(
    launcher: Path,
    *,
    data_dir: Path,
    detach: bool,
    bin_dir: Path | None,
    clear_degraded: bool,
) -> None:
    """Replace this process with the previous release's own launcher."""
    argv = [str(launcher), "start", "--data-dir", str(data_dir)]
    if detach:
        argv.append("--detach")
    if clear_degraded:
        argv.append("--clear-degraded")
    if bin_dir is not None:
        argv.extend(["--bin-dir", str(bin_dir)])
    _log.error("launcher.upgrade_fallback_reexec launcher=%s", launcher)
    os.execv(str(launcher), argv)  # noqa: S606 - re-exec the previous release's launcher


def _assert_not_degraded(data_dir: Path, degraded_path: Path, clear_degraded: bool) -> None:
    """Terminal-degraded gate (FAR-674): clear on request, else refuse to start.

    The resume path clears the record first; a present record refuses the
    normal start with its persisted reason and the resume instructions.
    """
    from farna.launcher.supervisor import clear_degraded_record, read_degraded_record

    if clear_degraded:
        clear_degraded_record(degraded_path)
        _log.info("entry.degraded_state_cleared path=%s", degraded_path)
    degraded_record = read_degraded_record(degraded_path)
    if degraded_record is not None:
        raise BootError(_degraded_refusal_message(degraded_record, degraded_path, data_dir))


def _serve_until_shutdown(
    supervisor: Any,
    run_state: _RunState,
    launcher_state: Any,
    *,
    serve: Callable[[str, int, threading.Event], None] | None,
    ready_fd: int | None,
    degraded_path: Path,
    data_dir: Path,
    ready_callback: Callable[[], None] | None = None,
) -> int:
    """Serve until signalled, then return the clean/degraded exit code.

    A terminal-degraded outcome (the supervisor tripped, or its monitor thread
    died unexpectedly) returns ``DEGRADED_EXIT_CODE`` after the ordered
    teardown.

    The readiness handshake (``ready_fd``) is signalled by the SERVE PHASE, not
    here (FAR-2850). ``ready`` must mean "the stack is usable" -- migrations at
    head and the ``farna_control_app`` role bootstrapped -- which only the API
    lifespan does (see ``_serve_api``). Writing it before ``_serve_api`` runs
    reported ready about 15s before the role existed, so a seed issued straight
    afterwards failed with 28P01. The ``serve`` stub seam has no lifespan, so it
    completes its own handshake here (and ``ready_fd`` is ``None`` on every
    foreground path, so this only matters when a test drives the handshake
    directly).
    """
    from farna.launcher import policy

    if run_state.shutdown_requested.is_set():
        supervisor.shutdown()
        return 0
    if serve is not None:
        if ready_fd is not None:
            with contextlib.suppress(OSError):
                os.write(ready_fd, b"ready\n")
        serve(POSTGRES_HOST, launcher_state.api_port, run_state.serve_stop)
    elif ready_callback is not None:
        _serve_api(
            POSTGRES_HOST,
            launcher_state.api_port,
            run_state.serve_stop,
            run_state.force_exit,
            ready_fd=ready_fd,
            ready_callback=ready_callback,
        )
    else:
        _serve_api(POSTGRES_HOST, launcher_state.api_port, run_state.serve_stop, run_state.force_exit, ready_fd=ready_fd)
    monitor_abnormal = not supervisor.monitor_thread_alive() and supervisor.degraded_reason is None and not run_state.shutdown_requested.is_set()
    supervisor.shutdown()
    if run_state.degraded.is_set() or supervisor.degraded_reason is not None or monitor_abnormal:
        reason = supervisor.degraded_reason or "a supervisor failure was detected"
        sys.stderr.write(_degraded_exit_message(reason, degraded_path, data_dir))
        sys.stderr.flush()
        return policy.DEGRADED_EXIT_CODE
    return 0


def _run_foreground(
    data_dir: Path,
    *,
    bin_dir: Path | None,
    clear_degraded: bool = False,
    serve: Callable[[str, int, threading.Event], None] | None,
    ready_fd: int | None = None,
) -> int:
    import time as time_module

    from farna.core.event_loop_policy import install_windows_selector_event_loop_policy

    # FAR-2346: install the Windows selector loop policy before any loop is
    # created (the uvicorn loop is created later in the serve function).
    install_windows_selector_event_loop_policy()

    from farna.launcher import initdb as initdb_module
    from farna.launcher import policy, secrets_file
    from farna.launcher import state as state_module
    from farna.launcher.supervisor import (
        DEGRADED_FILENAME,
        UPGRADE_MARKER_FILENAME,
        DataDirLock,
        LauncherError,
        Supervisor,
        knobs_from_env,
        reconcile_orphans,
    )

    run_state = _RunState()
    run_state.install_signal_handlers()
    data_dir.mkdir(parents=True, exist_ok=True)
    effective_bin_dir = resolve_bin_dir(bin_dir)
    degraded_path = data_dir / DEGRADED_FILENAME

    lock = DataDirLock(data_dir, mode="serve")
    lock.acquire()
    supervisor: Supervisor | None = None
    try:
        try:
            _assert_not_degraded(data_dir, degraded_path, clear_degraded)
            env_safety.assert_no_ambient_service_urls(data_dir)
            _verify_bundled_binaries(effective_bin_dir)
            # A restore whose CLI process died after the replay commit is
            # finished here, BEFORE any launcher state is loaded or created, so
            # the boot runs on the completed restore (a mixed-key database
            # never serves).
            _complete_pending_restore_before_boot(data_dir, effective_bin_dir)
            _assert_schema_pin_allows_start(data_dir)
            secrets = secrets_file.load_or_create(data_dir / SECRETS_FILENAME)
            launcher_state = _load_or_init_state(data_dir, secrets, state_module)
            # FAR-3070: establish the Docker endpoint BEFORE the API serves and
            # BEFORE the SAQ children spawn, so the in-process API (status probe
            # + provider hub) and every child inherit ONE resolved endpoint.
            _establish_docker_endpoint()
            pgdata = data_dir / PGDATA_DIRNAME
            reconcile_orphans(pgdata)
            if not (pgdata / PG_VERSION_FILE).exists():
                initdb_module.bootstrap_pgdata(pgdata, password=secrets.postgres_password, bin_dir=effective_bin_dir)

            knobs = knobs_from_env()
            supervisor = Supervisor(
                knobs,
                runtime_path=data_dir / "runtime.json",
                on_degraded=_degraded_callback(run_state),
                degraded_path=degraded_path,
                degraded_context=_upgrade_context_provider(data_dir / UPGRADE_MARKER_FILENAME, time_module.time, policy.UPGRADE_DEGRADED_WINDOW_SECONDS),
            )
            run_state.bind_supervisor(supervisor)
            composed = _compose_and_pin_config(data_dir, launcher_state, secrets)
            supervisor.add(_postgres_child(launcher_state, pgdata, effective_bin_dir, knobs))
            supervisor.add(_redis_child(launcher_state, secrets, effective_bin_dir, data_dir))
            supervisor.start(start_monitor=False)

            _await_health(
                {
                    "postgres": _pg_isready_probe(effective_bin_dir, launcher_state.postgres_port),
                    "redis": _redis_ping_probe(effective_bin_dir, launcher_state.redis_port, secrets.redis_password),
                },
                timeout=knobs.health_check_timeout,
                interval=knobs.health_check_interval,
                stop=run_state.shutdown_requested,
            )
            _ensure_app_database(launcher_state, secrets)
            _prepare_database_env(composed)
            _report_database_alignment()
            settings = _build_settings()
            _add_saq_children(supervisor, settings, composed)
            mediated_report = _ensure_runner_workspace_network()
            _add_egress_mediator_child(supervisor, composed, launcher_state, mediated_report)
            supervisor.start_monitor()
            # Foreground: announce the URL once the API lifespan reports ready.
            # Detached: the grandchild's stdout is the launcher log, so the
            # waiting parent prints instead (see ``_start_detached``).
            ready_callback = (lambda: _announce_url(data_dir)) if ready_fd is None else None
            return _serve_until_shutdown(
                supervisor,
                run_state,
                launcher_state,
                serve=serve,
                ready_fd=ready_fd,
                degraded_path=degraded_path,
                data_dir=data_dir,
                ready_callback=ready_callback,
            )
        except (BootError, LauncherError, env_safety.AmbientEnvironmentError):
            raise
        except Exception as exc:
            # Boot failures must reach the operator as actionable text, not
            # raw tracebacks (missing binaries, bind errors, driver errors).
            raise BootError(_boot_failure_message(exc, effective_bin_dir)) from exc
        except BaseException:
            # The ORIGINAL boot error must never be masked by a teardown
            # failure, and the remaining children must still be torn down.
            if supervisor is not None:
                _shutdown_supervisor_after_boot_error(supervisor)
            raise
    finally:
        lock.release()


def _boot_failure_message(exc: Exception, bin_dir: Path) -> str:
    """Actionable boot-failure text (the CLI surfaces it verbatim)."""
    text = str(exc) or repr(exc)
    if isinstance(exc, FileNotFoundError):
        return f"{text} (bundled binaries not found at {bin_dir} - install the bundled runtime or pass --bin-dir)"
    return text


def _complete_pending_restore_before_boot(data_dir: Path, bin_dir: Path) -> bool:
    """Complete a data-dir restore the CLI committed but did not finish.

    The producer is ``farna-control restore``: it writes a restore marker
    before the replay commit and updates it after every post-commit step. A
    crash between two steps leaves the marker pending; the next ``start``
    finishes the remaining steps in protocol order (checkpoint re-insertion,
    credential re-encryption, posture re-run, data-directory adoption) instead
    of refusing, and a replay that never committed is discarded (the database
    is unchanged). Called BEFORE any launcher state is loaded or created so the
    whole boot sees the adopted data dir.

    The marker read is the light ``farna.launcher.restore`` import; the heavy
    restore implementation (psycopg, click) loads only when a marker says work
    is pending, so a normal boot imports neither.
    """
    from farna.launcher.restore import restore_is_pending

    if not restore_is_pending(data_dir):
        return False
    from farna.cli.backup import complete_pending_restore

    completed = complete_pending_restore(data_dir, bin_dir=bin_dir)
    if completed:
        _log.info("launcher.pending_restore_completed path=%s", data_dir)
    return completed


def _verify_bundled_binaries(bin_dir: Path) -> None:
    """Fail the boot fast — with a --bin-dir hint — when binaries are missing.

    Every bundled runtime the launcher will need (PostgreSQL, plus
    redis-server/redis-cli on POSIX or GarnetServer on Windows) must exist in
    *bin_dir*. Verifying up front turns a mid-boot FileNotFoundError into one
    actionable message naming the directory to fix.
    """
    from farna.launcher.initdb import _binary
    from farna.launcher.platform import is_windows

    required = WINDOWS_REQUIRED_BUNDLED_BINARIES if is_windows() else POSIX_REQUIRED_BUNDLED_BINARIES
    missing = [name for name in required if not Path(_binary(bin_dir, name)).exists()]
    if missing:
        raise BootError(f"bundled binaries not found at {bin_dir} (missing: {', '.join(missing)}) - install the bundled runtime or pass --bin-dir")


def _degraded_callback(run_state: _RunState) -> Callable[[str], None]:
    def _on_degraded(_reason: str) -> None:
        run_state.degraded.set()
        run_state.serve_stop.set()

    return _on_degraded


def _establish_docker_endpoint() -> None:
    """Establish ``FARNA_CONTROL_DOCKER_HOST`` at boot from a LOCAL engine (FAR-3070).

    A native install owns its local Docker engine, and the Bundled Runner is
    part of what the operator installed. Without this step the status probe
    resolved the local socket (so the Runners page read healthy) while
    ``build_hub`` still required an explicit env endpoint and never registered
    ``runner_docker`` — the fresh-install dispatch failure
    ``SandboxDispatchUnboundError``. Resolving ONCE here and exporting the
    result to the process environment makes the API (in-process) and every SAQ
    child read the same endpoint the hub gates on.

    CONSENT: this is an operator-level opt-in, not a silent capability grant.
    The provider's env gate is unchanged — a runtime process with no endpoint
    still never registers Docker — and the launcher only ever establishes a
    LOCAL endpoint (unix socket, loopback TCP, Windows named pipe, or a local
    Docker context). Those use the operator's own engine on this machine and
    cross no privilege or network boundary. A REMOTE endpoint, or a remote
    Docker context, is deliberately left unset so it still requires explicit
    ``FARNA_CONTROL_DOCKER_HOST`` configuration and FAR-1038 TLS; the reason
    (with remediation) is logged here. Never raises: a missing or unusable
    engine must not stop the launcher booting Postgres, Redis and the API.
    """
    from farna.core.runtime_provider.docker_endpoint import establish_local_docker_endpoint

    result = establish_local_docker_endpoint()
    try:
        if result.changed:
            sys.stderr.write(f"launcher: Bundled Runner using {result.detail} (FARNA_CONTROL_DOCKER_HOST)\n")
        elif result.unusable_reason is not None:
            sys.stderr.write(f"launcher: Bundled Runner Docker endpoint unavailable: {result.unusable_reason}\n")
        sys.stderr.flush()
    except OSError:  # best-effort diagnostics: never fail a boot on a broken stderr
        _log.debug("entry.docker_endpoint_announce_failed", exc_info=True)


def _ensure_runner_workspace_network() -> WorkspaceNetworkReport:
    from farna.core.bundled_runner.workspace_network import (
        ensure_mediated_network_at_boot,
        ensure_workspace_network_at_boot,
    )

    ensure_workspace_network_at_boot()
    return ensure_mediated_network_at_boot()


_MEDIATOR_ENV_SYSTEM_KEYS = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "PATHEXT",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONIOENCODING",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)


def _host_can_bind_mediator_gateway(gateway: str) -> bool:
    import socket

    try:
        family = socket.AF_INET6 if ":" in gateway else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            listener.bind((gateway, 0))
    except OSError:
        return False
    return True


def _add_egress_mediator_child(
    supervisor: Any,
    composed: dict[str, str],
    launcher_state: Any,
    mediated_report: WorkspaceNetworkReport | None,
) -> None:
    from farna.core.egress_broker import EGRESS_BROKER_URL_DOCKER_ENV, EGRESS_BROKER_URL_ENV, EGRESS_TOKEN_KEY_ENV, EGRESS_TOKEN_KEY_OLD_ENV, derive_egress_token_key
    from farna.core.egress_mediation import (
        EGRESS_MEDIATOR_PROBE_URL_ENV,
        EGRESS_MEDIATOR_URL_ENV,
        EgressMediationMisconfiguredError,
        EgressMediationMode,
        egress_mediation_mode,
    )
    from farna.core.egress_mediator import (
        EGRESS_BROKER_CONNECT_HOST_ENV,
        EGRESS_MEDIATOR_LISTEN_HOST_ENV,
        LISTEN_PORT,
    )
    from farna.launcher.supervisor import ChildSpec

    if mediated_report is None:
        return
    try:
        if egress_mediation_mode() is EgressMediationMode.UNMEDIATED:
            return
    except EgressMediationMisconfiguredError:
        _log.exception("entry.egress_mediator_config_invalid")
        return
    gateway = str(getattr(mediated_report, "gateway", "") or "").strip()
    api_port = getattr(launcher_state, "api_port", 0)
    if not getattr(mediated_report, "available", False) or not gateway or not isinstance(api_port, int) or api_port <= 0:
        _log.error(
            "entry.egress_mediator_unavailable gateway=%s api_port=%s detail=%s",
            gateway,
            api_port,
            getattr(mediated_report, "detail", ""),
        )
        return
    if not _host_can_bind_mediator_gateway(gateway):
        _log.error(
            "entry.egress_mediator_gateway_not_local gateway=%s - the Docker bridge gateway is not bindable on this host; run the mediator as a container attached to the mediated network or use a Docker engine whose bridge gateway is host-local",
            gateway,
        )
        return
    broker_url = f"http://host.docker.internal:{api_port}"  # NOSONAR S5332 - loopback host gateway to the local broker inside the mediated egress path
    gateway_host = f"[{gateway}]" if ":" in gateway else gateway
    mediator_url = f"http://{gateway_host}:{LISTEN_PORT}"  # NOSONAR S5332 - plain HTTP mediator on the internal host-local Docker bridge gateway
    os.environ[EGRESS_BROKER_URL_DOCKER_ENV] = broker_url
    os.environ[EGRESS_MEDIATOR_URL_ENV] = mediator_url
    os.environ[EGRESS_MEDIATOR_PROBE_URL_ENV] = mediator_url

    def _env_builder(base: dict[str, str]) -> dict[str, str]:
        env = {key: value for key, value in base.items() if key.upper() in _MEDIATOR_ENV_SYSTEM_KEYS}
        for source, target in (("FERNET_KEY", EGRESS_TOKEN_KEY_ENV), ("FERNET_KEY_OLD", EGRESS_TOKEN_KEY_OLD_ENV)):
            if composed.get(source):
                env[target] = derive_egress_token_key(composed[source])
        env[EGRESS_BROKER_URL_ENV] = broker_url
        env[EGRESS_BROKER_CONNECT_HOST_ENV] = "127.0.0.1"
        env[EGRESS_MEDIATOR_LISTEN_HOST_ENV] = gateway
        return env

    supervisor.add(
        ChildSpec(
            name="egress-mediator",
            argv_builder=lambda: [sys.executable, "-B", "-m", "farna.core.egress_mediator"],
            env_builder=_env_builder,
            shutdown_priority=0,
        )
    )


# ---------------------------------------------------------------------------
# Terminal-degraded messaging + post-upgrade context (FAR-674)
# ---------------------------------------------------------------------------


def _degraded_exit_message(reason: str, degraded_path: Path, data_dir: Path) -> str:
    """The terminal-degraded stderr text (actionable, names the resume path)."""
    from farna.launcher.supervisor import read_degraded_record

    lines = [
        f"launcher degraded: {reason}",
        "This is a TERMINAL degraded state: the launcher exited without restarting its stack.",
        f"Inspect launcher.log in {data_dir} and the persisted crash backtraces in",
        f"{degraded_path}; run `farna-control doctor` for a per-check diagnosis and `farna-control status`",
        "for the component table.",
        "After fixing the cause, resume with `farna-control start --clear-degraded`.",
    ]
    guidance = _post_upgrade_guidance(read_degraded_record(degraded_path))
    if guidance:
        lines.append(guidance)
    return "\n".join(lines) + "\n"


def _degraded_refusal_message(record: dict[str, Any], degraded_path: Path, data_dir: Path) -> str:
    """Why a normal start refuses while terminal-degraded, plus the resume path."""
    import time as time_module

    reason = record.get("reason", "unknown")
    lines = [
        "Refusing to start: the launcher is in a TERMINAL DEGRADED state (a crash-cap trip",
        f"was persisted for this data dir). Reason: {reason}",
    ]
    degraded_at = record.get("degraded_at")
    if isinstance(degraded_at, (int, float)) and not isinstance(degraded_at, bool):
        stamp = time_module.strftime("%Y-%m-%dT%H:%M:%SZ", time_module.gmtime(float(degraded_at)))
        lines.append(f"Degraded at: {stamp}")
    lines.extend(
        [
            f"The last crash backtraces are persisted in {degraded_path}; the launcher log",
            f"is {data_dir / 'launcher.log'}.",
            "Inspect the cause (`farna-control doctor`, `farna-control status`), fix it, then resume with",
            "`farna-control start --clear-degraded` (or `farna-control clear-degraded`).",
        ]
    )
    guidance = _post_upgrade_guidance(record)
    if guidance:
        lines.append(guidance)
    return "\n".join(lines)


def _post_upgrade_guidance(record: dict[str, Any] | None) -> str:
    """Post-upgrade refuse/restore guidance (detection only; FAR-675 lands later)."""
    if not isinstance(record, dict) or not record.get("post_upgrade"):
        return ""
    snapshot = record.get("pre_upgrade_snapshot")
    lines = [("This degraded state began within the upgrade watch window (an upgrade boot was recently recorded for this data dir).")]
    if isinstance(snapshot, str) and snapshot:
        lines.append(f"A pre-upgrade snapshot was recorded at {snapshot} — restore it manually with `farna-control restore {snapshot}` (see `farna-control restore --help`), or downgrade the binary to the pre-upgrade version.")
    else:
        lines.append("No pre-upgrade snapshot was recorded — restore from your external backups, or downgrade the binary to the pre-upgrade version.")
    lines.append("The full upgrade/rollback machinery is the upgrade epic (FAR-675).")
    return "\n".join(lines)


def _upgrade_context_provider(marker_path: Path, now: Callable[[], float], window_seconds: float) -> Callable[[], dict[str, Any]]:
    """Degrade-context provider: post-upgrade detection (read-only).

    Consumes the ``upgrade.json`` marker FAR-675's machinery writes. When a
    degrade occurs within *window_seconds* of the recorded upgrade boot the
    context marks it ``post_upgrade`` and carries the pre-upgrade snapshot
    path (if the marker recorded one) so the degrade message includes the
    refuse/restore guidance.
    """
    from farna.launcher.supervisor import read_upgrade_marker

    def _context() -> dict[str, Any]:
        marker = read_upgrade_marker(marker_path)
        if marker is None:
            return {}
        upgraded_at = marker.get("upgraded_at")
        if not isinstance(upgraded_at, (int, float)) or isinstance(upgraded_at, bool):
            return {}
        if now() - float(upgraded_at) > window_seconds:
            return {}
        context: dict[str, Any] = {"post_upgrade": True}
        snapshot = marker.get("pre_upgrade_snapshot")
        if isinstance(snapshot, str) and snapshot:
            context["pre_upgrade_snapshot"] = snapshot
        return context

    return _context


def _load_or_init_state(data_dir: Path, secrets: Any, state_module: Any) -> Any:
    """Load the persisted ports, or allocate them on first boot (FAR-3027).

    On a later boot the stored ports are reused, but another process (a
    developer's own Postgres/Redis/API listener) may have taken one since the
    first boot. The data-dir lock is already held here, so the bundled service
    cannot be the holder; :func:`state.reconcile_ports` re-picks any busy port,
    and the reconciled state is re-saved (HMAC-signed) so the app and every
    later boot read the new port. A concise ``sys.stderr`` line names the old
    and new ports — the LaunchAgent sends stderr to ``launcher.log``.
    """
    path = data_dir / state_module.STATE_FILENAME
    if path.exists():
        loaded = state_module.load_state(path, secrets.state_hmac_key)
        reconciled = state_module.reconcile_ports(loaded)
        if reconciled is not loaded:
            state_module.save_state(reconciled, path, secrets.state_hmac_key)
            changes = ", ".join(
                f"{name} {before}->{after}"
                for name, before, after in (
                    ("postgres", loaded.postgres_port, reconciled.postgres_port),
                    ("redis", loaded.redis_port, reconciled.redis_port),
                    ("api", loaded.api_port, reconciled.api_port),
                )
                if before != after
            )
            sys.stderr.write(f"launcher: stored port(s) were taken by another process; re-picked {changes}\n")
        return reconciled
    fresh = state_module.initial_state()
    state_module.save_state(fresh, path, secrets.state_hmac_key)
    return fresh


def _compose_and_pin_config(data_dir: Path, launcher_state: Any, secrets: Any) -> dict[str, str]:
    """Compose the launcher config, write it (0600) and pin it for Settings.

    Returns the composition WITH the runtime-key precedence applied (operator
    env > config.env > derived) — the exact values written to config.env.
    The SAQ children receive these through their environment, which outranks
    the pinned dotenv; returning the raw derivation instead handed the workers
    a different SECRET_KEY/FERNET_KEY from the API whenever install.sh had
    persisted its own keys (FAR-2581). The resolved product-analytics settings
    are additionally exported to ``os.environ`` (FAR-2747): the API's ON-switch
    consumer and the SAQ children read the process environment, not the dotenv.
    """
    from farna.launcher.config_source import compose_config, export_analytics_env, resolve_pinned_runtime_keys, write_pinned_env_file
    from farna.settings import pin_env_file, set_first_boot_guard

    config_path = write_pinned_env_file(data_dir, launcher_state, secrets)
    pin_env_file(str(config_path))
    set_first_boot_guard(env_safety.make_first_boot_guard(data_dir, env_file=config_path))
    composed = resolve_pinned_runtime_keys(compose_config(launcher_state, secrets), config_path)
    # The API (in-process) reads the ON switch from os.environ, and the SAQ
    # workers are separate processes that inherit this environment rather than
    # the pinned dotenv - so export the resolved analytics settings (FAR-2747).
    export_analytics_env(composed)
    return composed


def _prepare_database_env(composed: dict[str, str]) -> None:
    """Export the admin/system URLs the lifespan-equivalent boot steps read."""
    admin_url = composed.get("DATABASE_ADMIN_URL")
    if admin_url:
        os.environ["DATABASE_ADMIN_URL"] = admin_url
    system_url = composed.get("FARNA_CONTROL_SYSTEM_DATABASE_URL")
    if system_url:
        os.environ["FARNA_CONTROL_SYSTEM_DATABASE_URL"] = system_url


def _build_settings() -> Any:
    from farna.settings import get_settings

    return get_settings()


def _report_database_alignment() -> None:
    """ADR 072 startup alignment report: report release skew, never refuse.

    Runs BEFORE the API's lifespan migrations and before the SAQ children are
    registered, so the operator sees the database-vs-image release distance
    through the shared ``farna.db.alignment`` reporter. Readable skew (ahead or
    behind) is reported and the boot proceeds; a check that cannot run at all
    fails OPEN (logged): a transient database blip must not block a normal
    forward upgrade, and the lifespan migration runner reports the real fault.
    """
    from farna.db import alignment

    database_url = alignment.database_url_from_env()
    if database_url is None:
        _log.warning("entry.database_alignment_skipped reason=no_database_url")
        return
    try:
        alignment.ensure_release_aligned(database_url)
    except alignment.AlignmentCheckError as exc:
        _log.warning("entry.database_alignment_skipped error=%s", exc)


# The composed keys every SAQ child receives. SAQ_AUTH_USERNAME/PASSWORD are
# load-bearing for saq-system: it FAIL-CLOSES without them (FAR-2581); both
# children get them so the pair never diverges between the two workers.
_SAQ_CHILD_ENV_KEYS: tuple[str, ...] = (
    "DATABASE_URL",
    "DATABASE_ADMIN_URL",
    "REDIS_URL",
    "FARNA_CONTROL_SYSTEM_DATABASE_URL",
    "SECRET_KEY",
    "FERNET_KEY",
    "SAQ_AUTH_USERNAME",
    "SAQ_AUTH_PASSWORD",
    # A worker that lacks these resolves Community while the API reports Team.
    "FARNA_CONTROL_LICENSE_KEY",
    "FARNA_CONTROL_LICENSE_PUBLIC_KEY",
    "SAQ_WORKER_DB_POOL_SIZE",
)


def _head_check_engine(settings: Any) -> Any:
    """A PRIVATE, pool-less engine for one migration-head check (FAR-2581).

    The check runs on the supervisor thread under ``asyncio.run`` — a fresh
    event loop per call that is closed when the call returns. It must never
    borrow the API's process-global pooled engine: a pooled asyncpg connection
    is bound to the loop that opened it, so (a) every later check on a new
    loop drew a dead connection, ``db_is_at_migration_head`` fail-safed to
    False and the SAQ gate never opened when the FIRST check ran while
    migrations were still in flight ("Event loop is closed" in launcher.log,
    zero SAQ workers), and (b) the API's own loop could check out a
    connection owned by a closed loop. NullPool + dispose per check means no
    connection outlives its loop.
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from farna.db.url_utils import split_engine_sslmode

    engine_url, ssl_arg = split_engine_sslmode(settings.database_url)
    connect_args: dict[str, Any] = {"ssl": ssl_arg} if ssl_arg is not None else {}
    return create_async_engine(engine_url, poolclass=NullPool, connect_args=connect_args)


def _saq_runs_worker_count(settings: Any) -> int:
    raw_worker_count = getattr(settings, "saq_runs_worker_count", 2)
    try:
        runs_worker_count = int(raw_worker_count)
    except (TypeError, ValueError):
        runs_worker_count = 2
    return max(1, min(4, runs_worker_count))


def _saq_runs_worker_name(index: int) -> str:
    return "saq-runs" if index == 0 else f"saq-runs-{index + 1}"


def _saq_child_env(base: dict[str, str], composed: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    for key in _SAQ_CHILD_ENV_KEYS:
        if composed.get(key):
            env[key] = composed[key]
    if not env.get("SAQ_WORKER_DB_POOL_SIZE"):
        env["SAQ_WORKER_DB_POOL_SIZE"] = "20"
    return env


def _saq_runs_child_env(
    base: dict[str, str],
    *,
    composed: dict[str, str],
    runs_worker_count: int,
    index: int,
) -> dict[str, str]:
    env = _saq_child_env(base, composed)
    env["SAQ_RUNS_WORKER_COUNT"] = str(runs_worker_count)
    env["SAQ_RUNS_WORKER_INDEX"] = str(index)
    return env


def _saq_system_child_env(
    base: dict[str, str],
    *,
    composed: dict[str, str],
) -> dict[str, str]:
    env = _saq_child_env(base, composed)
    env.pop("SAQ_RUNS_WORKER_COUNT", None)
    env.pop("SAQ_RUNS_WORKER_INDEX", None)
    return env


def _add_saq_children(supervisor: Any, settings: Any, composed: dict[str, str]) -> None:
    """Register the SAQ workers; they spawn only at migration-head readiness.

    The head check is memoized ONLY on a True result: on a fresh install
    the first tick can evaluate False (migrations still running in the
    lifespan), and caching that would seal the gate shut forever — the API
    would serve with zero SAQ workers. A False answer is simply re-asked on
    the next tick, each time through a private pool-less engine (see
    :func:`_head_check_engine`).
    """
    from farna.db.health_checks import db_is_at_migration_head
    from farna.launcher.supervisor import ChildSpec

    head_cache: list[bool] = [False]

    async def _check_head() -> bool:
        engine = _head_check_engine(settings)
        try:
            return bool(await db_is_at_migration_head(engine))
        finally:
            dispose = getattr(engine, "dispose", None)
            if dispose is not None:
                await dispose()

    def _head_ready() -> bool:
        if not head_cache[0]:
            import asyncio

            head_cache[0] = asyncio.run(_check_head())
        return head_cache[0]

    runs_worker_count = _saq_runs_worker_count(settings)

    # The runs worker is launched through saq_supervised: `python -m saq` owns
    # its own __main__, so it is the only worker that cannot arm the kernel
    # parent-death guard at its entry (FAR-3115). The wrapper arms against the
    # declared shim parent (the shim sets SUPERVISED_PARENT_ENV for it) and then
    # execs the exact SAQ argv. The system worker arms itself and stays direct.
    from farna.core.saq_supervised import RUNS_SETTINGS_MODULE

    runs_argv = [sys.executable, "-B", "-m", "farna.core.saq_supervised", RUNS_SETTINGS_MODULE]
    system_argv = [sys.executable, "-B", "-m", "farna.core.saq_worker"]
    child_defs: list[tuple[str, list[str], Callable[[dict[str, str]], dict[str, str]]]] = [
        (
            _saq_runs_worker_name(index),
            runs_argv,
            partial(
                _saq_runs_child_env,
                composed=composed,
                runs_worker_count=runs_worker_count,
                index=index,
            ),
        )
        for index in range(runs_worker_count)
    ]
    child_defs.append(("saq-system", system_argv, partial(_saq_system_child_env, composed=composed)))

    for name, module_argv, env_builder in child_defs:

        def _build_argv(argv: list[str] = module_argv) -> list[str]:
            return list(argv)

        supervisor.add(
            ChildSpec(
                name=name,
                argv_builder=_build_argv,
                start_condition=_head_ready,
                env_builder=env_builder,
                shutdown_priority=0,
            )
        )


# ---------------------------------------------------------------------------
# Bundled-service children + probes
# ---------------------------------------------------------------------------


# The child environment allowlist for the bundled SERVICES: postgres and
# redis get PATH/HOME/locale/tmp plus nothing else — the operator's full
# environment (proxy vars, tool config, secrets) must not leak into the
# bundled daemons. Everything the services need is passed via argv/config.
#
# Windows needs more than the POSIX set: the bundled EDB PostgreSQL and the
# native .NET GarnetServer children require the Windows OS/.NET system
# variables. Without SystemRoot/USERPROFILE/APPDATA/LOCALAPPDATA/TEMP/TMP the
# .NET 10 crypto/profile initialisation fails ("The requested service provider
# could not be loaded or initialized"), and postgres.exe crash-loops without
# SystemRoot/SystemDrive/WINDIR. These are OS/system variables only — the
# operator's proxy vars, tool config and secrets stay excluded.
# Windows environment names are case-insensitive (Python's os.environ
# normalises them to uppercase, while direct callers may pass mixed case), so
# the Windows lookup matches names case-insensitively.
_BUNDLED_ENV_ALLOWLIST: tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")

_WINDOWS_BUNDLED_ENV_ALLOWLIST: tuple[str, ...] = (
    *_BUNDLED_ENV_ALLOWLIST,
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "PATHEXT",
    "COMSPEC",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "OS",
    "COMPUTERNAME",
    "USERNAME",
    "USERDOMAIN",
)


def _bundled_service_env(base: dict[str, str]) -> dict[str, str]:
    """Allowlisted environment for the bundled postgres/redis children."""
    from farna.launcher.platform import is_windows

    if not is_windows():
        return {name: base[name] for name in _BUNDLED_ENV_ALLOWLIST if name in base}
    upper_base = {name.upper(): value for name, value in base.items()}
    return {name: upper_base[name] for name in _WINDOWS_BUNDLED_ENV_ALLOWLIST if name in upper_base}


def _postgres_child(launcher_state: Any, pgdata: Path, bin_dir: Path, knobs: Any) -> Any:
    from farna.launcher.initdb import postgres_server_argv
    from farna.launcher.supervisor import ChildSpec

    return ChildSpec(
        name="postgres",
        argv_builder=lambda: postgres_server_argv(pgdata, POSTGRES_HOST, launcher_state.postgres_port, bin_dir),
        probe=_pg_isready_probe(bin_dir, launcher_state.postgres_port),
        env_builder=_bundled_service_env,
        shutdown_priority=1,
        teardown_signal=int(signal.SIGINT),
        shutdown_escalation_timeout=knobs.pg_fast_shutdown_timeout,
    )


def _redis_child(launcher_state: Any, secrets: Any, bin_dir: Path, data_dir: Path) -> Any:
    from farna.launcher.platform import is_windows
    from farna.launcher.supervisor import ChildSpec

    # POSIX launches the bundled redis-server with an absolute config path and
    # the launcher's cwd. Windows now launches the native GarnetServer (see
    # _garnet_server_argv), which takes an absolute path and needs no MSYS
    # workaround; the data-dir cwd override stays as a harmless safety net so
    # any file the process writes stays inside the data dir.
    return ChildSpec(
        name="redis",
        # The password lives in a per-boot 0600 config file, NEVER on the
        # argv (argv is world-readable via /proc/<pid>/cmdline).
        argv_builder=lambda: _redis_server_argv(bin_dir, launcher_state.redis_port, secrets.redis_password, data_dir),
        probe=_redis_ping_probe(bin_dir, launcher_state.redis_port, secrets.redis_password),
        env_builder=_bundled_service_env,
        cwd_builder=(lambda: data_dir) if is_windows() else None,
        shutdown_priority=2,
    )


def _redis_server_argv(bin_dir: Path, port: int, password: str, data_dir: Path) -> list[str]:
    """Build the bundled Redis-compatible server invocation.

    Windows launches the native ``GarnetServer`` with a Garnet config; POSIX
    launches ``redis-server`` with a Redis config file. Windows hands Garnet an
    absolute config path (no MSYS workaround needed); the Redis child on POSIX
    also keeps its absolute config path. The password lives in the per-boot
    0600 config file, NEVER on argv (argv is world-readable via
    ``/proc/<pid>/cmdline``). ``argv[0]`` is a native executable path
    everywhere - the OS loader needs it as one.
    """
    from farna.launcher.initdb import _binary
    from farna.launcher.platform import is_windows

    if is_windows():
        return _garnet_server_argv(bin_dir, port, password, data_dir)
    conf_path = _write_redis_conf(data_dir, port, password)
    return [
        _binary(bin_dir, "redis-server"),
        str(conf_path),
    ]


# Redis's working directory inside the data dir (``dir`` in the per-boot conf).
REDIS_DIR_NAME = "redis"
# Garnet's checkpoint directory inside the data dir. Garnet is pure in-memory
# with no persistence here (EnableAOF=false, no checkpoints requested), matching
# the Redis config's durability (``save ""`` / ``appendonly no``). The pinned
# Garnet rejects LogDir unless tiered storage is enabled (EnableStorageTier),
# which this bundle does not use, so only CheckpointDir is pinned under the data
# dir - that keeps any checkpoint/AOF path out of the process working directory.
GARNET_CHECKPOINT_DIR_NAME = "checkpoint"
GARNET_CONF_FILENAME = "garnet.conf"


def _redis_quote(value: str) -> str:
    """Quote one Redis config argument (spaces, e.g. macOS 'Application Support')."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_redis_conf(data_dir: Path, port: int, password: str) -> Path:
    """Write the per-boot 0600 Redis config (requirepass INSIDE the file).

    Redis reads ``requirepass`` from the config; passing it as ``--requirepass``
    instead would publish the password on the world-readable
    ``/proc/<pid>/cmdline``. The file is written atomically via the promoted
    exclusive-create writer and swept with the other SIGKILL debris.
    """
    import secrets as secrets_module

    from farna.db.bootstrap import _write_env_file

    # FAR-2581: pin Redis's working directory inside the data dir. Without a
    # ``dir`` directive Redis uses the launching process's cwd for any file it
    # writes, so `farna-control start` run from an unwritable/unreadable cwd
    # (another user's home, /) failed to boot the bundled Redis.
    # FAR-2323: on Windows the MSYS2 Valkey cannot open an absolute Windows
    # path (or '/c/...' rewrite) in ``dir`` either; its spawned cwd is the data
    # dir, so the relative REDIS_DIR_NAME resolves there. POSIX keeps the
    # absolute path unchanged.
    from farna.launcher.platform import is_windows
    from farna.launcher.supervisor import REDIS_CONF_PREFIX

    redis_dir = data_dir / REDIS_DIR_NAME
    redis_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_value = REDIS_DIR_NAME if is_windows() else str(redis_dir)
    content = "\n".join(
        [
            f"port {port}",
            f"bind {POSTGRES_HOST}",
            f"requirepass {password}",
            f"dir {_redis_quote(dir_value)}",
            'save ""',
            "appendonly no",
            "",
        ]
    )
    conf_path = data_dir / f"{REDIS_CONF_PREFIX}{secrets_module.token_hex(8)}"
    _write_env_file(str(conf_path), content)
    # 0600 is a no-op on Windows; the Redis config carries requirepass, so give
    # it the same owner-only, non-inherited DACL the other credential files get
    # See FAR-3123. Lazy import: entry imports only env_safety at module level.
    if is_windows():
        from farna.launcher import win_acl

        try:
            win_acl.harden_owner_only(conf_path)
        except win_acl.WindowsAclError:
            # Fail closed: never leave the freshly written redis config (which
            # carries requirepass) on disk with its inherited Windows ACL.
            with contextlib.suppress(OSError):
                conf_path.unlink(missing_ok=True)
            raise
    return conf_path


def _garnet_server_argv(bin_dir: Path, port: int, password: str, data_dir: Path) -> list[str]:
    """Build the Windows GarnetServer invocation.

    Garnet is a native Windows .NET server, so the config path is a plain
    absolute Windows path - no MSYS relative-path workaround is needed. The
    password stays in the config file, never on argv.
    """
    from farna.launcher.initdb import _binary

    conf_path = _write_garnet_conf(data_dir, port, password)
    return [
        _binary(bin_dir, "GarnetServer"),
        "--config-import-path",
        str(conf_path.resolve()),
        "--config-import-format",
        "GarnetConf",
    ]


def _write_garnet_conf(data_dir: Path, port: int, password: str) -> Path:
    """Write the per-boot 0600 Garnet JSON config (Password INSIDE the file).

    Garnet reads the JSON (GarnetConf) imported via ``--config-import-path``;
    the password is never passed on argv. Loopback binding, password auth,
    Lua scripting, a data-dir-confined checkpoint directory and the same
    no-persistence durability as the Redis config are pinned here. The file is
    written atomically via the exclusive-create writer and overwritten on every
    boot (it lives in the launcher data dir beside the other credential files).
    """
    import json

    from farna.db.bootstrap import _write_env_file

    checkpoint_dir = (data_dir / GARNET_CHECKPOINT_DIR_NAME).resolve()
    checkpoint_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    content = (
        json.dumps(
            {
                "Port": port,
                "Address": POSTGRES_HOST,
                "AuthenticationMode": "Password",
                "Password": password,
                "EnableLua": True,
                "EnableAOF": False,
                "CheckpointDir": str(checkpoint_dir),
            },
            indent=2,
        )
        + "\n"
    )
    conf_path = data_dir / GARNET_CONF_FILENAME
    _write_env_file(str(conf_path), content)
    # 0600 is a no-op on Windows; the Garnet config carries Password, so give
    # it the same owner-only, non-inherited DACL as the other credential files
    # (see FAR-3123). Fail closed: never leave the freshly written config on
    # disk with its inherited Windows ACL.
    from farna.launcher import win_acl

    try:
        win_acl.harden_owner_only(conf_path)
    except win_acl.WindowsAclError:
        with contextlib.suppress(OSError):
            conf_path.unlink(missing_ok=True)
        raise
    return conf_path


def _run_probe_command(argv: list[str], *, env: dict[str, str] | None = None, expect: str | None = None) -> bool | ProbeOutcome:
    """Run one probe binary (tri-state: healthy / unhealthy / UNAVAILABLE).

    A missing binary, an unexecutable path or a probe timeout means the
    probe TOOL could not answer — never that the child is down — so it maps
    to :attr:`ProbeOutcome.UNAVAILABLE` and the supervisor leaves the child
    alone.
    """
    import subprocess

    from farna.launcher.supervisor import ProbeOutcome

    try:
        result = subprocess.run(  # noqa: S603 — fully pinned probe argv
            argv,
            capture_output=True,
            timeout=5,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        return ProbeOutcome.UNAVAILABLE
    except subprocess.TimeoutExpired:
        return ProbeOutcome.UNAVAILABLE
    except OSError:
        return ProbeOutcome.UNAVAILABLE
    if result.returncode != 0:
        return False
    if expect is None:
        return True
    return expect.encode() in result.stdout


def _pg_isready_probe(bin_dir: Path, port: int) -> Callable[[], bool | ProbeOutcome]:
    from farna.launcher.initdb import _binary

    argv = [_binary(bin_dir, "pg_isready"), "-h", POSTGRES_HOST, "-p", str(port)]

    def _probe() -> bool | ProbeOutcome:
        return _run_probe_command(argv)

    return _probe


def _redis_ping_probe(bin_dir: Path, port: int, password: str) -> Callable[[], bool | ProbeOutcome]:
    """Readiness probe for the bundled Redis-compatible server.

    POSIX uses the bundled ``redis-cli``; Windows has no redis-cli and probes
    Garnet with a raw RESP AUTH + PING over a loopback socket.
    """
    from farna.launcher.platform import is_windows

    if is_windows():
        return _garnet_ping_probe(port, password)
    from farna.launcher.initdb import _binary

    argv = [_binary(bin_dir, "redis-cli"), "-h", POSTGRES_HOST, "-p", str(port), "PING"]
    env = {"REDISCLI_AUTH": password}

    def _probe() -> bool | ProbeOutcome:
        return _run_probe_command(argv, env=env, expect="PONG")

    return _probe


def _garnet_ping_probe(port: int, password: str) -> Callable[[], bool | ProbeOutcome]:
    def _probe() -> bool | ProbeOutcome:
        return _resp_ping(POSTGRES_HOST, port, password)

    return _probe


def _encode_resp_command(*parts: str) -> bytes:
    """Encode one RESP array command (byte-length prefixed, binary safe)."""
    encoded = [f"*{len(parts)}\r\n".encode()]
    for part in parts:
        data = part.encode()
        encoded.append(f"${len(data)}\r\n".encode())
        encoded.append(data + b"\r\n")
    return b"".join(encoded)


_RESP_PING_TIMEOUT_SECONDS = 5.0


def _resp_ping(
    host: str,
    port: int,
    password: str,
    *,
    timeout: float = _RESP_PING_TIMEOUT_SECONDS,
) -> bool | ProbeOutcome:
    """AUTH + PING Garnet over a raw RESP socket (tri-state probe).

    True only when AUTH answers ``+OK`` and PING answers ``+PONG``; a
    non-``+OK``/``+PONG`` reply (e.g. ``-ERR``) is a real unhealthy verdict
    and returns False. Connection refused means the server is definitively
    not accepting connections, so it also returns False (unhealthy). Every
    other socket failure — connect/read timeout, connection reset/aborted or
    any other OSError — is inconclusive (the probe could not get an answer),
    so it maps to :attr:`ProbeOutcome.UNAVAILABLE` and the supervisor leaves
    the child alone (process-exit polling still catches a real death).
    """
    import errno
    import socket

    from farna.launcher.supervisor import ProbeOutcome

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            with sock.makefile("rwb") as stream:
                stream.write(_encode_resp_command("AUTH", password))
                stream.flush()
                if stream.readline().strip() != b"+OK":
                    return False
                stream.write(_encode_resp_command("PING"))
                stream.flush()
                return stream.readline().strip() == b"+PONG"
    except OSError as exc:
        if isinstance(exc, ConnectionRefusedError) or exc.errno == errno.ECONNREFUSED:
            return False
        return ProbeOutcome.UNAVAILABLE


def _poll_pending_probes(pending: dict[str, Callable[[], bool | ProbeOutcome]]) -> None:
    """One pass over the not-yet-healthy probes; drop the healthy ones."""
    from farna.launcher.supervisor import ProbeOutcome

    for name, probe in list(pending.items()):
        try:
            outcome = probe()
        except Exception:
            _log.exception("entry.probe_error name=%s", name)
            outcome = ProbeOutcome.UNAVAILABLE
        if outcome is True or outcome is ProbeOutcome.HEALTHY:
            pending.pop(name)


def _await_health(
    probes: dict[str, Callable[[], bool | ProbeOutcome]],
    *,
    timeout: float,
    interval: float,
    stop: threading.Event,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until every bundled service answers its probe (or fail the boot)."""
    pending = dict(probes)
    deadline = clock() + timeout
    while pending:
        if stop.is_set():
            raise BootError("shutdown requested while waiting for the bundled services")
        _poll_pending_probes(pending)
        if not pending:
            return
        if clock() >= deadline:
            raise BootError(f"bundled services failed to become healthy within {timeout:.0f}s: {sorted(pending)}")
        sleep(interval)


def _adopt_legacy_owner_role(launcher_state: Any, secrets: Any) -> bool:
    """Rename a pre-FAR-2570 ``initdb -U modulo`` cluster owner to the canonical role.

    Must run before the FIRST owner connection of the boot, because an existing
    native install has no ``farna_control`` role until this rename happens.
    Returns ``True`` when a legacy role was adopted.
    """
    import asyncio

    from farna.launcher.initdb import adopt_legacy_owner_role

    return asyncio.run(adopt_legacy_owner_role(host=POSTGRES_HOST, port=launcher_state.postgres_port, password=secrets.postgres_password))


def _ensure_app_database(launcher_state: Any, secrets: Any) -> None:
    """Create the app database inside the bundled cluster (idempotent).

    Connects as the initdb BOOTSTRAP role (:data:`farna.launcher.initdb
    .BOOTSTRAP_USERNAME`, the cluster owner/migration role) — ``CREATE
    DATABASE`` requires CREATEDB, and the application role
    (``farna_control_app``) deliberately does not have it. Using the owner
    here and the app role for ``DATABASE_URL`` is the FAR-2570 role split.

    Before connecting, an existing cluster initialised by a pre-FAR-2570
    bundle (``initdb -U modulo``) is adopted by renaming that owner role; see
    :func:`farna.launcher.initdb.adopt_legacy_owner_role`.
    """
    import asyncio

    import asyncpg

    from farna.launcher.initdb import BOOTSTRAP_USERNAME

    # CREATE DATABASE cannot take a bound parameter, so the database name must
    # be interpolated. Validate it against the strict identifier grammar
    # before the execute below.
    app_db_name = _validate_sql_identifier(APP_DB_NAME, "APP_DB_NAME")

    # Existing native installs have the legacy ``modulo`` owner role, not the
    # canonical ``farna_control`` role this boot connects as. Adopt it first.
    # This is a no-op on a fresh install (the canonical owner connects) and on
    # an already-adopted cluster; it raises only when NEITHER role accepts the
    # secrets-file password, which the CREATE-DATABASE connection below could
    # not survive either — so failing loudly here is correct.
    _adopt_legacy_owner_role(launcher_state, secrets)

    async def _create() -> None:
        root_url = f"postgresql://{BOOTSTRAP_USERNAME}:{secrets.postgres_password}@{POSTGRES_HOST}:{launcher_state.postgres_port}/postgres"
        # FAR-1441: never rely on asyncpg's fail-open ``prefer`` driver default
        # — derive the ``ssl`` arg explicitly. The bundled root URL is locally
        # constructed (no sslmode), so this yields the explicit plaintext
        # ``ssl=False`` the loopback cluster needs; routing it through the
        # shared translator keeps the fail-closed invariant in one place.
        from farna.db.url_utils import split_postgres_sslmode

        root_url, root_ssl = split_postgres_sslmode(root_url)
        conn = await asyncpg.connect(root_url, ssl=root_ssl)
        try:
            exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", APP_DB_NAME)
            if not exists:
                # app_db_name is the module constant APP_DB_NAME, validated
                # against the strict identifier grammar in
                # _validate_sql_identifier and double-quoted here, so it cannot
                # escape the identifier position of the CREATE DATABASE
                # statement (CREATE DATABASE cannot take a bound parameter).
                await conn.execute(f'CREATE DATABASE "{app_db_name}"')  # nosemgrep: raw-sql-fstring
        finally:
            await conn.close()

    asyncio.run(_create())


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------


def _make_ready_callback(
    signalled: threading.Event,
    ready_fd: int | None,
    ready_callback: Callable[[], None] | None,
) -> Callable[[], None]:
    """Build the one-shot readiness callback for a foreground or detached serve.

    Writes ``ready`` to ``ready_fd`` (the detached handshake) and/or calls
    ``ready_callback`` (the foreground URL announcement) exactly once, guarded by
    ``signalled`` so a repeated lifespan signal is a no-op. Extracted from
    :func:`_serve_api` to keep that function's cognitive complexity within the
    SonarCloud budget.
    """

    def _signal_ready() -> None:
        if signalled.is_set():
            return
        if ready_fd is not None:
            with contextlib.suppress(OSError):
                os.write(ready_fd, b"ready\n")
        if ready_callback is not None:
            try:
                ready_callback()
            except Exception:  # best-effort: the URL announcement is advisory
                _log.debug("entry.ready_callback_failed", exc_info=True)
        signalled.set()

    return _signal_ready


def _serve_api(
    host: str,
    port: int,
    stop_event: threading.Event,
    force_exit: threading.Event,
    *,
    ready_fd: int | None = None,
    ready_callback: Callable[[], None] | None = None,
) -> None:
    """Serve the API with uvicorn in-process; the entry owns signal handling.

    A first Ctrl-C starts the graceful drain; a SECOND one (``force_exit``)
    skips the drain — an operator must always be able to force-exit.

    FAR-2850: the detached-boot handshake (``ready_fd``) is NOT written before
    the server starts. It is written by the one-shot callback the API lifespan
    fires at the END of its startup phase, so ``ready`` means the stack is
    usable (migrations at head + the app role bootstrapped), not that uvicorn
    is about to be constructed. If startup never reaches that signal the
    handshake fails closed with a clear message instead of leaving the detached
    caller to time out.

    A foreground serve passes ``ready_callback`` instead of ``ready_fd`` so the
    CLI can print the UI URL once the stack is usable; the callback is
    best-effort and can never fail the startup.
    """
    import uvicorn

    from farna.api.main import app, set_startup_ready_callback
    from farna.launcher.platform import is_windows

    signalled = threading.Event()
    announce_ready = ready_fd is not None or ready_callback is not None

    if announce_ready:
        set_startup_ready_callback(_make_ready_callback(signalled, ready_fd, ready_callback))
    # FAR-2346: uvicorn 0.36's default loop="auto" explicitly supplies a loop
    # factory (ProactorEventLoop on win32), overriding the process's
    # WindowsSelectorEventLoopPolicy that async psycopg requires. loop="none"
    # returns no factory so Server.run's asyncio.run defers to the installed
    # policy; POSIX keeps loop="auto" (uvloop).
    config = uvicorn.Config(app, host=host, port=port, server_header=False, loop="none" if is_windows() else "auto")
    server = uvicorn.Server(config)
    # The entry owns signal handling (SIGINT/SIGTERM must drive the ordered
    # teardown, not uvicorn's own handler).
    server.install_signal_handlers = _noop_signal_handlers  # type: ignore[attr-defined]
    watcher = threading.Thread(target=_serve_watch, args=(server, stop_event, force_exit), daemon=True)
    watcher.start()
    try:
        server.run()
    finally:
        if announce_ready:
            set_startup_ready_callback(None)
    if ready_fd is not None and not signalled.is_set():
        # The lifespan never reached the readiness signal (startup raised or
        # returned without completing boot). Fail the detached handshake
        # loudly and immediately instead of leaving the caller to time out.
        message = b"failed: API startup did not complete (boot guards, migrations or role bootstrap failed) - check launcher.log in the data dir\n"
        with contextlib.suppress(OSError):
            os.write(ready_fd, message)


def _noop_signal_handlers() -> None:  # pragma: no cover - trivial seam
    return None


def _serve_watch(server: Any, stop_event: threading.Event, force_exit: threading.Event) -> None:
    stop_event.wait()
    if server.should_exit:
        return  # already exiting (degraded teardown won that race)
    server.should_exit = True
    if force_exit.wait(timeout=5):
        server.force_exit = True
