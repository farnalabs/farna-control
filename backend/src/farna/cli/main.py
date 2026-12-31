"""Top-level ``modulo`` CLI group (FAR-671 slice 2).

Publishes the native-launcher surface (``start``/``stop``/``status``/
``version``/``env``) while keeping the published backup/restore/apply
surface working VERBATIM: the commands from ``farna.cli.backup`` are
lifted onto this group and an unrecognised first token falls back to
``backup``, so bare ``farna-control backup ...`` / ``farna-control restore ...`` (and
even ``modulo --db-url ... --output-dir ...``) behave exactly as they did
when ``backup:cli`` WAS the entry point (locked by ``tests/unit/cli/
test_main_group.py``).

IMPORT-TIME SCRUB (ADR 031 Decision 2, locked by the import-hygiene
subprocess test): this module is the published console script, and its
module-level import graph (``farna.cli.backup`` -> settings, apply,
psycopg) loads BEFORE any command runs — so the FIRST thing this module
does at import time is scrub the OS environment. The launcher-owned
commands additionally re-scrub at invocation (defence-in-depth after the
import graph has loaded); ``run_start`` re-scrubs again inside the
launcher boot. The scrub is deliberately NOT in the group callback:
backup/restore shell out to pg_dump/psql, which legitimately need libpq
variables (``PGPASSWORD``/``PGSSLMODE``/``PGHOST``) inherited from the
operator's shell.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

# FIRST modulo import — the scrub must precede the backup import graph
# (psycopg, farna.settings, farna.cli.apply) so no launcher-hostile
# variable is visible to any project import on the console-script path.
from farna.launcher.env_safety import scrub_os_environment


def _init_once_scrub_os_environment() -> None:
    """Module-load scrub — runs once when the console script is imported.

    The architecture test (test_no_module_level_side_effects) permits
    module-level calls prefixed ``_init_once``; this wrapper keeps the
    import-time scrub (required by tests/unit/cli/test_main_group.py) while
    satisfying that gate.
    """
    scrub_os_environment()


_init_once_scrub_os_environment()


_PACKAGE_NAME = "farna-control"


def _normalise_argv0() -> None:
    """Present the program as ``farna-control`` when running through ``python3 -c``.

    The native Linux bundle launcher runs
    ``python3 -c 'from farna.cli.main import cli; cli()'``, so ``sys.argv[0]`` is
    ``-c`` and Click would render ``Usage: -c``. Rewriting the one element fixes
    every help/usage line without touching the launcher or its shim (FAR-3042).
    """
    if sys.argv and sys.argv[0] == "-c":
        sys.argv[0] = _PACKAGE_NAME


def _init_once_normalise_argv0() -> None:
    """Module-load argv0 normalisation (the gate permits the ``_init_once`` prefix)."""
    _normalise_argv0()


_init_once_normalise_argv0()

from farna.cli.backup import cli as _legacy_backup_cli  # noqa: E402 — must follow the scrub
from farna.core.secret_patterns import WHOLESALE_REDACT_FIELDS, is_sensitive_field_name  # noqa: E402

_DEFAULT_COMMAND = "backup"

# Canonical sensitive-field vocabulary (single source of truth: FAR-2305), defined
# in ``farna.credential_redaction`` and re-exported by ``farna.core.secret_patterns``.
# ``farna-control env``, ``farna-control doctor --report`` and the support bundle all
# classify through that one classifier so a credential carrier can
# never be redacted in one surface and leaked in another.
_WHOLESALE_REDACT_FIELDS = WHOLESALE_REDACT_FIELDS
_URL_FIELD_SUFFIX = "_url"
_REDACTED = "<redacted>"
_CREDENTIAL_IN_URL_RE = re.compile(r"(//)([^@/\s]+)@")


def _scrub_for_launcher_command() -> None:
    """Defence-in-depth scrub for launcher-owned commands (after imports)."""
    scrub_os_environment()


def _package_version() -> str:
    """The running build's version: a native bundle's own stamp wins (FAR-2581).

    The bundled venv's dist-info carries the pyproject version of the built
    commit, which for a dry-run bundle is the PREVIOUS release; the bundle's
    ``VERSION`` file is the release identity. Delegates to ``farna.version``
    so the bundle-stamp > package-metadata > ``0.0.0-dev`` precedence has a
    single implementation and cannot drift between the CLI and the package.
    """
    from farna.version import _resolve_version

    return _resolve_version()


def _print_version() -> None:
    click.echo(f"{_PACKAGE_NAME} {_package_version()}")


class ModuloGroup(click.Group):
    """Top-level farna-control group where an unrecognised first token defaults to backup."""

    def resolve_command(self, ctx: click.Context, args: list[str]) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] not in self.commands:
            args = [_DEFAULT_COMMAND, *args]
        return super().resolve_command(ctx, args)


@click.group(cls=ModuloGroup, context_settings={"ignore_unknown_options": True})
@click.option(
    "--version",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=lambda ctx, _param, value: _eager_version(ctx, value),
    help="Print the Farna Control version and exit.",
)
def cli() -> None:
    """Farna Control command line: start/stop/status plus backup and restore."""
    from farna.core.event_loop_policy import install_windows_selector_event_loop_policy

    # FAR-2346: all CLI commands' asyncio.run get the selector loop on Windows.
    install_windows_selector_event_loop_policy()


def _eager_version(ctx: click.Context, value: bool) -> None:
    if not value or ctx.resilient_parsing:
        return
    _print_version()
    ctx.exit(0)


def _init_once_register_legacy_commands() -> None:
    for name, command in _legacy_backup_cli.commands.items():
        existing = cli.commands.get(name)
        if existing is not None and existing is not command:
            raise RuntimeError(f"command {name!r} is already registered on the modulo group")
        cli.add_command(command, name=name)


_init_once_register_legacy_commands()


def _init_once_register_users_command() -> None:
    """Register the FAR-680 ``users`` command group (lazy module import)."""
    from farna.cli.users import users

    existing = cli.commands.get("users")
    if existing is not None and existing is not users:
        raise RuntimeError("command 'users' is already registered on the modulo group")
    cli.add_command(users, name="users")


_init_once_register_users_command()


def _init_once_register_evidence_command() -> None:
    """Register the FAR-1697 ``evidence`` command group (lazy module import)."""
    from farna.cli.evidence import evidence as evidence_command

    existing = cli.commands.get("evidence")
    if existing is not None and existing is not evidence_command:
        raise RuntimeError("command 'evidence' is already registered on the modulo group")
    cli.add_command(evidence_command, name="evidence")


_init_once_register_evidence_command()


def _init_once_register_release_evidence_command() -> None:
    """Register the FAR-2936 ``release-evidence`` command group (lazy module import)."""
    from farna.cli.release_evidence import release_evidence as release_evidence_command

    existing = cli.commands.get("release-evidence")
    if existing is not None and existing is not release_evidence_command:
        raise RuntimeError("command 'release-evidence' is already registered on the Farna Control command group")
    cli.add_command(release_evidence_command, name="release-evidence")


_init_once_register_release_evidence_command()


def _init_once_register_backfill_base_url_command() -> None:
    """Register the FAR-2067 legacy endpoint backfill (lazy module import)."""
    from farna.cli.backfill_model_backend_base_url import backfill_model_backend_base_url

    name = "backfill-model-backend-base-url"
    existing = cli.commands.get(name)
    if existing is not None and existing is not backfill_model_backend_base_url:
        raise RuntimeError(f"command {name!r} is already registered on the modulo group")
    cli.add_command(backfill_model_backend_base_url, name=name)


_init_once_register_backfill_base_url_command()


def _init_once_register_migrate_command() -> None:
    """Register the FAR-673 migrate command group (lazy module import)."""
    from farna.cli.migrate import cli as migrate_cli

    existing = cli.commands.get("migrate")
    if existing is not None and existing is not migrate_cli:
        raise RuntimeError("command 'migrate' is already registered on the modulo group")
    cli.add_command(migrate_cli, name="migrate")


_init_once_register_migrate_command()


def _init_once_register_break_glass_command() -> None:
    """Register the break-glass command group (lazy module import)."""
    from farna.cli.break_glass import cli as break_glass_cli

    existing = cli.commands.get("break-glass")
    if existing is not None and existing is not break_glass_cli:
        raise RuntimeError("command 'break-glass' is already registered on the modulo group")
    cli.add_command(break_glass_cli, name="break-glass")


_init_once_register_break_glass_command()


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve_data_dir(data_dir: Path | None) -> Path:
    from farna.launcher.entry import default_data_dir

    if data_dir is not None:
        return data_dir
    try:
        return default_data_dir()
    except RuntimeError as exc:
        raise click.ClickException(f"{exc} (pass --data-dir explicitly)") from exc


def _data_dir_has_install_state(data_dir: Path) -> bool:
    """True once this data dir has been bootstrapped (a stack has run here).

    Gates the pre-start port guard so a genuinely fresh install (an empty dir,
    whose first boot CREATES these files) is not refused for a port some
    unrelated process happens to hold; after any run the guard applies.
    """
    from farna.launcher.supervisor import RUNTIME_FILENAME

    return any((data_dir / name).is_file() for name in ("state.json", "secrets.json", RUNTIME_FILENAME))


def _stop_involved_a_stack(data_dir: Path, was_running: bool) -> bool:
    """Did this stop act on a stack (so the port must be proven free)?

    A live launcher was signalled, or a previous run left its child manifest
    behind. An empty data dir never ran a stack, so a foreign process on the
    worker's port is not this stop's to report.
    """
    from farna.launcher.supervisor import RUNTIME_FILENAME

    return was_running or (data_dir / RUNTIME_FILENAME).is_file()


def _redact_url_credentials(url: str) -> str:
    return _CREDENTIAL_IN_URL_RE.sub(r"\1" + _REDACTED + "@", url)


def _is_sensitive_field(name: str) -> bool:
    """Classify via the canonical sensitive-field classifier (single source).

    The ad-hoc token list missed real credential carriers (``users``
    is an email:password list, ``oidc_providers`` embeds OIDC client
    secrets, webhook URLs carry their token in the URL path) — delegation to
    ``farna.credential_redaction.is_sensitive_field_name`` (re-exported by
    ``farna.core.secret_patterns``) keeps the CLI's
    redaction in lockstep with the API's, the doctor report's and the support
    bundle's.
    """
    return is_sensitive_field_name(name)


def _redacted_settings_dump(settings: Any) -> dict[str, str]:
    dump: dict[str, str] = {}
    for name in type(settings).model_fields:
        value = getattr(settings, name)
        if name.endswith(_URL_FIELD_SUFFIX) and name not in _WHOLESALE_REDACT_FIELDS:
            # URL fields keep their host/port (operator debugging value);
            # only the credentials inside are masked — except the webhook
            # URLs, whose token lives in the URL PATH and needs wholesale
            # redaction.
            dump[name] = _redact_url_credentials(value) if isinstance(value, str) else str(value)
            continue
        if _is_sensitive_field(name):
            dump[name] = _REDACTED
            continue
        dump[name] = str(value)
    return dump


def _repair_dangling_current_symlink() -> None:
    """Repair a dangling ``current`` symlink when no data dir was given."""
    import contextlib

    from farna.launcher import upgrade as upgrade_module

    with contextlib.suppress(Exception):
        repaired = upgrade_module.repair_current_symlink(upgrade_module.default_install_root())
        if repaired:
            click.echo(f"repaired the dangling `current` symlink (-> versions/{repaired})")


def _refuse_held_system_port_for_start(resolved_dir: Path) -> None:
    """Refuse start when a foreign process holds the system-worker port.

    A held system-worker port is NON-TRANSIENT: the worker this start would
    spawn exits immediately, so booting anyway only produces a stack that
    looks up while saq-system is dead (FAR-3095). Refuse here, naming the
    holder, instead of spawning a worker we know cannot bind. Skipped while
    THIS data dir's launcher already runs: that case is the lock's to refuse,
    and the port is then legitimately held by our own worker.
    """
    from farna.launcher.supervisor import held_system_port_message, launcher_is_running, system_port_held

    if not (_data_dir_has_install_state(resolved_dir) and not launcher_is_running(resolved_dir)):
        return
    held = system_port_held()
    if held is not None:
        raise click.ClickException(held_system_port_message(held, context="start"))


# ---------------------------------------------------------------------------
# Native launcher commands
# ---------------------------------------------------------------------------


@cli.command("start")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option(
    "--detach",
    is_flag=True,
    default=False,
    help="Fork to the background (POSIX only); logs land in the data dir.",
)
@click.option(
    "--clear-degraded",
    is_flag=True,
    default=False,
    help="Clear a persisted terminal-degraded state before boot (the resume path).",
)
@click.option(
    "--bin-dir",
    type=click.Path(path_type=Path),
    default=None,
    hidden=True,
    help="Bundled-binaries dir override (packaging seam).",
)
@click.option("--check-upgrade-marker", is_flag=True, hidden=True)
@click.option("--upgrade-boot", is_flag=True, hidden=True)
@click.pass_context
def start(ctx: click.Context, data_dir: Path | None, detach: bool, clear_degraded: bool, bin_dir: Path | None, check_upgrade_marker: bool, upgrade_boot: bool) -> None:
    """Boot the single-install stack: bundled Postgres/Redis, SAQ, and the API."""
    _scrub_for_launcher_command()

    from farna.db import alignment
    from farna.launcher import entry as entry_module

    if data_dir is None:
        _repair_dangling_current_symlink()

    resolved_dir = _resolve_data_dir(data_dir)
    if check_upgrade_marker:
        from farna.launcher import restore as restore_module

        try:
            entry_module._assert_upgrade_marker_allows_start(resolved_dir, recover=False)
            if not restore_module.restore_is_pending(resolved_dir):
                entry_module._assert_schema_pin_allows_start(resolved_dir)
        except entry_module.SchemaPinRefusedError as exc:
            click.echo(f"error: {exc}", err=True)
            ctx.exit(alignment.EXIT_SCHEMA_PIN_REFUSED)
        except (RuntimeError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
        ctx.exit(0)
    _refuse_held_system_port_for_start(resolved_dir)

    # One progress line on stderr BEFORE the (possibly slow) first boot; the
    # ready URL is printed once the stack is usable (foreground) or once the
    # detached boot completes (FAR-3029). Never the admin-creation reminder.
    click.echo("Starting Farna Control. First boot can take a minute.", err=True)
    try:
        code = entry_module.run_start(data_dir, detach=detach, bin_dir=bin_dir, clear_degraded=clear_degraded, upgrade_boot=upgrade_boot)
    except entry_module.SchemaPinRefusedError as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(alignment.EXIT_SCHEMA_PIN_REFUSED)
    except KeyboardInterrupt:
        ctx.exit(0)
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    ctx.exit(code)


@cli.command("stop")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.pass_context
def stop(ctx: click.Context, data_dir: Path | None) -> None:
    """Stop the launcher holding the data dir (SIGTERM, ordered teardown)."""
    _scrub_for_launcher_command()
    from farna.launcher.supervisor import (
        held_system_port_message,
        launcher_is_running,
        request_stop,
        wait_for_system_port_free,
    )

    resolved = _resolve_data_dir(data_dir)
    was_running = launcher_is_running(resolved)
    try:
        code = request_stop(resolved)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    if code == 0 and _stop_involved_a_stack(resolved, was_running):
        # "Stopped" also requires the system worker's health port to be FREE
        # (FAR-3095): a leftover worker holding it would make the next start's
        # worker exit immediately. Fail loudly naming the holder rather than
        # reporting a clean stop over a partial one.
        held = wait_for_system_port_free()
        if held is not None:
            click.echo(held_system_port_message(held), err=True)
            ctx.exit(1)
    if code == 0:
        click.echo("Farna Control stopped.")
    ctx.exit(code)


@cli.command("open")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.pass_context
def open_command(ctx: click.Context, data_dir: Path | None) -> None:
    """Open the running Farna Control UI in your browser."""
    _scrub_for_launcher_command()
    from farna.launcher import ui

    resolved = _resolve_data_dir(data_dir)
    try:
        port = ui.read_api_port(resolved)
    except ui.LaunchError as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(1)
    if port is None:
        click.echo("Farna Control is not running; run `farna-control start --detach`")
        ctx.exit(1)
    # `stop` leaves the last API port in state.json, so a stored port is not
    # evidence the app is starting. A fast TCP liveness check distinguishes a
    # stopped app ("not running", immediately) from a booting one before the
    # long UI-root poll below (FAR-3042).
    if not ui.port_open(port):
        # A port absent NOW is not proof the app is stopped: the launcher takes
        # the data-dir lock and writes `api_port` before uvicorn binds the
        # socket, so a concurrent `open` during boot (or right after
        # `start --detach` / `service install` starts the unit asynchronously)
        # sees a live holder with no listening port. Only report "not running"
        # when no launcher holds the lock; otherwise it is still starting up
        # (FAR-3046).
        if ui.launcher_running(resolved):
            click.echo("Farna Control is starting up; give it a few seconds and re-run `farna-control open`.")
            ctx.exit(1)
        click.echo("Farna Control is not running; run `farna-control start --detach`")
        ctx.exit(1)
    # `/healthz/ready` stays 503 for several seconds after boot while the UI root
    # is already serving, so ask the UI root (FAR-3042): a starting app is not a
    # stopped one.
    if not ui.probe_ui(port):
        click.echo("Farna Control is starting up; give it a few seconds and re-run `farna-control open`.")
        ctx.exit(1)
    url = ui.url_for_port(port)
    click.echo(url)
    try:
        ui.open_url(port)
    except ui.OpenCommandNotFoundError:
        # The URL is already on stdout; a missing opener is the one case that
        # reads "no desktop browser was found" (FAR-3042).
        click.echo(f"Farna Control is running at {url} - open that URL in your browser (no desktop browser was found).", err=True)
    except ui.LaunchError as exc:
        # A helper that ran and failed (its exit code), timed out, or a
        # malformed override keeps its own specific cause in one quiet line,
        # and still exits 0 because the URL is already on stdout (FAR-3042).
        click.echo(f"Farna Control is running at {url} - open that URL in your browser ({exc}).", err=True)


def _echo_status_url(payload: dict[str, Any]) -> None:
    """Print the UI URL line for the human ``status`` readout (FAR-3029).

    ``--json`` is deliberately unchanged: this affects only the table output.
    An uninitialised data dir gets one clear line instead of a URL (FAR-3042).
    """
    from farna.launcher import ui

    if not payload.get("initialized", False):
        click.echo("Farna Control is not set up yet. Start it once to initialise:")
        click.echo("  farna-control start --detach")
        return
    components = payload.get("components")
    component_map = components if isinstance(components, dict) else {}
    api_component = component_map.get("api")
    api_port = payload.get("api_port")
    if api_port is None and isinstance(api_component, dict):
        api_port = api_component.get("port")
    if api_port is None:
        return
    url = ui.url_for_port(int(api_port))
    if isinstance(api_component, dict) and api_component.get("alive"):
        click.echo(f"url: {url}")
    else:
        click.echo(f"url: {url} (not running)")


def _echo_degraded(payload: dict[str, Any], *, with_resume_hint: bool = False) -> None:
    """Print the ``DEGRADED`` line (and optionally the resume hint) for the human readout."""
    degraded = payload.get("degraded")
    if not isinstance(degraded, dict):
        return
    click.echo(f"DEGRADED: {degraded.get('reason')}")
    if with_resume_hint:
        click.echo("resume with: farna-control start --clear-degraded")


def _echo_restore(payload: dict[str, Any]) -> None:
    """Print the restore-protocol line for the human status readout.

    A pending restore whose credential re-encryption has not completed is the
    mixed-key state (restored rows still encrypted under the previous
    FERNET_KEY); it is named explicitly so it cannot go unnoticed.
    """
    restore = payload.get("restore")
    if not isinstance(restore, dict):
        return
    state = restore.get("state")
    if state == "corrupt":
        click.echo(f"restore: marker unreadable ({restore.get('problem')})")
        return
    if state == "completed":
        credentials = "re-encrypted" if restore.get("credentials_reencrypted") else "unchanged"
        click.echo(f"restore: completed from {restore.get('backup_dir')} (credentials {credentials})")
        return
    pending = restore.get("steps_pending") or []
    pending_text = ", ".join(str(step) for step in pending) if isinstance(pending, list) else str(pending)
    click.echo(f"restore: INCOMPLETE state={state} pending={pending_text} — run `farna-control start` to complete")
    if restore.get("mixed_key_pending"):
        click.echo("restore: MIXED KEY — restored credentials are still encrypted with the previous FERNET_KEY until credential re-encryption completes")


@cli.command("status")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable JSON.")
def status(data_dir: Path | None, as_json: bool) -> None:
    """Show per-component state (postgres/redis/api/workers) for the data dir."""
    _scrub_for_launcher_command()
    from farna.launcher.supervisor import collect_status

    payload = collect_status(_resolve_data_dir(data_dir))
    if as_json:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    click.echo(f"data dir: {payload.get('data_dir', '?')}")
    if not payload.get("initialized", False):
        # Nothing is set up yet: one clear line, no error text about a missing
        # secrets file and no empty component table with a dangling header.
        _echo_status_url(payload)
        _echo_degraded(payload)
        _echo_restore(payload)
        return
    if payload.get("error"):
        click.echo(f"error: {payload['error']}")
    _echo_degraded(payload, with_resume_hint=True)
    _echo_restore(payload)
    click.echo(f"initialized: {payload.get('initialized', False)}")
    _echo_status_url(payload)
    launcher = payload.get("launcher")
    if isinstance(launcher, dict):
        click.echo(f"launcher: pid={launcher.get('pid')} mode={launcher.get('mode')} alive={str(launcher.get('alive')).lower()}")
    components = payload.get("components", {})
    if not isinstance(components, dict):
        components = {}
    click.echo(f"{'component':<12} {'pid':>8} {'port':>8} alive")
    for name in sorted(components):
        component = components[name]
        if not isinstance(component, dict):
            continue
        pid = component.get("pid")
        port = component.get("port")
        click.echo(f"{name:<12} {pid if pid is not None else '-'!s:>8} {port if port is not None else '-'!s:>8} {str(bool(component.get('alive'))).lower()}")
        remediation = component.get("remediation")
        if remediation:
            click.echo(f"  hint ({name}): {remediation}")


@cli.command("version")
def version_cmd() -> None:
    """Print the farna-control version."""
    _print_version()


@cli.command("doctor")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable JSON.")
@click.option(
    "--report",
    "report_path",
    type=click.Path(path_type=Path),
    default=None,
    metavar="SHOP.zip",
    help="Write a REDACTED diagnostic zip (versions, OS info, doctor output, data-dir log tails).",
)
@click.option(
    "--fix",
    is_flag=True,
    default=False,
    help="Apply orphan cleanup (safe sweeps only; a live postgres is never raced), then re-run the checks.",
)
@click.pass_context
def doctor(
    ctx: click.Context,
    data_dir: Path | None,
    as_json: bool,
    report_path: Path | None,
    fix: bool,
) -> None:
    """Doctor: exit 0 healthy, 1 unhealthy, 2 degraded (warnings), 3 uninitialized."""
    _scrub_for_launcher_command()
    import io

    from farna.launcher.doctor import run_doctor

    resolved = _resolve_data_dir(data_dir)
    capture: io.StringIO | None = None
    if report_path is not None:
        capture = io.StringIO()

        def _tee(text: str) -> None:
            # Capture for the report archive AND echo to the operator so the
            # check table is still visible on the terminal (it would otherwise
            # vanish into the report sink).
            capture.write(text)
            sys.stdout.write(text)

        sink: Callable[[str], Any] | None = _tee
    else:
        sink = None
    try:
        code = run_doctor(resolved, as_json=as_json, fix=fix, sink=sink)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    if capture is not None and report_path is not None:
        _build_doctor_report(resolved, report_path, capture.getvalue())
    ctx.exit(code)


def _build_doctor_report(data_dir: Path, report_path: Path, doctor_output: str) -> None:
    from farna.launcher.doctor_report import build_report

    click.echo(f"diagnostic report written: {build_report(data_dir, report_path, doctor_output=doctor_output)}")


def _launcher_data_dir_or_none(data_dir: Path | None) -> Path | None:
    """The launcher data dir when this host has one, else ``None``.

    ``farna-control support`` must work in a container (no launcher, no data dir), so a
    resolution failure degrades to the launcher-less bundle rather than erroring.
    """
    if data_dir is not None:
        return data_dir
    try:
        from farna.launcher.entry import default_data_dir

        candidate = default_data_dir()
    except Exception:
        return None
    return candidate if candidate.is_dir() else None


@cli.command("support")
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    metavar="PATH",
    help="Bundle zip path (default: ./farna-control-support-<ref>.zip).",
)
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root, when one exists).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable JSON.")
@click.pass_context
def support(ctx: click.Context, out_path: Path | None, data_dir: Path | None, as_json: bool) -> None:
    """Build a REDACTED support bundle to send to Farnalabs."""
    _scrub_for_launcher_command()
    import asyncio

    from farna.support.bundle import (
        BundleSources,
        BundleTooLargeError,
        RedactionGateError,
        build_bundle_async,
        generate_ref,
        summary_lines,
    )

    # Mint the per-run reference FIRST so the default output filename carries
    # the same token that is stamped inside the archive.
    ref = generate_ref()
    resolved_out = out_path if out_path is not None else Path.cwd() / f"farna-control-support-{ref}.zip"
    try:
        result = asyncio.run(
            build_bundle_async(
                resolved_out,
                sources=BundleSources(data_dir=_launcher_data_dir_or_none(data_dir)),
                ref=ref,
            )
        )
    except RedactionGateError as exc:
        click.echo(
            f"refused: redaction gate refused member {exc.member!r}: {'; '.join(exc.reasons)}",
            err=True,
        )
        click.echo("no bundle written", err=True)
        ctx.exit(2)
    except (BundleTooLargeError, OSError) as exc:
        click.echo(f"error: could not write bundle: {exc}", err=True)
        ctx.exit(1)

    if as_json:
        click.echo(json.dumps(result.to_json_dict(), sort_keys=True))
        return
    for line in summary_lines(result):
        click.echo(line)


@cli.command("env")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit machine-readable JSON.")
@click.option(
    "--raw",
    is_flag=True,
    default=False,
    help="Escape hatch: print the effective Settings WITHOUT the redaction filter.",
)
def env_cmd(as_json: bool, raw: bool) -> None:
    """Print the effective Settings with every credential redacted."""
    _scrub_for_launcher_command()
    from farna.settings import get_settings

    try:
        settings = get_settings()
    except Exception as exc:
        raise click.ClickException(f"settings unavailable: {exc}") from exc
    if raw:
        dump = {name: str(getattr(settings, name)) for name in type(settings).model_fields}
        if not as_json:
            click.echo(
                "WARNING: --raw prints the effective settings WITH every credential — never paste this output.",
                err=True,
            )
    else:
        dump = _redacted_settings_dump(settings)
    if as_json:
        click.echo(json.dumps(dump, indent=2, sort_keys=True))
        return
    for key in sorted(dump):
        click.echo(f"{key}={dump[key]}")


@cli.command("logs")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option("-f", "--follow", is_flag=True, default=False, help="Follow the log (tail -f equivalent).")
@click.option(
    "--rotate",
    is_flag=True,
    default=False,
    help="Rotate the app log by size (N generations retained) INSTEAD of reading it (app only).",
)
@click.argument("component", required=False, default="app", type=click.Choice(["app", "postgres", "redis"]))
def logs(
    data_dir: Path | None,
    follow: bool,
    rotate: bool,
    component: str,
) -> None:
    """Show a data-dir log: app (launcher/supervisor) or bundled postgres/redis child logs."""
    _scrub_for_launcher_command()

    from farna.launcher.supervisor import log_paths

    resolved = _resolve_data_dir(data_dir)
    path = log_paths(resolved)[component]
    click.echo(f"# farna-control {_package_version()} — {component} log: {path}")
    if rotate:
        _rotate_log_or_exit(resolved, path, component)
        return
    if not path.is_file():
        click.echo(f"no {component} log file in the data dir — an attached (foreground) launcher writes its log to the terminal, not to a file; bundled children land logs in data-dir/logs/*.")
        raise SystemExit(1)
    _echo_log_contents(path, follow=follow)


def _rotate_log_or_exit(resolved: Path, path: Path, component: str) -> None:
    """Rotate the app log, refusing while a launcher holds it open."""
    if component != "app":
        # Child logs (postgres/redis) are written-append by the running
        # bundled process; rotating under a live holder redirects post-rename
        # writes into the rotated-away inode. We do not rotate them.
        click.echo("rotation applies to the app log only")
        return
    # rotate_log is only safe when no process holds the log open for
    # appending; an attached launcher redirects post-rename writes into
    # the rotated-away inode. Refuse rather than silently corrupt the log.
    from farna.launcher.supervisor import LOCK_SUFFIX, _pid_alive, _read_lock_holder, rotate_log

    lock_path = resolved.parent / (resolved.name + LOCK_SUFFIX)
    holder = _read_lock_holder(lock_path)
    if holder is not None and _pid_alive(holder.pid):
        click.echo(
            "refused: the launcher is still running — rotating launcher.log while the launcher holds it open for appending would redirect writes into the rotated-away inode. Stop the launcher (`farna-control stop`) first, then re-run `farna-control logs --rotate`.",
            err=True,
        )
        raise SystemExit(1)
    rotated = rotate_log(path)
    if rotated:
        click.echo(f"rotated: {path} -> {path.with_suffix(path.suffix + '.1')}")
    else:
        click.echo("no rotation (absent or below the size threshold)")


def _echo_log_contents(path: Path, *, follow: bool) -> None:
    """Echo the log's current contents, optionally following new writes."""
    contents = path.read_text(encoding="utf-8", errors="replace")
    if contents:
        click.echo(contents, nl=False)
    if follow:
        _follow_log(path)


def _follow_log(path: Path) -> None:
    """Tail the log until Ctrl-C, exiting 1 on a read failure."""
    import time

    click.echo("— following (Ctrl-C to stop) —")
    offset = path.stat().st_size
    try:
        while True:
            time.sleep(0.5)
            size = path.stat().st_size
            if size > offset:
                click.echo(
                    path.read_bytes()[offset:].decode("utf-8", errors="replace"),
                    nl=False,
                )
                offset = size
    except KeyboardInterrupt:
        return
    except OSError as exc:
        click.echo(f"log write/read failed: {exc}")
        raise SystemExit(1) from exc


# ---------------------------------------------------------------------------
# Service management (FAR-674 systemd user unit / launchd LaunchAgent;
# FAR-2347 per-user Windows Task Scheduler task)
# ---------------------------------------------------------------------------


@cli.group("service")
def service() -> None:
    """Manage the per-user OS service: systemd USER unit (Linux), launchd LaunchAgent (macOS) or Task Scheduler task (Windows; no machine service)."""
    _scrub_for_launcher_command()


def _service_install_callback() -> None:
    """Install, enable + start the per-user service (systemd user unit + linger; launchd LaunchAgent; Windows Task Scheduler task)."""
    _scrub_for_launcher_command()
    from farna.launcher import service as service_module

    try:
        result = service_module.install()
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"installed {result.unit_path} (exec: {result.executable})")
    click.echo(f"unit enabled: {str(result.enabled).lower()}; started: {str(result.started).lower()}")
    if result.linger_enabled is None:
        click.echo("linger: not_applicable")
    else:
        click.echo(f"linger: {str(result.linger_enabled).lower()}")
    for warning in result.warnings:
        click.echo(f"warning: {warning}")


def _service_uninstall_callback() -> None:
    """Stop, disable and remove the per-user service (systemd user unit, launchd LaunchAgent or Windows Task Scheduler task; best-effort)."""
    _scrub_for_launcher_command()
    from farna.launcher import service as service_module

    try:
        result = service_module.uninstall()
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    if service_module.is_windows():
        click.echo(f"uninstalled Windows Task Scheduler task '{service_module.WINDOWS_TASK_NAME}' (XML removed: {str(result.unit_removed).lower()}, stopped: {str(result.stopped).lower()}, deleted: {str(result.disabled).lower()})")
    else:
        click.echo(f"uninstalled farna-control.service (removed: {str(result.unit_removed).lower()}, stopped: {str(result.stopped).lower()}, disabled: {str(result.disabled).lower()}, linger disabled: {str(result.linger_disabled).lower()})")
    for warning in result.warnings:
        click.echo(f"warning: {warning}")


# Assignment form: registering the subcommand consumes the callback through
# click's register machinery, which the dead-code gate cannot see; the module
# slot is an unused-variable finding (non-blocking per run_vulture.py).
service_install = service.command("install")(_service_install_callback)
service_uninstall = service.command("uninstall")(_service_uninstall_callback)


@service.command("status")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override for the launcher-health section.",
)
def service_status(data_dir: Path | None) -> None:
    """Show service state (unit/task), linger state and launcher health."""
    _scrub_for_launcher_command()
    from farna.launcher import service as service_module

    try:
        payload = service_module.status(data_dir=data_dir)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"unit: {payload.get('unit')} ({payload.get('unit_path')})")
    legacy_unit = payload.get("legacy_unit")
    if legacy_unit:
        click.echo(f"legacy unit: {legacy_unit} (migrated by the next `farna-control service install`)")
    click.echo(f"enabled: {payload.get('enabled')}")
    click.echo(f"active: {payload.get('active')}")
    state_error = payload.get("state_error")
    if state_error:
        click.echo(f"state error: {state_error}")
    click.echo(f"linger: {payload.get('linger')}")
    launcher = payload.get("launcher")
    if isinstance(launcher, dict):
        if launcher.get("error"):
            click.echo(f"launcher: {launcher['error']}")
        else:
            holder = launcher.get("launcher") or {}
            click.echo(f"launcher: alive={str(bool(holder.get('alive'))).lower()} pid={holder.get('pid')} initialized={str(bool(launcher.get('initialized'))).lower()}")


@cli.command("acknowledge-upgrade-failure")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
def acknowledge_upgrade_failure_cmd(data_dir: Path | None) -> None:
    """Acknowledge a failed native upgrade after reviewing its recovery state."""
    _scrub_for_launcher_command()
    from farna.launcher import upgrade as upgrade_module

    try:
        path = upgrade_module.acknowledge_upgrade_failure(_resolve_data_dir(data_dir))
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"upgrade failure acknowledged ({path}) — `farna-control start` can resume")


@cli.command("clear-degraded")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
def clear_degraded_cmd(data_dir: Path | None) -> None:
    """Clear a persisted terminal-degraded state so `farna-control start` can resume."""
    _scrub_for_launcher_command()
    from farna.launcher.supervisor import DEGRADED_FILENAME, clear_degraded_record

    path = _resolve_data_dir(data_dir) / DEGRADED_FILENAME
    try:
        removed = clear_degraded_record(path)
    except OSError as exc:
        raise click.ClickException(f"could not clear the degraded state: {exc}") from exc
    if removed:
        click.echo(f"terminal-degraded state cleared ({path}) — `farna-control start` can resume")
    else:
        click.echo("no terminal-degraded state present")


_NATIVE_UPGRADE_COMMAND = "native"


class UpgradeGroup(click.Group):
    """The ``upgrade`` group.

    ``farna-control upgrade <version>`` predates the ``preflight`` subcommand and
    is a documented, scripted invocation, so a first token that is not a known
    subcommand falls back to the native bundle upgrade with the same arguments
    (the same fallback shape as :class:`ModuloGroup` for the top-level group).
    """

    def resolve_command(self, ctx: click.Context, args: list[str]) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] not in self.commands:
            args = [_NATIVE_UPGRADE_COMMAND, *args]
        return super().resolve_command(ctx, args)


@cli.group("upgrade", cls=UpgradeGroup, context_settings={"ignore_unknown_options": True})
def upgrade_group() -> None:
    """Upgrade helpers: the native bundle upgrade (bare form), `preflight` and `forward`."""


@upgrade_group.command(_NATIVE_UPGRADE_COMMAND, hidden=True)
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option(
    "--install-root",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Install root override (default: the per-user install root).",
)
@click.argument("target_version", required=True)
@click.option(
    "--from-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Install a locally downloaded tarball instead of downloading (offline).",
)
@click.option(
    "--skip-backup",
    is_flag=True,
    default=False,
    help="Skip the enforced pre-upgrade pg_dump (a verified snapshot must already exist).",
)
@click.pass_context
def upgrade_native(
    ctx: click.Context,
    data_dir: Path | None,
    install_root: Path | None,
    target_version: str,
    from_file: Path | None,
    skip_backup: bool,
) -> None:
    """Upgrade the native single-install bundle to TARGET_VERSION (FAR-675).

    Enforces the signed release manifest + the pre-upgrade pg_dump, stops
    the stack, swaps via the `current` symlink, boots the new bundle's
    lifespan migrations and gates on health. On failure it hard-refuses,
    printing the snapshot path and the exact manual restore command (no
    automatic restore in v1).
    """
    _scrub_for_launcher_command()
    from farna.launcher import upgrade as upgrade_module
    from farna.launcher.manifest import ManifestSecurityError

    resolved_root = install_root if install_root is not None else upgrade_module.default_install_root()
    try:
        result = upgrade_module.perform_upgrade(
            _resolve_data_dir(data_dir),
            install_root=resolved_root,
            target_version=target_version,
            from_file=from_file,
            skip_backup=skip_backup,
        )
    except (upgrade_module.UpgradeError, ManifestSecurityError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"upgraded {result.previous_version} -> {result.version}")
    click.echo(f"  bundle: {resolved_root / 'current'}")
    if result.snapshot is not None:
        click.echo(f"  pre-upgrade snapshot: {result.snapshot}")


@upgrade_group.command("forward")
@click.option(
    "--data-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Data dir override (default: the per-OS launcher root).",
)
@click.option("--detach", is_flag=True, default=False, help="Detach the launcher after the forward migration.")
@click.pass_context
def upgrade_forward(ctx: click.Context, data_dir: Path | None, detach: bool) -> None:
    """Explicit forward upgrade: clear the post-restore schema pin, then migrate.

    Clears the schema pin a restore records (the native bundle upgrade clears
    it too) and starts this release, whose boot then migrates and serves; a
    plain ``farna-control start`` never clears the pin and refuses to migrate
    above it.
    """
    _scrub_for_launcher_command()
    from farna.db import alignment
    from farna.launcher import entry as entry_module
    from farna.launcher import upgrade as upgrade_module

    resolved_dir = _resolve_data_dir(data_dir)
    try:
        cleared = upgrade_module.clear_restore_schema_pin(resolved_dir, reason="explicit forward upgrade")
    except (OSError, upgrade_module.UpgradeError) as exc:
        raise click.ClickException(f"could not clear the post-restore schema pin in {resolved_dir}: {exc}") from exc
    if cleared:
        click.echo(f"post-restore schema pin cleared ({resolved_dir}) — migrating this release forward")
    else:
        click.echo(f"no post-restore schema pin is active in {resolved_dir}")
    try:
        code = entry_module.run_start(resolved_dir, detach=detach)
    except entry_module.SchemaPinRefusedError as exc:
        click.echo(f"error: {exc}", err=True)
        ctx.exit(alignment.EXIT_SCHEMA_PIN_REFUSED)
    except KeyboardInterrupt:
        ctx.exit(0)
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    ctx.exit(code)


def _init_once_register_upgrade_preflight() -> None:
    """Attach FAR-3138 ``preflight`` to the ``upgrade`` group (lazy module import)."""
    from farna.cli.upgrade import preflight as upgrade_preflight

    existing = upgrade_group.commands.get("preflight")
    if existing is not None and existing is not upgrade_preflight:
        raise RuntimeError("command 'preflight' is already registered on the upgrade group")
    upgrade_group.add_command(upgrade_preflight, name="preflight")


_init_once_register_upgrade_preflight()


if __name__ == "__main__":
    cli(prog_name="farna-control")
