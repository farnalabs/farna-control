"""Unit tests for the ``farna-control start`` entry orchestration (FAR-671 slice 2).

Locks: the import-order contract (env_safety FIRST, scrub before any other
modulo import), the boot-order smoke path with mocked children, ambient-URL
refusal before any bootstrap artefact, lock refusal naming the holder, the
degraded (crash-cap) nonzero exit, SAQ children gated on migration-head
readiness, and the POSIX detach dance.

Settings/launcher module state is global — every test restores the pin,
guard, and get_settings cache via the autouse fixture.
"""

import ast
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

import farna.launcher.entry as entry_module
import farna.launcher.platform as platform_module
import farna.launcher.secrets_file as secrets_file_module
import farna.launcher.upgrade as upgrade_module
import farna.settings as settings_module
from farna.launcher.entry import BootError, _assert_upgrade_marker_allows_start, default_data_dir, resolve_bin_dir, run_start
from farna.launcher.env_safety import AmbientEnvironmentError
from farna.launcher.supervisor import DataDirLockError
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams, launcher_state_reset

FERNET_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
SECRET_KEY = "a" * 32


@pytest.fixture(autouse=True)
def _reset_launcher_state() -> Iterator[None]:
    """The shared snapshot/restore body lives in the launcher-test module."""
    yield from launcher_state_reset()


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Logic tests run on any OS: bypass the Windows-refusal seams."""
    bypass_platform_seams(
        monkeypatch,
        "farna.launcher.secrets_file",
        "farna.launcher.initdb",
    )


@pytest.fixture(autouse=True)
def _portable_upgrade_swap(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        return

    def _swap(link_path: Path, target_value: str) -> None:
        temp_link = link_path.parent / f".{link_path.name}.new.{os.getpid()}"
        if temp_link.is_symlink() or temp_link.exists():
            temp_link.unlink()
        temp_link.symlink_to(target_value)
        if link_path.is_symlink() or link_path.exists():
            link_path.unlink()
        temp_link.replace(link_path)

    monkeypatch.setattr(upgrade_module, "atomic_symlink_swap", _swap)


def _raise_boot_error(message: str) -> Path:
    raise BootError(message)


# ---------------------------------------------------------------------------
# Import-order contract (AST)
# ---------------------------------------------------------------------------


def _entry_tree() -> ast.Module:
    source = Path(entry_module.__file__).read_text(encoding="utf-8")
    return ast.parse(source)


def _top_level_farna_imports(tree: ast.Module) -> list[str]:
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names if alias.name.startswith("farna"))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.startswith("farna"):
            names.extend(f"{node.module}.{alias.name}" if alias.name != "*" else node.module for alias in node.names)
    return names


def test_entry_first_farna_import_is_env_safety() -> None:
    tree = _entry_tree()
    imports = _top_level_farna_imports(tree)
    # Pins BOTH halves of the module docstring's import-order contract:
    # env_safety must be the FIRST top-level farna import AND no other
    # top-level farna import may appear (the exact set). The forbidden-prefix
    # policy (settings/cli/api/db) is owned separately by
    # test_entry_has_no_top_level_settings_or_cli_imports.
    assert imports == ["farna.launcher.env_safety"]


def test_run_start_scrub_is_the_first_action() -> None:
    tree = _entry_tree()
    run_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_start")
    body = list(run_fn.body)
    if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # skip the docstring
    first = body[0]
    assert isinstance(first, ast.Expr)
    call = first.value
    assert isinstance(call, ast.Call)
    assert isinstance(call.func, ast.Attribute)
    assert call.func.attr == "scrub_os_environment"


def test_entry_has_no_top_level_settings_or_cli_imports() -> None:
    tree = _entry_tree()
    forbidden = ("farna.settings", "farna.cli", "farna.api", "farna.db")
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif node.module:
                targets = [node.module]
            for target in targets:
                for prefix in forbidden:
                    assert not target.startswith(prefix), f"entry must not import {prefix} at module level"


# ---------------------------------------------------------------------------
# Scrub-first behaviour
# ---------------------------------------------------------------------------


def test_run_start_scrubs_environment_before_anything_else(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import env_safety

    calls: list[str] = []

    def recorded_scrub() -> None:
        calls.append("scrub")

    monkeypatch.setattr(env_safety, "scrub_os_environment", recorded_scrub)
    monkeypatch.setattr(entry_module, "default_data_dir", lambda: _raise_boot_error("stop-here"))
    with pytest.raises(BootError, match="stop-here"):
        run_start()
    assert calls == ["scrub"]


def test_run_start_really_scrubs_hostile_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGHOST", "foreign.example")
    monkeypatch.setenv("PYTHONPATH", "/foreign/tree")
    monkeypatch.setattr(entry_module, "default_data_dir", lambda: _raise_boot_error("stop-here"))
    with pytest.raises(BootError, match="stop-here"):
        run_start()
    assert "PGHOST" not in os.environ
    assert "PYTHONPATH" not in os.environ


# ---------------------------------------------------------------------------
# Boot-order smoke test (mocked children, real supervisor)
# ---------------------------------------------------------------------------


class FakeProc:
    all_procs: ClassVar[list["FakeProc"]] = []

    def __init__(self) -> None:
        self.pid = 777000 + len(FakeProc.all_procs)
        FakeProc.all_procs.append(self)

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _install_boot_mocks(monkeypatch: pytest.MonkeyPatch, order: list[str], *, mock_saq: bool = True) -> None:
    import farna.launcher.config_source as config_source_module
    import farna.launcher.initdb as initdb_module
    import farna.launcher.state as state_mod
    import farna.launcher.supervisor as supervisor_mod
    import farna.settings as settings_mod

    class FakeLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            order.append("lock")

        def acquire(self) -> None:
            order.append("lock-acquired")

        def release(self) -> None:
            order.append("lock-released")

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FakeLock)
    monkeypatch.setattr(supervisor_mod, "knobs_from_env", lambda: supervisor_mod.SupervisorKnobs(tick_seconds=1000.0))
    monkeypatch.setattr(supervisor_mod, "_default_spawner", lambda argv, env: FakeProc())

    # FAR-3070: the boot resolves/establishes the Docker endpoint. Stubbed to a
    # no-op so a developer machine with Docker Desktop cannot leak
    # FARNA_CONTROL_DOCKER_HOST into the test process and the boot order stays
    # deterministic (the resolution itself is covered in the Docker-endpoint
    # unit tests).
    monkeypatch.setattr(entry_module, "_establish_docker_endpoint", lambda: None)

    # FAR-3050: the boot ensures the Bundled Runner workspace network exists.
    # Recorded (not executed) here so the boot-order assertion stays
    # deterministic and no unit test touches a real Docker engine.
    monkeypatch.setattr(entry_module, "_ensure_runner_workspace_network", lambda: order.append("runner-network"))

    def recorded_secrets(path: Path) -> secrets_file_module.LauncherSecrets:
        order.append("secrets")
        return secrets_file_module.LauncherSecrets(postgres_password="pg-pass", redis_password="redis-pass", state_hmac_key=bytes(range(32)))

    monkeypatch.setattr(secrets_file_module, "load_or_create", recorded_secrets)

    def recorded_load_state(path: Path, key: bytes) -> state_mod.LauncherState:
        order.append("state")
        return state_mod.LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)

    monkeypatch.setattr(state_mod, "load_state", recorded_load_state)
    monkeypatch.setattr(
        state_mod,
        "initial_state",
        lambda: state_mod.LauncherState(postgres_port=15432, redis_port=16379, api_port=18000),
    )

    def recorded_save_state(state: state_mod.LauncherState, path: Path, key: bytes) -> None:
        order.append("save-state")

    monkeypatch.setattr(state_mod, "save_state", recorded_save_state)

    def recorded_reconcile(pgdata: Path) -> str | None:
        order.append("reconcile")
        return None

    monkeypatch.setattr(supervisor_mod, "reconcile_orphans", recorded_reconcile)
    monkeypatch.setattr(entry_module, "_verify_bundled_binaries", lambda bin_dir: None)

    def recorded_initdb(pgdata: Path, *, password: str, bin_dir: Path | None = None, **kwargs: object) -> Path:
        order.append("initdb")
        pgdata.mkdir(parents=True, exist_ok=True)
        (pgdata / "PG_VERSION").write_text("16\n")
        return pgdata

    monkeypatch.setattr(initdb_module, "bootstrap_pgdata", recorded_initdb)

    monkeypatch.setattr(
        config_source_module,
        "write_pinned_env_file",
        lambda data_dir, state, secrets: order.append("pin") or (data_dir / "config.env"),
    )
    monkeypatch.setattr(
        config_source_module,
        "compose_config",
        lambda state, secrets: {
            "DATABASE_URL": "postgresql://x",
            "REDIS_URL": "redis://x",
            "SECRET_KEY": SECRET_KEY,
            "FERNET_KEY": FERNET_KEY,
        },
    )

    def recorded_pin(path: object) -> None:
        order.append("pin-env")

    def recorded_guard(guard: object) -> None:
        order.append("guard")

    monkeypatch.setattr(settings_mod, "pin_env_file", recorded_pin)
    monkeypatch.setattr(settings_mod, "set_first_boot_guard", recorded_guard)

    monkeypatch.setattr(entry_module, "_pg_isready_probe", lambda bin_dir, port: lambda: True)
    monkeypatch.setattr(entry_module, "_redis_ping_probe", lambda bin_dir, port, pw: lambda: True)
    monkeypatch.setattr(entry_module, "_ensure_app_database", lambda state, secrets: order.append("ensure-db"))
    monkeypatch.setattr(entry_module, "_prepare_database_env", lambda composed: order.append("db-env"))
    monkeypatch.setattr(
        entry_module,
        "_build_settings",
        lambda: (
            order.append("settings")
            or settings_mod.Settings(
                database_url="postgresql+asyncpg://localhost/test",
                secret_key=SECRET_KEY,
                fernet_key=FERNET_KEY,
            )
        ),
    )
    if mock_saq:

        def record_saq(supervisor: object, settings: object, composed: dict[str, str]) -> None:
            order.append("saq")

        monkeypatch.setattr(entry_module, "_add_saq_children", record_saq)


def test_boot_order_smoke_with_mocked_children(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    # Other test packages' conftests setdefault ambient DATABASE_URL at
    # collection time; the launcher must see a clean environment here.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    serve_calls: list[tuple[str, int]] = []

    def serve(host: str, port: int, stop_event: object) -> None:
        order.append("serve")
        serve_calls.append((host, port))

    code = run_start(tmp_path / "data", serve=serve)
    assert code == 0
    expected_prefix = [
        "lock",
        "lock-acquired",
        "secrets",
        "save-state",
        "reconcile",
        "initdb",
        "pin",
        "pin-env",
        "guard",
        "ensure-db",
        "db-env",
        "settings",
        "saq",
        "runner-network",
        "serve",
        "lock-released",
    ]
    assert order == expected_prefix
    assert serve_calls == [("127.0.0.1", 18000)]


def test_readable_skew_is_reported_before_settings_and_the_boot_proceeds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """ADR 072: readable skew is reported and the boot proceeds, never refused.

    The launcher runs the shared alignment reporter before building settings,
    registering SAQ children or serving; a readable ahead database is reported
    by that reporter and the boot continues.
    """
    from farna.db import alignment

    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(alignment, "database_url_from_env", lambda: "postgresql://example/db")
    reported: list[str] = []

    def _report(url: str) -> alignment.AlignmentResult:
        reported.append(url)
        return alignment.check_alignment({"9999_far_future_release"}, {"0379_schema_release_identity"})

    monkeypatch.setattr(alignment, "ensure_release_aligned", _report)

    code = run_start(tmp_path / "data", serve=lambda host, port, stop_event: order.append("serve"))

    assert code == 0
    assert reported == ["postgresql://example/db"]
    assert "settings" in order
    assert "saq" in order
    assert "serve" in order
    assert "lock-released" in order


def test_serve_phase_exception_becomes_booterror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A serve-phase failure must reach the operator as an actionable BootError.

    The S3776 decomposition moved the serve phase into a helper; its call site
    must stay inside the boot try/except so a bind/startup error is still
    converted (main's behaviour) instead of escaping as a raw traceback.
    """
    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)

    def serve(host: str, port: int, stop_event: threading.Event) -> None:
        raise OSError("address already in use")

    with pytest.raises(BootError, match="address already in use"):
        run_start(tmp_path / "data", serve=serve)


def test_serve_phase_base_exception_tears_down_supervisor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A serve-phase SystemExit must tear the bundled children down first.

    uvicorn exits with ``sys.exit(STARTUP_FAILURE)`` on a bind/startup failure;
    SystemExit is a BaseException, so it bypasses the BootError conversion and
    the supervisor must still be shut down before it propagates - otherwise the
    bundled Postgres/Redis/SAQ children are orphaned.
    """
    import farna.launcher.supervisor as supervisor_mod

    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    shutdowns: list[str] = []

    class SpySupervisor(supervisor_mod.Supervisor):
        def shutdown(self) -> None:
            shutdowns.append("shutdown")
            super().shutdown()

    monkeypatch.setattr(supervisor_mod, "Supervisor", SpySupervisor)

    def serve(host: str, port: int, stop_event: threading.Event) -> None:
        raise SystemExit(3)

    with pytest.raises(SystemExit) as exc_info:
        run_start(tmp_path / "data", serve=serve)
    assert exc_info.value.code == 3
    assert shutdowns == ["shutdown"]


def test_lock_refusal_propagates_naming_holder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    class RefusingLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            raise DataDirLockError("data dir locked by another launcher (holder PID 4242, mode 'serve')")

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", RefusingLock)
    with pytest.raises(DataDirLockError, match="holder PID 4242"):
        run_start(tmp_path / "data")


def test_ambient_url_refusal_precedes_any_bootstrap_artefact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    created: list[Path] = []

    class OkLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", OkLock)
    real_load = secrets_file_module.load_or_create

    def spy_load(path: Path) -> object:
        created.append(path)
        return real_load(path)

    monkeypatch.setattr(secrets_file_module, "load_or_create", spy_load)
    monkeypatch.setenv("DATABASE_URL", "postgres://foreign/db")
    with pytest.raises(AmbientEnvironmentError, match="first boot refused"):
        run_start(tmp_path / "data")
    assert not created


def _install_degrade_mocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock the boot path down to children that immediately exit nonzero.

    The supervisor's crash cap (3 within a 2s window, tick 0.01) trips
    terminal degraded moments after boot, driving the degraded exit path
    end-to-end with a real Supervisor (no threads beyond its own monitor).
    """
    import farna.launcher.config_source as config_source_module
    import farna.launcher.initdb as initdb_module
    import farna.launcher.supervisor as supervisor_mod

    class FakeLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FakeLock)
    monkeypatch.setattr(entry_module, "_verify_bundled_binaries", lambda bin_dir: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(
        supervisor_mod,
        "knobs_from_env",
        lambda: supervisor_mod.SupervisorKnobs(
            tick_seconds=0.01,
            restart_backoff_initial=0.001,
            restart_backoff_max=0.003,
            crash_window_seconds=2.0,
            crash_cap=3,
            pg_fast_shutdown_timeout=0.01,
            shutdown_grace_seconds=0.01,
            health_check_timeout=0.5,
            health_check_interval=0.01,
        ),
    )

    class DyingProc:
        pid = 888000

        def poll(self) -> int | None:
            return 7

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 7

    monkeypatch.setattr(supervisor_mod, "_default_spawner", lambda argv, env, cwd=None: DyingProc())

    def fake_initdb(pgdata: Path, *, password: str, bin_dir: Path | None = None, **kwargs: object) -> Path:
        pgdata.mkdir(parents=True, exist_ok=True)
        (pgdata / "PG_VERSION").write_text("16\n")
        return pgdata

    monkeypatch.setattr(initdb_module, "bootstrap_pgdata", fake_initdb)
    monkeypatch.setattr(
        config_source_module,
        "write_pinned_env_file",
        lambda data_dir, state, secrets: data_dir / "config.env",
    )
    monkeypatch.setattr(
        config_source_module,
        "compose_config",
        lambda state, secrets: {"DATABASE_URL": "postgresql://x", "REDIS_URL": "redis://x"},
    )
    monkeypatch.setattr(settings_module, "pin_env_file", lambda path: None)
    monkeypatch.setattr(settings_module, "set_first_boot_guard", lambda guard: None)
    monkeypatch.setattr(entry_module, "_pg_isready_probe", lambda bin_dir, port: lambda: True)
    monkeypatch.setattr(entry_module, "_redis_ping_probe", lambda bin_dir, port, pw: lambda: True)
    monkeypatch.setattr(entry_module, "_ensure_app_database", lambda state, secrets: None)
    monkeypatch.setattr(entry_module, "_prepare_database_env", lambda composed: None)
    monkeypatch.setattr(
        entry_module,
        "_build_settings",
        lambda: settings_module.Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key=SECRET_KEY,
            fernet_key=FERNET_KEY,
        ),
    )
    monkeypatch.setattr(entry_module, "_add_saq_children", lambda supervisor, settings, composed: None)
    # FAR-3050: never touch a real Docker engine from a unit test.
    monkeypatch.setattr(entry_module, "_ensure_runner_workspace_network", lambda: None)


def test_degraded_boot_exits_nonzero_with_status_hint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from farna.launcher import policy as policy_module
    from farna.launcher.supervisor import DEGRADED_FILENAME, read_degraded_record

    _install_degrade_mocks(monkeypatch)

    def serve(host: str, port: int, stop_event: threading.Event) -> None:
        assert stop_event.wait(timeout=10)

    code = run_start(tmp_path / "data", serve=serve)
    captured = capsys.readouterr()
    assert code == policy_module.DEGRADED_EXIT_CODE
    assert code not in (0, 1)
    assert "launcher degraded" in captured.err
    assert "farna-control doctor" in captured.err
    assert "farna-control status" in captured.err
    assert "launcher.log" in captured.err
    assert "--clear-degraded" in captured.err
    # The degrade is PERSISTED (FAR-674): reason + crash ring land on disk.
    record = read_degraded_record(tmp_path / "data" / DEGRADED_FILENAME)
    assert record is not None
    assert "postgres" in str(record.get("reason"))
    assert isinstance(record.get("crashes"), list)
    assert len(record["crashes"]) >= 3
    assert all(crash.get("exit_code") == 7 for crash in record["crashes"])
    # The persisted exit code is the service-mode contract: the unit lists it
    # in SuccessExitStatus so systemd leaves a degraded service STOPPED.
    from farna.launcher.service import UNIT_FILENAME, render_unit

    unit = render_unit(Path("modulo"))
    assert f"SuccessExitStatus={policy_module.DEGRADED_EXIT_CODE}" in unit
    assert UNIT_FILENAME == "farna-control.service"


def _seed_gate_capable_release(version_dir: Path) -> None:
    """Mark a synthetic release dir as shipping the upgrade-marker gate."""
    source_root = version_dir / "backend" / "src" / "farna"
    (source_root / "launcher").mkdir(parents=True, exist_ok=True)
    (source_root / "cli").mkdir(parents=True, exist_ok=True)
    capability = upgrade_module.UPGRADE_MARKER_GATE_CAPABILITY
    (source_root / "launcher" / "upgrade.py").write_text(f'UPGRADE_MARKER_GATE_CAPABILITY = "{capability}"\n', encoding="utf-8")
    (source_root / "launcher" / "entry.py").write_text("def _assert_upgrade_marker_allows_start(data_dir):\n    return None\n", encoding="utf-8")
    (source_root / "cli" / "main.py").write_text('COMMANDS = ("acknowledge-upgrade-failure",)\n', encoding="utf-8")


def _seed_upgrade_marker(
    tmp: Path,
    *,
    state: str = "intent",
    record_install_root: bool = True,
    previous_gated: bool = True,
) -> tuple[Path, Path, Path, Path]:
    install_root = tmp / "install"
    previous = install_root / "versions" / "1.0.0"
    current_version = install_root / "versions" / "2.0.0"
    current = install_root / "current"
    previous.mkdir(parents=True)
    current_version.mkdir(parents=True)
    (previous / "launcher").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (previous / "launcher").chmod(0o755)
    if previous_gated:
        _seed_gate_capable_release(previous)
    current.symlink_to("versions/2.0.0")
    data_dir = tmp / "data"
    data_dir.mkdir()
    payload = {
        "state": state,
        "previous_version": "1.0.0",
        "target_version": "2.0.0",
        "fallback_used": False,
        "fallback_boot_consumed": False,
    }
    if record_install_root:
        payload["install_root"] = str(install_root)
    marker = data_dir / "upgrade.json"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    return install_root, data_dir, marker, previous.resolve()


def test_uncommitted_upgrade_marker_falls_back_once_and_refuses_again(tmp_path: Path) -> None:
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    launcher = _assert_upgrade_marker_allows_start(data_dir)
    assert launcher == previous / "launcher"
    assert (install_root / "current").resolve() == previous
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "fallback"
    assert payload["fallback_used"] is True
    assert payload["fallback_boot_consumed"] is False
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_check_only_upgrade_marker_gate_is_read_only(tmp_path: Path) -> None:
    """Systemd ExecStartPre must not consume the one-shot fallback."""
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    assert _assert_upgrade_marker_allows_start(data_dir, recover=False) is None
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "intent"
    assert payload["fallback_used"] is False
    # The real start then performs the one-shot fallback exactly once.
    assert _assert_upgrade_marker_allows_start(data_dir) == previous / "launcher"
    assert (install_root / "current").resolve() == previous


@pytest.mark.parametrize("previous_gated", [True, False])
def test_in_flight_upgrade_boot_passes_gate_without_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_gated: bool) -> None:
    """The upgrade's own target-release boot is allowed to run to the health gate."""
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path, previous_gated=previous_gated)
    monkeypatch.setattr(entry_module, "__file__", str(install_root / "versions" / "2.0.0" / "backend" / "src" / "farna" / "launcher" / "entry.py"))
    assert _assert_upgrade_marker_allows_start(data_dir, upgrade_boot=True) is None
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "intent"
    assert payload["fallback_used"] is False


def test_upgrade_boot_flag_does_not_bypass_gate_for_another_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, _marker, previous = _seed_upgrade_marker(tmp_path)
    monkeypatch.setattr(entry_module, "__file__", str(install_root / "versions" / "0.9.0" / "backend" / "src" / "farna" / "launcher" / "entry.py"))
    assert _assert_upgrade_marker_allows_start(data_dir, upgrade_boot=True) == previous / "launcher"
    assert (install_root / "current").resolve() == previous


def test_upgrade_boot_flag_does_not_bypass_a_fallback_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, _marker, _previous = _seed_upgrade_marker(tmp_path, state="fallback")
    monkeypatch.setattr(entry_module, "__file__", str(install_root / "versions" / "2.0.0" / "backend" / "src" / "farna" / "launcher" / "entry.py"))
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir, upgrade_boot=True)


def test_run_start_forwards_upgrade_boot_to_marker_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _GateCalledError(Exception):
        pass

    def _fake_gate(data_dir: Path, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise _GateCalledError

    monkeypatch.setattr(entry_module, "_assert_upgrade_marker_allows_start", _fake_gate)
    with pytest.raises(_GateCalledError):
        run_start(tmp_path, upgrade_boot=True)
    assert calls == [{"upgrade_boot": True}]


def test_fallback_boot_reexecs_the_previous_release_launcher(tmp_path: Path) -> None:
    """The one-shot fallback runs the previous release, not the already-imported new one."""
    import subprocess

    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    record = tmp_path / "fallback-argv.txt"
    (previous / "launcher").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\n', encoding="utf-8")
    (previous / "launcher").chmod(0o755)
    src_root = Path(__file__).resolve().parents[3] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if sys.platform == "win32":
        child_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "import farna.launcher.upgrade as upgrade\n"
            "def _swap(link_path, target_value):\n"
            "    temp = link_path.parent / f'.{link_path.name}.new.{os.getpid()}'\n"
            "    if temp.is_symlink() or temp.exists():\n"
            "        temp.unlink()\n"
            "    temp.symlink_to(target_value)\n"
            "    if link_path.is_symlink() or link_path.exists():\n"
            "        link_path.unlink()\n"
            "    temp.replace(link_path)\n"
            "upgrade.atomic_symlink_swap = _swap\n"
            "import farna.launcher.entry as entry\n"
            "def _reexec(launcher, **kwargs):\n"
            "    Path(sys.argv[2]).write_text('start\\n--data-dir\\n' + str(kwargs['data_dir']) + '\\n')\n"
            "    raise SystemExit(0)\n"
            "entry._reexec_previous_release = _reexec\n"
            "raise SystemExit(entry.run_start(Path(sys.argv[1])))\n"
        )
        command = [sys.executable, "-c", child_script, str(data_dir), str(record)]
    else:
        command = [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from farna.launcher.entry import run_start; raise SystemExit(run_start(Path(sys.argv[1])))",
            str(data_dir),
        ]

    result = subprocess.run(  # noqa: S603 - resolved interpreter and test-owned paths
        command,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert record.read_text(encoding="utf-8").splitlines() == ["start", "--data-dir", str(data_dir)]
    assert (install_root / "current").resolve() == previous
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "fallback"
    assert payload["fallback_used"] is True


def test_fallback_boot_is_allowed_once_when_running_the_previous_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path, state="fallback")
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["fallback_used"] = True
    marker.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        entry_module,
        "__file__",
        str(previous / "backend" / "src" / "farna" / "launcher" / "entry.py"),
    )
    # The read-only pre-start check passes and does not consume the one shot.
    assert _assert_upgrade_marker_allows_start(data_dir, recover=False) is None
    assert json.loads(marker.read_text(encoding="utf-8"))["fallback_boot_consumed"] is False
    # The real previous-release start consumes the one shot and is allowed.
    assert _assert_upgrade_marker_allows_start(data_dir) is None
    assert json.loads(marker.read_text(encoding="utf-8"))["fallback_boot_consumed"] is True
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    # A subsequent start of the previous release is refused until acknowledged.
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir)
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir, recover=False)


def test_intent_marker_while_running_previous_release_passes_without_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pre-swap crash leaves `current` on the previous release, which may start as-is."""
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    monkeypatch.setattr(
        entry_module,
        "__file__",
        str(previous / "backend" / "src" / "farna" / "launcher" / "entry.py"),
    )
    assert _assert_upgrade_marker_allows_start(data_dir) is None
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "intent"
    assert payload["fallback_used"] is False


def test_intent_marker_with_fallback_used_refuses_previous_release_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An intent marker that already recorded a fallback is not a pre-swap crash."""
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["fallback_used"] = True
    marker.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        entry_module,
        "__file__",
        str(previous / "backend" / "src" / "farna" / "launcher" / "entry.py"),
    )
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_fallback_boot_refuses_non_boolean_consumed_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A corrupt one-shot token fails closed instead of being treated as truthy."""
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path, state="fallback")
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["fallback_used"] = True
    payload["fallback_boot_consumed"] = "yes"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        entry_module,
        "__file__",
        str(previous / "backend" / "src" / "farna" / "launcher" / "entry.py"),
    )
    with pytest.raises(BootError, match="non-boolean fallback_boot_consumed"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["fallback_boot_consumed"] == "yes"


def test_fallback_refuses_a_previous_release_without_the_marker_gate(tmp_path: Path) -> None:
    """An ungated previous release cannot enforce the gate, so fail closed without swapping."""
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path, previous_gated=False)
    with pytest.raises(BootError, match="predates the upgrade-marker gate"):
        _assert_upgrade_marker_allows_start(data_dir)
    with pytest.raises(BootError, match="predates the upgrade-marker gate"):
        _assert_upgrade_marker_allows_start(data_dir, recover=False)
    # `current` stays on the target so this release's CLI (and ack command) stays reachable.
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "intent"
    assert payload["fallback_used"] is False


def test_upgrade_marker_gate_refuses_committed_with_fallback_used(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["state"] = "committed"
    payload["fallback_used"] = True
    marker.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(BootError, match="inconsistent"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_upgrade_marker_gate_refuses_unknown_and_non_string_state(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    marker.write_text(json.dumps({"state": "bogus", "previous_version": "1.0.0", "install_root": str(install_root)}), encoding="utf-8")
    with pytest.raises(BootError, match="invalid state"):
        _assert_upgrade_marker_allows_start(data_dir)
    marker.write_text(json.dumps({"state": 7, "previous_version": "1.0.0", "install_root": str(install_root)}), encoding="utf-8")
    with pytest.raises(BootError, match="invalid state"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_upgrade_marker_gate_refuses_a_marker_missing_state_but_carrying_fallback_flag(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload.pop("state")
    marker.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(BootError, match="invalid state"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_upgrade_marker_gate_refuses_a_corrupt_marker_file(tmp_path: Path) -> None:
    _install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    marker.write_text("{not json", encoding="utf-8")
    with pytest.raises(BootError, match="unreadable or not a JSON object"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_upgrade_marker_gate_refuses_non_boolean_fallback_used(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    marker.write_text(
        json.dumps({"state": "intent", "fallback_used": "yes", "previous_version": "1.0.0", "install_root": str(install_root)}),
        encoding="utf-8",
    )
    with pytest.raises(BootError, match="non-boolean fallback_used"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_upgrade_marker_gate_refuses_previous_release_without_a_launcher(tmp_path: Path) -> None:
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    (previous / "launcher").unlink()
    with pytest.raises(BootError, match="no launcher at"):
        _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "intent"


def test_run_start_reexecs_previous_release_for_a_fallback_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, marker, previous = _seed_upgrade_marker(tmp_path)
    calls: list[tuple[Path, dict[str, Any]]] = []

    class _ReexecCalledError(Exception):
        pass

    def _fake_reexec(launcher: Path, **kwargs: Any) -> None:
        calls.append((launcher, kwargs))
        raise _ReexecCalledError

    monkeypatch.setattr(entry_module, "_reexec_previous_release", _fake_reexec)
    with pytest.raises(_ReexecCalledError):
        run_start(data_dir, detach=True, bin_dir=tmp_path / "bin", clear_degraded=True)
    assert calls == [
        (
            previous / "launcher",
            {"data_dir": data_dir, "detach": True, "bin_dir": tmp_path / "bin", "clear_degraded": True},
        )
    ]
    assert (install_root / "current").resolve() == previous
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "fallback"


def test_reexec_previous_release_omits_unset_launch_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(entry_module.os, "execv", lambda path, argv: calls.append((path, argv)))
    launcher = tmp_path / "launcher"
    entry_module._reexec_previous_release(launcher, data_dir=tmp_path / "data", detach=False, bin_dir=None, clear_degraded=False)
    assert calls == [(str(launcher), [str(launcher), "start", "--data-dir", str(tmp_path / "data")])]


def test_reexec_previous_release_forwards_launch_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(entry_module.os, "execv", lambda path, argv: calls.append((path, argv)))
    launcher = tmp_path / "versions" / "1.0.0" / "launcher"
    entry_module._reexec_previous_release(
        launcher,
        data_dir=tmp_path / "data",
        detach=True,
        bin_dir=tmp_path / "bin",
        clear_degraded=True,
    )
    assert calls == [
        (
            str(launcher),
            [
                str(launcher),
                "start",
                "--data-dir",
                str(tmp_path / "data"),
                "--detach",
                "--clear-degraded",
                "--bin-dir",
                str(tmp_path / "bin"),
            ],
        )
    ]


def test_check_only_upgrade_marker_gate_refuses_fallback_without_mutating(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path, state="fallback")
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir, recover=False)
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "fallback"


def test_uncommitted_marker_uses_recorded_install_root_over_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, _marker, previous = _seed_upgrade_marker(tmp_path)
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(tmp_path / "somewhere-else"))
    _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == previous


def test_upgrade_marker_gate_allows_absent_legacy_and_terminal_markers(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _assert_upgrade_marker_allows_start(data_dir)
    marker = data_dir / "upgrade.json"
    marker.write_text('{"upgraded_at": 1.0}', encoding="utf-8")
    _assert_upgrade_marker_allows_start(data_dir)
    marker.write_text('{"state": "committed"}', encoding="utf-8")
    _assert_upgrade_marker_allows_start(data_dir)
    marker.write_text('{"state": "acknowledged"}', encoding="utf-8")
    _assert_upgrade_marker_allows_start(data_dir)


@pytest.mark.parametrize("state", ["bogus", "", None, 1])
def test_upgrade_marker_gate_refuses_unknown_or_non_string_state(tmp_path: Path, state: object) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["state"] = state
    marker.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BootError, match="invalid state"):
        _assert_upgrade_marker_allows_start(data_dir)

    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == state


def test_upgrade_marker_gate_refuses_marker_missing_state_but_carrying_fallback_flag(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload.pop("state")
    payload["fallback_used"] = True
    marker.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BootError, match="invalid state"):
        _assert_upgrade_marker_allows_start(data_dir)

    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_upgrade_marker_gate_refuses_missing_previous_release_info(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    marker = data_dir / "upgrade.json"
    marker.write_text('{"state": "intent", "fallback_used": false}', encoding="utf-8")
    with pytest.raises(BootError, match="has no previous release"):
        _assert_upgrade_marker_allows_start(data_dir)
    marker.write_text(
        json.dumps({"state": "intent", "fallback_used": False, "previous_version": "9.9.9", "install_root": str(tmp_path / "install")}),
        encoding="utf-8",
    )
    with pytest.raises(BootError, match="missing previous release"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_upgrade_marker_gate_refuses_an_unsafe_previous_version(tmp_path: Path) -> None:
    install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["previous_version"] = "../../outside"
    marker.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BootError, match="invalid previous release"):
        _assert_upgrade_marker_allows_start(data_dir)

    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "intent"


def test_upgrade_marker_gate_refuses_fallback_used_flag(tmp_path: Path) -> None:
    _install_root, data_dir, marker, _previous = _seed_upgrade_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["fallback_used"] = True
    marker.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(BootError, match="already ran once"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_upgrade_marker_gate_uses_explicit_install_root_argument(tmp_path: Path) -> None:
    install_root, data_dir, _marker, previous = _seed_upgrade_marker(tmp_path, record_install_root=False)
    _assert_upgrade_marker_allows_start(data_dir, install_root=install_root)
    assert (install_root / "current").resolve() == previous


def test_unrecorded_marker_root_falls_back_to_the_default_install_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, _marker, previous = _seed_upgrade_marker(tmp_path, record_install_root=False)
    monkeypatch.setattr("farna.launcher.upgrade.default_install_root", lambda: install_root)
    _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == previous


def test_unrecorded_marker_root_falls_back_to_running_bundle_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_root, data_dir, _marker, previous = _seed_upgrade_marker(tmp_path, record_install_root=False)
    monkeypatch.setattr(
        entry_module,
        "__file__",
        str(install_root / "versions" / "2.0.0" / "backend" / "src" / "farna" / "launcher" / "entry.py"),
    )
    monkeypatch.setenv("FARNA_CONTROL_INSTALL_ROOT", str(tmp_path / "somewhere-else"))
    _assert_upgrade_marker_allows_start(data_dir)
    assert (install_root / "current").resolve() == previous


def test_orchestrated_uncommitted_upgrade_refuses_without_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "upgrade.json").write_text(
        '{"state":"intent","previous_version":"1.0.0","target_version":"2.0.0","fallback_used":false}',
        encoding="utf-8",
    )
    monkeypatch.setenv("FARNA_CONTROL_ORCHESTRATOR", "true")
    with pytest.raises(BootError, match="refusing orchestrated start"):
        _assert_upgrade_marker_allows_start(data_dir)


def test_degrade_within_the_upgrade_window_persists_post_upgrade_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A crash-cap trip shortly after an upgrade boot carries restore guidance."""
    import time as time_module

    from farna.launcher import policy as policy_module
    from farna.launcher.supervisor import DEGRADED_FILENAME, read_degraded_record

    _install_degrade_mocks(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    now = time_module.time()
    upgraded_at = f"{now - 60.0}"
    (data_dir / "upgrade.json").write_text(
        '{"upgraded_at": ' + upgraded_at + ', "pre_upgrade_snapshot": "/backups/pre-upgrade"}',
        encoding="utf-8",
    )

    def serve(host: str, port: int, stop_event: threading.Event) -> None:
        assert stop_event.wait(timeout=10)

    code = run_start(data_dir, serve=serve)
    captured = capsys.readouterr()
    assert code == policy_module.DEGRADED_EXIT_CODE
    record = read_degraded_record(data_dir / DEGRADED_FILENAME)
    assert record is not None
    assert record.get("post_upgrade") is True
    assert record.get("pre_upgrade_snapshot") == "/backups/pre-upgrade"
    assert "upgrade watch window" in captured.err
    assert "/backups/pre-upgrade" in captured.err
    assert "farna-control restore" in captured.err


def test_saq_children_gated_on_migration_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The SAQ specs registered by the entry carry the head-readiness gate."""
    registered: dict[str, object] = {}

    class RecordingSupervisor:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.children: dict[str, object] = {}
            self.degraded_reason = None

        def add(self, spec: object) -> None:
            registered[spec.name] = spec

        def start(self, start_monitor: bool = True) -> None:
            pass

        def start_monitor(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

        def request_stop(self) -> None:
            pass

        def monitor_thread_alive(self) -> bool:
            return True

    import farna.db.health_checks as health_module
    import farna.launcher.supervisor as supervisor_mod

    class FakeLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FakeLock)
    monkeypatch.setattr(supervisor_mod, "Supervisor", RecordingSupervisor)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.setattr(supervisor_mod, "knobs_from_env", lambda: supervisor_mod.SupervisorKnobs(tick_seconds=1000.0))
    head_calls = {"n": 0}

    async def fake_head(engine: object, alembic_ini: object = None) -> bool:
        head_calls["n"] += 1
        return True

    monkeypatch.setattr(health_module, "db_is_at_migration_head", fake_head)
    monkeypatch.setattr(entry_module, "_head_check_engine", lambda settings: object())

    _install_boot_mocks(monkeypatch, [], mock_saq=False)
    run_start(tmp_path / "data", serve=lambda host, port, ev: None)
    for name in ("saq-runs", "saq-runs-2", "saq-system"):
        spec = registered[name]
        condition = spec.start_condition
        assert condition() is True
        child_env = spec.env_builder({})
        assert child_env["SECRET_KEY"] == "a" * 32
        assert child_env["FERNET_KEY"] == FERNET_KEY
        argv = spec.argv_builder()
        assert argv[0] == sys.executable
        assert argv[1] == "-B"
        assert argv[2] == "-m"

    assert head_calls["n"] == 1


def _fake_clock(start: float = 0.0):
    class Clock:
        def __init__(self) -> None:
            self.now = start

        def __call__(self) -> float:
            return self.now

        def advance(self, delta: float) -> None:
            self.now += delta

    return Clock()


def test_saq_gate_reopens_when_the_first_tick_sees_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """A False first answer must NOT be memoized — the gate re-opens next tick.

    Regression: the old gate cached the FIRST db_is_at_migration_head result
    unconditionally, so on a fresh install (migrations still running in the
    lifespan) the API served forever with zero SAQ workers.
    """
    import farna.db.health_checks as health_module
    from farna.launcher.supervisor import Supervisor, SupervisorKnobs

    migrated = {"value": False}
    calls: list[int] = []

    async def fake_head(engine: object, alembic_ini: object = None) -> bool:
        calls.append(1)
        return migrated["value"]

    monkeypatch.setattr(health_module, "db_is_at_migration_head", fake_head)
    monkeypatch.setattr(entry_module, "_head_check_engine", lambda settings: object())

    clock = _fake_clock()
    spawned: list[list[str]] = []

    def spawn(argv: list[str], env: dict[str, str] | None) -> object:
        spawned.append(argv)
        return FakeProc()

    supervisor = Supervisor(
        SupervisorKnobs(tick_seconds=0.01, restart_backoff_initial=0.01, restart_backoff_max=0.02),
        spawner=spawn,
        clock=clock,
        sleep=lambda _s: None,
    )
    entry_module._add_saq_children(supervisor, settings=object(), composed={})
    supervisor.tick()  # migrations still running → gate False → nothing spawns
    assert not spawned
    migrated["value"] = True
    clock.advance(0.02)
    supervisor.tick()  # the gate was RE-ASKED (False not memoized) → now True → spawn
    assert len(spawned) == 3
    assert len(calls) >= 3  # a False answer is re-evaluated, never cached


def test_saq_children_receive_saq_web_auth_and_resolved_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.db.health_checks as health_module
    from farna.launcher.supervisor import Supervisor, SupervisorKnobs

    async def fake_head(engine: object, alembic_ini: object = None) -> bool:
        return True

    monkeypatch.setattr(health_module, "db_is_at_migration_head", fake_head)
    monkeypatch.setattr(entry_module, "_head_check_engine", lambda settings: object())
    captured: list[tuple[list[str], dict[str, str]]] = []

    def spawn(argv: list[str], env: dict[str, str] | None) -> object:
        captured.append((list(argv), dict(env or {})))
        return FakeProc()

    supervisor = Supervisor(
        SupervisorKnobs(tick_seconds=0.01, restart_backoff_initial=0.01, restart_backoff_max=0.02),
        spawner=spawn,
        clock=_fake_clock(),
        sleep=lambda _s: None,
    )
    composed = {"SAQ_AUTH_USERNAME": "admin", "SAQ_AUTH_PASSWORD": "saq-secret", "SECRET_KEY": "persisted-secret"}
    entry_module._add_saq_children(supervisor, settings=object(), composed=composed)
    supervisor.tick()

    assert len(captured) == 3
    by_index: dict[str, dict[str, str]] = {}
    system_envs: list[dict[str, str]] = []
    for argv, env in captured:
        if argv[-1] == "farna.core.saq_worker":
            system_envs.append(env)
        else:
            by_index[env["SAQ_RUNS_WORKER_INDEX"]] = env
    assert set(by_index) == {"0", "1"}
    assert len(system_envs) == 1
    system_env = system_envs[0]
    for env in (by_index["0"], by_index["1"], system_env):
        assert env["SAQ_AUTH_USERNAME"] == "admin"
        assert env["SAQ_AUTH_PASSWORD"] == "saq-secret"
        assert env["SECRET_KEY"] == "persisted-secret"
        assert env["SAQ_WORKER_DB_POOL_SIZE"] == "20"
    for env in (by_index["0"], by_index["1"]):
        assert env["SAQ_RUNS_WORKER_COUNT"] == "2"
    assert by_index["0"]["SAQ_RUNS_WORKER_INDEX"] == "0"
    assert by_index["1"]["SAQ_RUNS_WORKER_INDEX"] == "1"
    assert "SAQ_RUNS_WORKER_COUNT" not in system_env
    assert "SAQ_RUNS_WORKER_INDEX" not in system_env


def test_run_probe_command_maps_missing_binary_to_unavailable(tmp_path: Path) -> None:
    from farna.launcher.supervisor import ProbeOutcome

    missing = tmp_path / "no-such-binary"
    outcome = entry_module._run_probe_command([str(missing)])
    assert outcome is ProbeOutcome.UNAVAILABLE


def test_run_probe_command_maps_timeout_to_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess

    from farna.launcher.supervisor import ProbeOutcome

    def raise_timeout(argv: list[str], **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    outcome = entry_module._run_probe_command([str(tmp_path / "probe")])
    assert outcome is ProbeOutcome.UNAVAILABLE


def test_verify_bundled_binaries_names_the_missing_ones(tmp_path: Path) -> None:
    from farna.launcher.entry import BootError

    with pytest.raises(BootError, match=r"--bin-dir"):
        entry_module._verify_bundled_binaries(tmp_path)
    with pytest.raises(BootError) as excinfo:
        entry_module._verify_bundled_binaries(tmp_path)
    assert str(tmp_path) in str(excinfo.value)
    assert "postgres" in str(excinfo.value)


def test_verify_bundled_binaries_passes_when_all_present(tmp_path: Path) -> None:
    from farna.launcher.initdb import _binary

    for name in entry_module.REQUIRED_BUNDLED_BINARIES:
        Path(_binary(tmp_path, name)).write_text("", encoding="utf-8")
    assert entry_module._verify_bundled_binaries(tmp_path) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX boot dispatch")
def test_macos_is_not_refused_at_boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """darwin now boots: run_start dispatches instead of raising the old refusal.

    The supervisor's platform seam supplies the child-death identity from
    libproc, so the boot path must reach the foreground runner. The runner is
    stubbed here — this test owns the refusal seam, not the boot.
    """
    dispatched: list[Path] = []

    def _stub_foreground(data_dir: Path, **_kwargs: object) -> int:
        dispatched.append(data_dir)
        return 0

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(entry_module, "_run_foreground", _stub_foreground)
    assert run_start(tmp_path / "data") == 0
    assert dispatched == [tmp_path / "data"]


def test_bundled_children_get_allowlisted_environments() -> None:
    """postgres/redis inherit ONLY PATH/HOME/locale/tmp — never the full env."""
    base = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": "/tmp",
        "SECRET_TOKEN": "operator-secret",
        "HTTP_PROXY": "http://proxy:3128",
        "REDIS_URL": "redis://somewhere",
    }
    env = entry_module._bundled_service_env(base)
    assert env == {"PATH": "/usr/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TMPDIR": "/tmp"}


def test_postgres_and_redis_children_use_the_allowlist() -> None:
    """The ChildSpec env_builders actually delegate to the allowlist."""
    pg_child = entry_module._postgres_child(LauncherStateLike(), Path("/pgdata"), Path("/bin"), SupervisorKnobsLike())
    redis_child = entry_module._redis_child(LauncherStateLike(), SecretsLike(), Path("/bin"), Path("/data"))
    base = {"PATH": "/usr/bin", "SECRET_TOKEN": "x"}
    assert pg_child.env_builder(base) == {"PATH": "/usr/bin"}
    assert redis_child.env_builder(base) == {"PATH": "/usr/bin"}


class LauncherStateLike:
    postgres_port = 15432
    redis_port = 16379


class SupervisorKnobsLike:
    pg_fast_shutdown_timeout = 15.0


class SecretsLike:
    redis_password = "pw"


# ---------------------------------------------------------------------------
# Detach + helpers
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fork mechanics")
def test_detach_forks_twice_and_setsid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    forks: list[int] = []

    def fake_fork() -> int:
        forks.append(1)
        return 0  # always the child (grandchild path: no waitpid on a fake pid)

    monkeypatch.setattr(os, "fork", fake_fork)
    monkeypatch.setattr(os, "setsid", lambda: None)
    redirected: list[Path] = []
    monkeypatch.setattr(entry_module, "_redirect_stdio", lambda log: redirected.append(log))

    def fake_run_foreground(
        data_dir: Path,
        *,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        serve=None,
        ready_fd: int | None = None,
    ) -> int:
        return 7

    monkeypatch.setattr(entry_module, "_run_foreground", fake_run_foreground)
    code = run_start(tmp_path / "data", detach=True)
    assert code == 7
    assert len(forks) == 2
    assert redirected == [tmp_path / "data" / "launcher.log"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fork mechanics")
def test_detach_failure_is_signalled_through_the_handshake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A failed detached boot must surface, never report silent success."""
    forks: list[int] = []

    def fake_fork() -> int:
        forks.append(1)
        return 0

    monkeypatch.setattr(os, "fork", fake_fork)
    monkeypatch.setattr(os, "setsid", lambda: None)
    monkeypatch.setattr(entry_module, "_redirect_stdio", lambda log: None)

    def failing_run_foreground(
        data_dir: Path,
        *,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        serve=None,
        ready_fd: int | None = None,
    ) -> int:
        raise BootError("bundled binaries not found at /nowhere - pass --bin-dir")

    monkeypatch.setattr(entry_module, "_run_foreground", failing_run_foreground)
    code = run_start(tmp_path / "data", detach=True)
    assert code == 1
    err = capsys.readouterr().err
    assert "bundled binaries not found" in err
    # FAR-3029: a detached failure names the ABSOLUTE launcher log and the
    # `farna-control logs` command.
    assert str(tmp_path / "data" / entry_module.LAUNCHER_LOG_FILENAME) in err
    assert "farna-control logs" in err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fork mechanics")
def test_detach_system_exit_propagates_but_still_logs_the_cause(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A pre-ready SystemExit keeps its semantics AND the operator diagnostic."""
    monkeypatch.setattr(os, "fork", lambda: 0)
    monkeypatch.setattr(os, "setsid", lambda: None)
    monkeypatch.setattr(entry_module, "_redirect_stdio", lambda log: None)

    def exiting_run_foreground(
        data_dir: Path,
        *,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        serve=None,
        ready_fd: int | None = None,
    ) -> int:
        raise SystemExit(3)

    monkeypatch.setattr(entry_module, "_run_foreground", exiting_run_foreground)
    with pytest.raises(SystemExit) as exc_info:
        run_start(tmp_path / "data", detach=True)
    assert exc_info.value.code == 3
    err = capsys.readouterr().err
    assert "detached boot failed" in err
    assert "3" in err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe mechanics")
def test_detach_handshake_reader_parses_outcomes() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"ready\n")
        assert entry_module._await_detached_handshake(read_fd) is None
    finally:
        os.close(read_fd)
        os.close(write_fd)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"failed: boom\n")
        outcome = entry_module._await_detached_handshake(read_fd)
        assert outcome is not None
        assert "boom" in outcome
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe mechanics")
def test_detach_handshake_eof_reports_launcher_log_hint() -> None:
    read_fd, write_fd = os.pipe()
    os.close(write_fd)  # the grandchild died without a word
    try:
        outcome = entry_module._await_detached_handshake(read_fd)
    finally:
        os.close(read_fd)
    assert outcome is not None
    assert "launcher.log" in outcome


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refusal seam")
def test_detach_refused_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(BootError, match=r"TODO\(P3\)"):
        run_start(tmp_path / "data", detach=True)


def test_default_data_dir_is_posix_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    if sys.platform == "win32":
        # Windows resolves through the platform seam (LOCALAPPDATA, per-user;
        # FAR-3121 / ADR 031 D9) and only translates a missing LOCALAPPDATA into
        # BootError; the XDG contract below is POSIX-only.
        monkeypatch.setenv("LOCALAPPDATA", str(home / "localappdata-test"))
        assert default_data_dir() == home / "localappdata-test" / "Farna Control" / "data"
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        with pytest.raises(BootError, match="LOCALAPPDATA is required"):
            default_data_dir()
        return
    # This asserts the LINUX XDG branch; darwin (Application Support) has its
    # own test below. Pin the platform so the test is hermetic on a macOS host.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "xdg-test"))
    assert default_data_dir() == home / "xdg-test" / "farna-control" / "data"
    monkeypatch.delenv("XDG_DATA_HOME")
    expected = home / ".local" / "share" / "farna-control" / "data"
    assert default_data_dir() == expected


def test_default_data_dir_translates_a_platform_refusal_into_boot_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform seam owns the native policy; entry only reports it as BootError.

    Driven through the platform module's own seam so the translation executes on
    every host (the Windows LOCALAPPDATA refusal is a Windows-only state).
    """
    from farna.launcher import platform as platform_module

    def _refuse() -> Path:
        raise platform_module.LauncherPlatformError("LOCALAPPDATA is required for the Windows native launcher")

    monkeypatch.setattr(platform_module, "default_data_dir", _refuse)

    with pytest.raises(BootError, match="LOCALAPPDATA is required") as excinfo:
        default_data_dir()
    assert isinstance(excinfo.value.__cause__, platform_module.LauncherPlatformError)


def test_resolve_bin_dir_param_env_and_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(entry_module.BUNDLED_BIN_DIR_ENV, raising=False)
    explicit = tmp_path / "bin"
    assert resolve_bin_dir(explicit) == explicit
    monkeypatch.setenv(entry_module.BUNDLED_BIN_DIR_ENV, str(tmp_path / "from-env"))
    assert resolve_bin_dir() == tmp_path / "from-env"
    monkeypatch.delenv(entry_module.BUNDLED_BIN_DIR_ENV)
    assert resolve_bin_dir() == Path(sys.prefix) / "bundled" / "bin"


def test_redis_server_argv_never_carries_the_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The password lives in the 0600 conf file — NEVER on the argv (cmdline)."""
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    password = "sekrit-redis-pw"
    argv = entry_module._redis_server_argv(tmp_path, 16379, password, tmp_path)
    assert Path(argv[0]).name.startswith("redis-server")
    assert password not in " ".join(argv)
    assert len(argv) == 2
    conf_path = Path(argv[1])
    assert conf_path.parent == tmp_path
    content = conf_path.read_text(encoding="utf-8")
    assert f"requirepass {password}" in content
    assert "port 16379" in content
    assert "bind 127.0.0.1" in content
    if os.name == "posix":
        mode = conf_path.stat().st_mode & 0o777
        assert mode == 0o600


def test_redis_server_argv_keeps_the_absolute_config_path_on_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """POSIX behaviour is unchanged: argv[1] is the absolute config path."""
    posix_conf = tmp_path / ".redis-conf-abc123"
    monkeypatch.setattr(entry_module, "_write_redis_conf", lambda *_args, **_kwargs: posix_conf)
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)

    argv = entry_module._redis_server_argv(tmp_path, 16379, "pw", tmp_path)

    assert argv[1] == str(posix_conf)
    assert Path(argv[1]).is_absolute()


def test_redis_child_spawns_in_the_data_dir_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2323: Windows gives the Redis child the data dir as its cwd.

    The relative config name is only openable because the child is spawned
    there; the pair (cwd, relative argv[1]) is what the MSYS2 runtime resolves.
    """
    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    from tests.unit.launcher.test_win_acl import install_fake_win_acl

    install_fake_win_acl(monkeypatch)

    child = entry_module._redis_child(LauncherStateLike(), SecretsLike(), tmp_path, tmp_path)

    assert child.cwd_builder is not None
    assert Path(child.cwd_builder()) == tmp_path
    argv = child.argv_builder()
    assert Path(argv[1]).name == argv[1]
    assert SecretsLike.redis_password not in " ".join(argv)


def test_redis_child_keeps_the_launcher_cwd_on_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """POSIX spawning is unchanged: no cwd override, absolute config path."""
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)

    child = entry_module._redis_child(LauncherStateLike(), SecretsLike(), tmp_path, tmp_path)

    assert child.cwd_builder is None
    argv = child.argv_builder()
    assert Path(argv[1]).parent == tmp_path


def test_redis_conf_uses_a_relative_dir_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2323: the same MSYS2 runtime cannot open an absolute `dir` either.

    With the child spawned in the data dir, the relative ``redis`` directory
    resolves there under the native cwd.
    """
    from tests.unit.launcher.test_win_acl import install_fake_win_acl

    monkeypatch.setattr(platform_module, "is_windows", lambda: True)
    install_fake_win_acl(monkeypatch)

    conf_path = entry_module._write_redis_conf(tmp_path, 16379, "pw")

    lines = conf_path.read_text(encoding="utf-8").splitlines()
    dir_lines = [line for line in lines if line.startswith("dir ")]
    assert dir_lines == [f'dir "{entry_module.REDIS_DIR_NAME}"']
    assert (tmp_path / entry_module.REDIS_DIR_NAME).is_dir()


def test_redis_conf_is_swept_with_sigkill_debris(tmp_path: Path) -> None:
    from farna.launcher.supervisor import REDIS_CONF_PREFIX, reconcile_orphans

    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    entry_module._redis_server_argv(tmp_path, 16379, "pw", tmp_path)
    stale = tmp_path / f"{REDIS_CONF_PREFIX}deadbeef"
    stale.write_text("requirepass stale", encoding="utf-8")
    reconcile_orphans(pgdata)
    stale_conf = [p for p in tmp_path.iterdir() if p.name.startswith(REDIS_CONF_PREFIX)]
    assert not stale_conf


# ---------------------------------------------------------------------------
# Terminal degraded gate: refusal, resume, post-upgrade context (FAR-674)
# ---------------------------------------------------------------------------


def _write_degraded_record(
    data_dir: Path,
    *,
    reason: str = "child 'postgres' crashed 5 times",
    post_upgrade: bool = False,
    pre_upgrade_snapshot: str | None = None,
) -> Path:
    from farna.launcher.supervisor import DEGRADED_FILENAME, write_degraded_record

    data_dir.mkdir(parents=True, exist_ok=True)
    degraded_path = data_dir / DEGRADED_FILENAME
    record: dict[str, object] = {
        "schema_version": 1,
        "degraded_at": 1720000000.0,
        "reason": reason,
        "crashes": [{"child": "postgres", "exit_code": 7, "at": 1720000000.0, "backtrace": "Traceback..."}],
    }
    if post_upgrade:
        record["post_upgrade"] = True
    if pre_upgrade_snapshot is not None:
        record["pre_upgrade_snapshot"] = pre_upgrade_snapshot
    write_degraded_record(degraded_path, record)
    return degraded_path


def test_terminal_degraded_refuses_a_normal_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A normal start refuses with the persisted reason + the resume path."""
    import farna.launcher.supervisor as supervisor_mod

    class FakeLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FakeLock)
    data_dir = tmp_path / "data"
    _write_degraded_record(data_dir)
    with pytest.raises(BootError, match="TERMINAL DEGRADED") as excinfo:
        run_start(data_dir)
    message = str(excinfo.value)
    assert "postgres" in message
    assert "--clear-degraded" in message
    assert "farna-control clear-degraded" in message


def test_post_upgrade_degraded_refusal_carries_snapshot_guidance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    class FakeLock:
        def __init__(self, data_dir: Path, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            pass

        def release(self) -> None:
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FakeLock)
    data_dir = tmp_path / "data"
    # The degrade happened within the upgrade window: the persisted record
    # carries the post-upgrade context (attached at degrade time).
    _write_degraded_record(data_dir, post_upgrade=True, pre_upgrade_snapshot="/backups/pre-upgrade")
    with pytest.raises(BootError) as excinfo:
        run_start(data_dir)
    message = str(excinfo.value)
    assert "upgrade watch window" in message
    assert "/backups/pre-upgrade" in message
    assert "farna-control restore" in message


def test_clear_degraded_resumes_the_boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`--clear-degraded` removes the record and the boot proceeds normally."""
    from farna.launcher.supervisor import DEGRADED_FILENAME, read_degraded_record

    order: list[str] = []
    _install_boot_mocks(monkeypatch, order)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    data_dir = tmp_path / "data"
    _write_degraded_record(data_dir)
    code = run_start(data_dir, clear_degraded=True, serve=lambda host, port, ev: None)
    assert code == 0
    assert read_degraded_record(data_dir / DEGRADED_FILENAME) is None
    assert "lock-acquired" in order


def test_upgrade_context_provider_attaches_fields_inside_the_window(
    tmp_path: Path,
) -> None:

    marker_path = tmp_path / "upgrade.json"
    no_marker = entry_module._upgrade_context_provider(marker_path, lambda: 10_000.0, window_seconds=600.0)
    assert not no_marker()

    marker_path.write_text('{"upgraded_at": 9500.0, "pre_upgrade_snapshot": "/snap"}', encoding="utf-8")
    provider = entry_module._upgrade_context_provider(marker_path, lambda: 10_000.0, window_seconds=600.0)
    assert provider() == {"post_upgrade": True, "pre_upgrade_snapshot": "/snap"}

    outside = entry_module._upgrade_context_provider(marker_path, lambda: 10_500.0, window_seconds=600.0)
    assert not outside()

    marker_path.write_text('{"no_timestamp": true}', encoding="utf-8")
    assert not provider()


# ---------------------------------------------------------------------------
# _await_health paths
# ---------------------------------------------------------------------------


def test_await_health_shutdown_requested() -> None:
    from farna.launcher.entry import BootError, _await_health

    stop = threading.Event()
    stop.set()
    with pytest.raises(BootError, match="shutdown requested"):
        _await_health(
            {"pg": lambda: True},
            timeout=10.0,
            interval=0.1,
            stop=stop,
        )


def test_await_health_probe_error() -> None:
    from farna.launcher.entry import _await_health

    stop = threading.Event()
    calls = {"n": 0}

    def broken_probe():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("probe exploded")
        return True

    _await_health(
        {"pg": broken_probe},
        timeout=10.0,
        interval=0.01,
        stop=stop,
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert calls["n"] >= 2


def test_await_health_timeout() -> None:
    from farna.launcher.entry import BootError, _await_health

    stop = threading.Event()
    tick = {"t": 0.0}

    def advancing_clock():
        tick["t"] += 100.0
        return tick["t"]

    with pytest.raises(BootError, match="failed to become healthy"):
        _await_health(
            {"pg": lambda: False},
            timeout=10.0,
            interval=0.01,
            stop=stop,
            clock=advancing_clock,
            sleep=lambda _: None,
        )


def test_await_health_propagates_probe_outcome_healthy() -> None:
    from farna.launcher.entry import _await_health
    from farna.launcher.supervisor import ProbeOutcome

    stop = threading.Event()
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return ProbeOutcome.HEALTHY

    _await_health(
        {"pg": probe},
        timeout=10.0,
        interval=0.01,
        stop=stop,
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert calls["n"] >= 1


# ---------------------------------------------------------------------------
# _run_probe_command paths
# ---------------------------------------------------------------------------


def test_run_probe_command_oserror_returns_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from farna.launcher.supervisor import ProbeOutcome

    def raise_oserror(argv, **kwargs):
        raise OSError("no such device")

    monkeypatch.setattr(subprocess, "run", raise_oserror)
    assert entry_module._run_probe_command(["/probe"]) is ProbeOutcome.UNAVAILABLE


def test_run_probe_command_nonzero_return_is_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def failing_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, b"", b"error")

    monkeypatch.setattr(subprocess, "run", failing_run)
    assert entry_module._run_probe_command(["/probe"]) is False


def test_run_probe_command_zero_without_expect_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def ok_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"ok\n", b"")

    monkeypatch.setattr(subprocess, "run", ok_run)
    assert entry_module._run_probe_command(["/probe"]) is True


def test_run_probe_command_expect_found(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def ok_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"PONG\n", b"")

    monkeypatch.setattr(subprocess, "run", ok_run)
    assert entry_module._run_probe_command(["/probe"], expect="PONG") is True


def test_run_probe_command_expect_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def ok_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"HELLO\n", b"")

    monkeypatch.setattr(subprocess, "run", ok_run)
    result = entry_module._run_probe_command(["/probe"], expect="PONG")
    assert result is False


# ---------------------------------------------------------------------------
# _boot_failure_message FileNotFoundError
# ---------------------------------------------------------------------------


def test_boot_failure_message_file_not_found() -> None:
    msg = entry_module._boot_failure_message(FileNotFoundError("No such file or directory"), Path("/bundled/bin"))
    assert "--bin-dir" in msg
    assert "bundled binaries" in msg


def test_boot_failure_message_generic() -> None:
    msg = entry_module._boot_failure_message(RuntimeError("connection refused"), Path("/bin"))
    assert msg == "connection refused"


def test_boot_failure_message_empty_str() -> None:
    msg = entry_module._boot_failure_message(RuntimeError(""), Path("/bin"))
    # Should fall back to repr
    assert "RuntimeError" in msg


# ---------------------------------------------------------------------------
# _post_upgrade_guidance paths
# ---------------------------------------------------------------------------


def test_post_upgrade_guidance_no_snapshot() -> None:
    record = {"post_upgrade": True}
    guidance = entry_module._post_upgrade_guidance(record)
    assert "No pre-upgrade snapshot" in guidance


def test_post_upgrade_guidance_not_dict() -> None:
    assert not entry_module._post_upgrade_guidance(None)
    assert not entry_module._post_upgrade_guidance("string")


def test_post_upgrade_guidance_no_post_upgrade() -> None:
    assert not entry_module._post_upgrade_guidance({"reason": "x"})


# ---------------------------------------------------------------------------
# _prepare_database_env paths
# ---------------------------------------------------------------------------


def test_prepare_database_env_with_admin_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # `_prepare_database_env` writes the REAL process environment, so the value
    # must be recorded for restoration: leaking it left `DATABASE_ADMIN_URL`
    # pointing at a test URL for every later test in the same pytest process
    # (which silently retargeted the restore tests). `setenv` BEFORE the write
    # is what registers that undo — `delenv(..., raising=False)` on an absent
    # key registers nothing, which let the value leak into a later suite's
    # `_resolve_url(None)` when both suites ran in one process.
    monkeypatch.setenv("DATABASE_ADMIN_URL", "")
    entry_module._prepare_database_env({"DATABASE_ADMIN_URL": "postgresql://admin/db"})
    assert os.environ.get("DATABASE_ADMIN_URL") == "postgresql://admin/db"


def test_prepare_database_env_with_system_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Same real-environment write, same restoration requirement.
    monkeypatch.setenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", "")
    entry_module._prepare_database_env({"FARNA_CONTROL_SYSTEM_DATABASE_URL": "postgresql://sys/db"})
    assert os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL") == "postgresql://sys/db"


def test_prepare_database_env_missing_keys() -> None:
    result = entry_module._prepare_database_env({})
    assert result is None


# ---------------------------------------------------------------------------
# _upgrade_context_provider: no marker, expired, and non-numeric upgraded_at
# ---------------------------------------------------------------------------


def test_upgrade_context_provider_no_marker(tmp_path: Path) -> None:
    provider = entry_module._upgrade_context_provider(tmp_path / "upgrade.json", lambda: 1000.0, window_seconds=600.0)
    assert not provider()


def test_upgrade_context_provider_expired(tmp_path: Path) -> None:
    path = tmp_path / "upgrade.json"
    path.write_text('{"upgraded_at": 100.0}', encoding="utf-8")
    provider = entry_module._upgrade_context_provider(path, lambda: 10000.0, window_seconds=600.0)
    assert not provider()


def test_upgrade_context_provider_non_numeric_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "upgrade.json"
    path.write_text('{"upgraded_at": "not-a-number"}', encoding="utf-8")
    provider = entry_module._upgrade_context_provider(path, lambda: 1000.0, window_seconds=600.0)
    assert not provider()


def test_upgrade_context_provider_bool_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "upgrade.json"
    path.write_text('{"upgraded_at": true}', encoding="utf-8")
    provider = entry_module._upgrade_context_provider(path, lambda: 1000.0, window_seconds=600.0)
    assert not provider()


def test_upgrade_context_provider_no_snapshot_string(tmp_path: Path) -> None:
    path = tmp_path / "upgrade.json"
    path.write_text('{"upgraded_at": 9500.0, "pre_upgrade_snapshot": 123}', encoding="utf-8")
    provider = entry_module._upgrade_context_provider(path, lambda: 10000.0, window_seconds=600.0)
    result = provider()
    assert result.get("post_upgrade") is True
    assert "pre_upgrade_snapshot" not in result


# ---------------------------------------------------------------------------
# _serve_watch paths
# ---------------------------------------------------------------------------


def test_serve_watch_already_exiting_returns_without_touching_force_exit() -> None:
    class WriteCountingServer:
        """``should_exit`` counts writes so the early return is observable."""

        def __init__(self) -> None:
            self._should_exit = True
            self.should_exit_writes = 0
            self.force_exit = False

        @property
        def should_exit(self) -> bool:
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self.should_exit_writes += 1
            self._should_exit = value

    stop = threading.Event()
    force = threading.Event()
    stop.set()
    server = WriteCountingServer()
    entry_module._serve_watch(server, stop, force)
    # Early return: should_exit was already True so it must NOT be reassigned
    # (write count stays 0) and force_exit must never be touched.
    assert server.should_exit_writes == 0
    assert force.is_set() is False


def test_serve_watch_force_exit() -> None:
    class FakeServer:
        def __init__(self):
            self.should_exit = False
            self.force_exit = False

    server = FakeServer()
    stop = threading.Event()
    force = threading.Event()
    stop.set()
    force.set()
    entry_module._serve_watch(server, stop, force)
    assert server.force_exit is True


# ---------------------------------------------------------------------------
# _bundled_service_env with empty base
# ---------------------------------------------------------------------------


def test_bundled_service_env_empty_base() -> None:
    assert not entry_module._bundled_service_env({})


# ---------------------------------------------------------------------------
# default_data_dir XDG path
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX default_data_dir")
def test_default_data_dir_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", "/custom/xdg")
    assert entry_module.default_data_dir() == Path("/custom/xdg/farna-control/data")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX default_data_dir")
def test_default_data_dir_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")  # this asserts the Linux XDG branch
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    expected = tmp_path / ".local" / "share" / "farna-control" / "data"
    assert entry_module.default_data_dir() == expected


def test_default_data_dir_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    expected_default = Path.home() / "Library" / "Application Support" / "Farna Control" / "data"
    assert entry_module.default_data_dir() == expected_default

    monkeypatch.setenv("XDG_DATA_HOME", "/custom/xdg")
    assert entry_module.default_data_dir() == Path("/custom/xdg/farna-control/data")


# ---------------------------------------------------------------------------
# _load_or_init_state: fresh state (no existing state.json)
# ---------------------------------------------------------------------------


def test_load_or_init_state_fresh(tmp_path: Path) -> None:
    """When state.json doesn't exist, creates a fresh state."""
    import farna.launcher.state as state_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = type("S", (), {"state_hmac_key": bytes(range(32))})()
    state = entry_module._load_or_init_state(data_dir, secrets, state_mod)
    assert state.postgres_port > 0
    assert (data_dir / "state.json").exists()


def test_load_or_init_state_existing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """When state.json exists and every port is free, it loads unchanged (no rewrite)."""
    import farna.launcher.state as state_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = type("S", (), {"state_hmac_key": bytes(range(32))})()
    # Create an initial state
    fresh = state_mod.initial_state()
    state_mod.save_state(fresh, data_dir / "state.json", secrets.state_hmac_key)
    loaded = entry_module._load_or_init_state(data_dir, secrets, state_mod)
    assert loaded.postgres_port == fresh.postgres_port
    # FAR-3027: the no-change branch is silent and does not rewrite state.json.
    assert not capsys.readouterr().err


def test_load_or_init_state_reconciles_a_port_taken_after_first_boot(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """FAR-3027: a stored port a later listener holds is re-picked and re-saved."""
    import socket as socket_module

    import farna.launcher.state as state_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    secrets = type("S", (), {"state_hmac_key": bytes(range(32))})()
    state_path = data_dir / state_mod.STATE_FILENAME
    busy = state_mod.find_free_port(state_mod.DEFAULT_POSTGRES_PORT)
    holder = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    holder.bind(("127.0.0.1", busy))
    holder.listen(1)
    try:
        stored = state_mod.LauncherState(
            postgres_port=busy,
            redis_port=state_mod.DEFAULT_REDIS_PORT,
            api_port=state_mod.DEFAULT_API_PORT,
            last_backup_at="2026-01-01T00:00:00Z",
        )
        state_mod.save_state(stored, state_path, secrets.state_hmac_key)

        reconciled = entry_module._load_or_init_state(data_dir, secrets, state_mod)

        assert reconciled.postgres_port != busy
        # The reconciled (HMAC-signed) state is what every later boot reads.
        persisted = state_mod.load_state(state_path, secrets.state_hmac_key)
        assert persisted == reconciled
        assert persisted.last_backup_at == "2026-01-01T00:00:00Z"
        assert f"postgres {busy}->{reconciled.postgres_port}" in capsys.readouterr().err
    finally:
        holder.close()


# ---------------------------------------------------------------------------
# _await_health: all healthy from the start
# ---------------------------------------------------------------------------


def test_await_health_all_healthy_immediately() -> None:
    from farna.launcher.entry import _await_health

    stop = threading.Event()
    calls = {"n": 0}

    def pg():
        calls["n"] += 1
        return True

    def redis():
        calls["n"] += 1
        return True

    _await_health(
        {"pg": pg, "redis": redis},
        timeout=10.0,
        interval=0.1,
        stop=stop,
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert calls["n"] == 2


def test_await_health_one_at_a_time() -> None:
    from farna.launcher.entry import _await_health

    stop = threading.Event()
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return calls["n"] >= 2

    _await_health(
        {"pg": probe},
        timeout=10.0,
        interval=0.01,
        stop=stop,
        clock=lambda: float(calls["n"]) * 0.01,
        sleep=lambda _: None,
    )
    assert calls["n"] >= 2


# ---------------------------------------------------------------------------
# _await_health: probe returns UNAVAILABLE (not a failure)
# ---------------------------------------------------------------------------


def test_await_health_probe_unavailable_does_not_fail_boot() -> None:
    from farna.launcher.entry import _await_health
    from farna.launcher.supervisor import ProbeOutcome

    stop = threading.Event()
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        if calls["n"] < 3:
            return ProbeOutcome.UNAVAILABLE
        return True

    _await_health(
        {"pg": probe},
        timeout=10.0,
        interval=0.01,
        stop=stop,
        clock=lambda: float(calls["n"]) * 0.01,
        sleep=lambda _: None,
    )
    assert calls["n"] >= 3


# ---------------------------------------------------------------------------
# _await_health: probe returns False (unhealthy, not exception)
# ---------------------------------------------------------------------------


def test_await_health_unhealthy_keeps_waiting() -> None:
    from farna.launcher.entry import _await_health

    stop = threading.Event()
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return calls["n"] >= 3

    _await_health(
        {"pg": probe},
        timeout=10.0,
        interval=0.01,
        stop=stop,
        clock=lambda: float(calls["n"]) * 0.01,
        sleep=lambda _: None,
    )
    assert calls["n"] >= 3


# ---------------------------------------------------------------------------
# _degraded_callback
# ---------------------------------------------------------------------------


def test_degraded_callback_sets_events() -> None:
    from farna.launcher.entry import _degraded_callback, _RunState

    run_state = _RunState()
    callback = _degraded_callback(run_state)
    callback("test reason")
    assert run_state.degraded.is_set()
    assert run_state.serve_stop.is_set()


# ---------------------------------------------------------------------------
# _degraded_exit_message
# ---------------------------------------------------------------------------


def test_degraded_exit_message_without_post_upgrade(tmp_path: Path) -> None:
    from farna.launcher.supervisor import write_degraded_record

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    degraded_path = data_dir / "degraded.json"
    write_degraded_record(degraded_path, {"reason": "crash cap", "crashes": []})
    msg = entry_module._degraded_exit_message("crash cap", degraded_path, data_dir)
    assert "launcher degraded" in msg
    assert "--clear-degraded" in msg


def test_degraded_exit_message_with_post_upgrade(tmp_path: Path) -> None:
    from farna.launcher.supervisor import write_degraded_record

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    degraded_path = data_dir / "degraded.json"
    write_degraded_record(
        degraded_path,
        {"reason": "crash", "crashes": [], "post_upgrade": True, "pre_upgrade_snapshot": "/snap"},
    )
    msg = entry_module._degraded_exit_message("crash", degraded_path, data_dir)
    assert "upgrade watch window" in msg


# ---------------------------------------------------------------------------
# _degraded_refusal_message
# ---------------------------------------------------------------------------


def test_degraded_refusal_message_with_timestamp(tmp_path: Path) -> None:
    record = {
        "reason": "cap",
        "degraded_at": 1720000000.0,
        "crashes": [],
    }
    msg = entry_module._degraded_refusal_message(record, tmp_path / "degraded.json", tmp_path / "data")
    assert "TERMINAL DEGRADED" in msg
    assert "2024" in msg  # The timestamp should be formatted


def test_degraded_refusal_message_without_timestamp(tmp_path: Path) -> None:
    record = {"reason": "cap", "crashes": []}
    msg = entry_module._degraded_refusal_message(record, tmp_path / "degraded.json", tmp_path / "data")
    assert "TERMINAL DEGRADED" in msg


# ---------------------------------------------------------------------------
# _post_upgrade_guidance: with snapshot
# ---------------------------------------------------------------------------


def test_post_upgrade_guidance_with_snapshot() -> None:
    record = {"post_upgrade": True, "pre_upgrade_snapshot": "/backups/snap"}
    guidance = entry_module._post_upgrade_guidance(record)
    assert "pre-upgrade snapshot" in guidance
    assert "/backups/snap" in guidance


# ---------------------------------------------------------------------------
# _RunState.install_signal_handlers
# ---------------------------------------------------------------------------


def test_run_state_install_signal_handlers_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    # Linux has no SIGBREAK; inject a stand-in so the Windows branch is exercised
    # on every host, and capture registrations instead of touching real signals.
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    registered: dict[int, Callable[[int, object], None]] = {}

    def _fake_signal(signum: int, handler: Callable[[int, object], None]) -> None:
        registered[signum] = handler

    monkeypatch.setattr(entry_module.signal, "signal", _fake_signal)

    state = entry_module._RunState()
    state.install_signal_handlers()

    # BOTH a direct console Ctrl-C (SIGINT) and the C launcher's forwarded
    # Ctrl-Break (SIGBREAK) must be wired to the same ordered-teardown handler.
    # Without the SIGBREAK arm the forwarded event reaches only the default
    # terminator, which kills the process instead of draining the serve loop.
    assert signal.SIGINT in registered
    assert signal.SIGBREAK in registered
    assert registered[signal.SIGINT] is registered[signal.SIGBREAK]

    handler = registered[signal.SIGBREAK]
    handler(signal.SIGBREAK, None)
    assert state.signal_count == 1
    assert state.serve_stop.is_set()
    assert state.shutdown_requested.is_set()
    assert not state.force_exit.is_set()

    # A second Ctrl-Break force-exits, exactly like the POSIX arm.
    handler(signal.SIGBREAK, None)
    assert state.force_exit.is_set()


def test_run_state_install_signal_handlers_on_windows_without_sigbreak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    # A host with no SIGBREAK: getattr returns None, the SIGBREAK arm is skipped
    # and the handler returns before wiring SIGTERM.
    monkeypatch.delattr(signal, "SIGBREAK", raising=False)
    registered: dict[int, Callable[[int, object], None]] = {}

    def _fake_signal(signum: int, handler: Callable[[int, object], None]) -> None:
        registered[signum] = handler

    monkeypatch.setattr(entry_module.signal, "signal", _fake_signal)

    state = entry_module._RunState()
    state.install_signal_handlers()

    assert signal.SIGINT in registered
    assert len(registered) == 1


# ---------------------------------------------------------------------------
# _RunState.stop_monitor
# ---------------------------------------------------------------------------


def test_run_state_stop_monitor_with_no_stopper() -> None:
    state = entry_module._RunState()
    assert state.monitor_stopper is None
    state.stop_monitor()  # Should not raise
    assert state.monitor_stopper is None


def test_run_state_stop_monitor_with_stopper() -> None:
    called: list[bool] = []
    state = entry_module._RunState()
    state.monitor_stopper = lambda: called.append(True)
    state.stop_monitor()
    assert called == [True]


# ---------------------------------------------------------------------------
# _RunState.bind_supervisor
# ---------------------------------------------------------------------------


def test_run_state_bind_supervisor() -> None:
    state = entry_module._RunState()

    class FakeSupervisor:
        def request_stop(self):
            pass

    state.bind_supervisor(FakeSupervisor())
    assert state.monitor_stopper is not None


# ---------------------------------------------------------------------------
# _RunState.signal handling: double Ctrl-C sets force_exit
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="signal handlers not installed on Windows")
def test_run_state_double_signal_sets_force_exit() -> None:
    state = entry_module._RunState()
    # Save original handlers so the pytest process isn't left with our test handlers
    original_sigint = signal.getsignal(signal.SIGINT)
    original_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        state.install_signal_handlers()
        # First signal
        os.kill(os.getpid(), signal.SIGTERM)
        assert state.shutdown_requested.is_set()
        assert not state.force_exit.is_set()
        # Second signal
        os.kill(os.getpid(), signal.SIGTERM)
        assert state.force_exit.is_set()
    finally:
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)


# ---------------------------------------------------------------------------
# _run_foreground: exception handling paths
# ---------------------------------------------------------------------------


def test_run_foreground_generic_exception_wraps_in_boot_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    class FailLock:
        def __init__(self, data_dir, mode="serve"):
            pass

        def acquire(self):
            pass

        def release(self):
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FailLock)
    monkeypatch.setattr(entry_module, "_verify_bundled_binaries", lambda bin_dir: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)

    # Make secrets_file.load_or_create raise a non-BootError
    import farna.launcher.secrets_file as sf_mod

    def exploding_load(path):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(sf_mod, "load_or_create", exploding_load)
    with pytest.raises(BootError, match="unexpected failure"):
        entry_module._run_foreground(tmp_path / "data", bin_dir=tmp_path, serve=None)


def test_run_foreground_boot_error_propagates_directly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    class FailLock:
        def __init__(self, data_dir, mode="serve"):
            pass

        def acquire(self):
            raise BootError("lock refused")

        def release(self):
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FailLock)
    with pytest.raises(BootError, match="lock refused"):
        entry_module._run_foreground(tmp_path / "data", bin_dir=tmp_path, serve=None)


# ---------------------------------------------------------------------------
# _run_foreground: supervisor shutdown fails during error handling
# ---------------------------------------------------------------------------


def test_run_foreground_shutdown_failure_during_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_mod

    class FailLock:
        def __init__(self, data_dir, mode="serve"):
            pass

        def acquire(self):
            pass

        def release(self):
            pass

    monkeypatch.setattr(supervisor_mod, "DataDirLock", FailLock)
    monkeypatch.setattr(entry_module, "_verify_bundled_binaries", lambda bin_dir: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)

    # Make secrets load fail AFTER lock is acquired
    import farna.launcher.secrets_file as sf_mod

    def exploding_load(path):
        raise RuntimeError("boom")

    monkeypatch.setattr(sf_mod, "load_or_create", exploding_load)
    # Should still raise BootError (the original error, not a shutdown error)
    with pytest.raises(BootError, match="boom"):
        entry_module._run_foreground(tmp_path / "data", bin_dir=tmp_path, serve=None)


class TestEnsureAppDatabaseSafety:
    """FAR-922: CREATE DATABASE cannot bind the DB name, so the launcher must
    validate APP_DB_NAME as a SQL identifier before interpolating it."""

    def test_validate_sql_identifier_accepts_grammar_valid_names(self) -> None:
        from farna.launcher.entry import _validate_sql_identifier

        assert _validate_sql_identifier("modulo", "APP_DB_NAME") == "modulo"
        assert _validate_sql_identifier("_priv_db9", "APP_DB_NAME") == "_priv_db9"

    def test_validate_sql_identifier_rejects_hostile_names(self) -> None:
        from farna.launcher.entry import _validate_sql_identifier

        for hostile in ("dup; DROP SCHEMA public", 'dup"; DELETE', "dup-name", "dup d"):
            with pytest.raises(BootError, match="not a safe SQL identifier"):
                _validate_sql_identifier(hostile, "APP_DB_NAME")

    def test_ensure_app_database_refuses_unsafe_name_before_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        import asyncpg

        connects: list[object] = []

        async def _record_connect(*args: object, **kwargs: object) -> object:
            connects.append(args)
            return object()

        monkeypatch.setattr(asyncpg, "connect", _record_connect)
        monkeypatch.setattr(entry_module, "APP_DB_NAME", 'modulo"; DROP SCHEMA public;')
        secrets = SimpleNamespace(postgres_password="pw")
        launcher_state = SimpleNamespace(postgres_port=5432)

        with pytest.raises(BootError, match="not a safe SQL identifier"):
            entry_module._ensure_app_database(launcher_state, secrets)

        assert connects == []

    def test_ensure_app_database_connects_with_explicit_ssl_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-1441: the bundled-cluster root connect carries an EXPLICIT ssl
        value (plaintext for the loopback cluster), never asyncpg's fail-open
        ``prefer`` driver default, and the DSN carries no sslmode param."""
        from types import SimpleNamespace

        import asyncpg

        captured: list[tuple[tuple[object, ...], dict[str, object]]] = []

        class _Conn:
            async def fetchval(self, *_a: object, **_k: object) -> int:
                return 1  # database already exists — no CREATE DATABASE

            async def execute(self, *_a: object, **_k: object) -> str:
                return "OK"

            async def close(self) -> None:
                return None

        async def _record_connect(*args: object, **kwargs: object) -> object:
            captured.append((args, kwargs))
            return _Conn()

        monkeypatch.setattr(asyncpg, "connect", _record_connect)
        # Isolate the CREATE-DATABASE connection: legacy-owner adoption is
        # covered by its own test below and by test_initdb.
        monkeypatch.setattr(entry_module, "_adopt_legacy_owner_role", lambda *_a: False)
        secrets = SimpleNamespace(postgres_password="pw")
        launcher_state = SimpleNamespace(postgres_port=5432)

        entry_module._ensure_app_database(launcher_state, secrets)

        assert len(captured) == 1
        args, kwargs = captured[0]
        assert kwargs["ssl"] is False
        assert "sslmode" not in str(args[0])

    def test_ensure_app_database_connects_as_the_owner_role_not_the_app_role(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FAR-2570: CREATE DATABASE needs the owner role, never the app role.

        ``farna_control_app`` is NOSUPERUSER/NOBYPASSRLS and has no CREATEDB,
        so the bootstrap connection must use the initdb owner role — and the
        composed application URL must not name that same role.
        """
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        import asyncpg

        from farna.db.url_utils import APP_ROLE, OWNER_ROLE
        from farna.launcher.config_source import compose_config
        from farna.launcher.secrets_file import LauncherSecrets
        from farna.launcher.state import LauncherState

        dsn_users: list[str] = []

        class _Conn:
            async def fetchval(self, *_a: object, **_k: object) -> int:
                return 1

            async def execute(self, *_a: object, **_k: object) -> str:
                return "OK"

            async def close(self) -> None:
                return None

        async def _record_connect(dsn: str, **_kwargs: object) -> object:
            dsn_users.append(urlsplit(dsn).username or "")
            return _Conn()

        monkeypatch.setattr(asyncpg, "connect", _record_connect)
        # Isolate the CREATE-DATABASE connection: legacy-owner adoption is
        # covered by its own test below and by test_initdb.
        monkeypatch.setattr(entry_module, "_adopt_legacy_owner_role", lambda *_a: False)
        entry_module._ensure_app_database(
            SimpleNamespace(postgres_port=5432),
            SimpleNamespace(postgres_password="pw"),
        )

        assert dsn_users == [OWNER_ROLE]
        assert dsn_users != [APP_ROLE]

        composed = compose_config(
            LauncherState(postgres_port=5432, redis_port=6379, api_port=8000),
            LauncherSecrets(postgres_password="pw", redis_password="pw", state_hmac_key=bytes(range(32))),
        )
        assert urlsplit(composed["DATABASE_URL"]).username == APP_ROLE
        assert urlsplit(composed["DATABASE_URL"]).username != dsn_users[0]

    def test_ensure_app_database_adopts_a_legacy_modulo_owner_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Upgrade path: a pgdata initialised by a shipped bundle (``-U modulo``)
        has no ``farna_control`` role, so the first boot renames the owner
        before connecting as it (FAR-2570 N-1 upgrade leg)."""
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        import asyncpg

        from farna.db.url_utils import LEGACY_OWNER_ROLE, OWNER_ROLE

        roles = {LEGACY_OWNER_ROLE}
        connects: list[str] = []

        class _Conn:
            async def fetchval(self, query: str, *args: object) -> int | None:
                if "pg_roles" in query:
                    return 1 if args and args[0] in roles else None
                return 1  # the application database already exists

            async def execute(self, query: str) -> str:
                if "RENAME TO" in query:
                    roles.discard(LEGACY_OWNER_ROLE)
                    roles.add(OWNER_ROLE)
                return "OK"

            async def close(self) -> None:
                return None

        async def _connect(dsn: str, **_kwargs: object) -> object:
            user = urlsplit(dsn).username or ""
            connects.append(user)
            if user not in roles:
                # scram reports an absent role as 28P01 invalid password, not
                # 28000 — the condition that broke the fresh-install boot.
                raise asyncpg.InvalidPasswordError(f'password authentication failed for user "{user}"')
            return _Conn()

        monkeypatch.setattr(asyncpg, "connect", _connect)

        entry_module._ensure_app_database(SimpleNamespace(postgres_port=5432), SimpleNamespace(postgres_password="pw"))

        # Adoption probes the canonical owner first (rejected here), adopts as
        # the legacy role, then does the CREATE-DATABASE connection as the
        # canonical owner role.
        assert connects == [OWNER_ROLE, LEGACY_OWNER_ROLE, OWNER_ROLE]
        assert roles == {OWNER_ROLE}

    def test_adopt_legacy_owner_role_forwards_the_cluster_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        import farna.launcher.initdb as initdb_module

        calls: list[dict[str, object]] = []

        async def _fake_adopt(**kwargs: object) -> bool:
            calls.append(kwargs)
            return True

        monkeypatch.setattr(initdb_module, "adopt_legacy_owner_role", _fake_adopt)
        result = entry_module._adopt_legacy_owner_role(SimpleNamespace(postgres_port=15432), SimpleNamespace(postgres_password="pw"))

        assert result is True
        assert calls == [{"host": entry_module.POSTGRES_HOST, "port": 15432, "password": "pw"}]


def test_ensure_app_database_creates_the_name_the_composed_url_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2561: the database first boot CREATES is the one the API connects to.

    The launcher created ``farna_control`` while the composed/pinned
    ``DATABASE_URL`` named ``modulo``, so the API failed with
    ``database "modulo" does not exist`` and never became healthy — this is the
    cross-module pair the single constant must keep in lockstep.
    """
    import asyncpg

    from farna.launcher.config_source import compose_config
    from farna.launcher.secrets_file import LauncherSecrets
    from farna.launcher.state import LauncherState

    queried: list[object] = []
    executed: list[str] = []

    class _Conn:
        async def fetchval(self, _sql: str, *args: object) -> int:
            queried.extend(args)
            return 0  # database absent — the CREATE path runs

        async def execute(self, sql: str, *args: object) -> str:
            executed.append(sql)
            return "CREATE DATABASE"

        async def close(self) -> None:
            return None

    async def _connect(*args: object, **kwargs: object) -> object:
        return _Conn()

    monkeypatch.setattr(asyncpg, "connect", _connect)
    # Isolate the CREATE-DATABASE flow: legacy-owner adoption has its own test.
    monkeypatch.setattr(entry_module, "_adopt_legacy_owner_role", lambda *_a: False)
    entry_module._ensure_app_database(SimpleNamespace(postgres_port=5432), SimpleNamespace(postgres_password="pw"))

    assert queried == ["farna_control"]
    assert executed == ['CREATE DATABASE "farna_control"']

    composed = compose_config(
        LauncherState(postgres_port=5432, redis_port=6379, api_port=8000),
        LauncherSecrets(postgres_password="pw", redis_password="pw", state_hmac_key=bytes(range(32))),
    )
    assert composed["DATABASE_URL"].rsplit("/", 1)[-1] == "farna_control"
    assert composed["DATABASE_ADMIN_URL"].rsplit("/", 1)[-1] == "farna_control"


# ---------------------------------------------------------------------------
# Serve-phase helpers moved by the S3776 refactor
# ---------------------------------------------------------------------------


class _ServePhaseSupervisor:
    """Minimal supervisor double for the serve-phase teardown helpers."""

    def __init__(self, *, shutdown_error: Exception | None = None) -> None:
        self.shutdown_calls = 0
        self.degraded_reason: str | None = None
        self._shutdown_error = shutdown_error

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        if self._shutdown_error is not None:
            raise self._shutdown_error

    def monitor_thread_alive(self) -> bool:
        return True


def test_shutdown_supervisor_after_boot_error_swallows_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    monkeypatch.setattr(entry_module._log, "exception", lambda message, *args, **kwargs: messages.append(message))
    supervisor = _ServePhaseSupervisor(shutdown_error=OSError("pipe closed"))

    entry_module._shutdown_supervisor_after_boot_error(supervisor)

    assert supervisor.shutdown_calls == 1
    assert messages == ["supervisor.shutdown_failed during boot error handling"]


def test_serve_until_shutdown_short_circuits_when_shutdown_requested(tmp_path: Path) -> None:
    supervisor = _ServePhaseSupervisor()
    run_state = entry_module._RunState()
    run_state.shutdown_requested.set()

    code = entry_module._serve_until_shutdown(
        supervisor,
        run_state,
        SimpleNamespace(api_port=18000),
        serve=lambda *args: pytest.fail("serve must not run after a shutdown request"),
        ready_fd=None,
        degraded_path=tmp_path / "degraded.json",
        data_dir=tmp_path,
    )

    assert code == 0
    assert supervisor.shutdown_calls == 1


def test_serve_until_shutdown_writes_readiness_handshake(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    served: list[tuple[str, int]] = []
    try:
        code = entry_module._serve_until_shutdown(
            _ServePhaseSupervisor(),
            entry_module._RunState(),
            SimpleNamespace(api_port=18000),
            serve=lambda host, port, stop: served.append((host, port)),
            ready_fd=write_fd,
            degraded_path=tmp_path / "degraded.json",
            data_dir=tmp_path,
        )
        handshake = os.read(read_fd, 64)
    finally:
        os.close(read_fd)
        os.close(write_fd)

    assert handshake == b"ready\n"
    assert code == 0
    assert served == [(entry_module.POSTGRES_HOST, 18000)]


def test_serve_until_shutdown_uses_serve_api_when_no_serve_callable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, int]] = []

    def _fake_serve_api(host: str, port: int, stop_event: threading.Event, force_exit: threading.Event, *, ready_fd: int | None = None) -> None:
        calls.append((host, port))

    monkeypatch.setattr(entry_module, "_serve_api", _fake_serve_api)

    code = entry_module._serve_until_shutdown(
        _ServePhaseSupervisor(),
        entry_module._RunState(),
        SimpleNamespace(api_port=18001),
        serve=None,
        ready_fd=None,
        degraded_path=tmp_path / "degraded.json",
        data_dir=tmp_path,
    )

    assert code == 0
    assert calls == [(entry_module.POSTGRES_HOST, 18001)]


def test_compose_and_pin_config_returns_the_persisted_runtime_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2581: the SAQ children must get config.env's keys, not the raw derivation.

    install.sh persists its own SECRET_KEY/FERNET_KEY in config.env; the API
    reads them via the pinned dotenv while the children's ENVIRONMENT outranks
    it, so returning the derived keys split the two processes' Fernet keys.
    """
    from farna.launcher.config_source import CONFIG_ENV_FILENAME
    from farna.launcher.secrets_file import LauncherSecrets
    from farna.launcher.state import LauncherState

    for name in ("SECRET_KEY", "FERNET_KEY", "SAQ_AUTH_PASSWORD", "SAQ_AUTH_USERNAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings_module, "pin_env_file", lambda path: None)
    monkeypatch.setattr(settings_module, "set_first_boot_guard", lambda guard: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / CONFIG_ENV_FILENAME).write_text(f"SECRET_KEY={SECRET_KEY}\nFERNET_KEY={FERNET_KEY}\n", encoding="utf-8")
    secrets = LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))
    state = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)

    composed = entry_module._compose_and_pin_config(data_dir, state, secrets)

    assert composed["SECRET_KEY"] == SECRET_KEY
    assert composed["FERNET_KEY"] == FERNET_KEY
    assert composed["SAQ_AUTH_PASSWORD"]


def test_compose_and_pin_config_exports_resolved_analytics_to_os_environ(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2741 review: the entry point must export the resolved analytics values.

    The consent resolver reads ``os.environ``, not the pinned dotenv, so a test
    of ``export_analytics_env`` alone would stay green if the entry-side call
    were deleted while the native opt-in stopped reaching delivery.
    """
    from farna.launcher.config_source import (
        ANALYTICS_ENABLED_KEY,
        ANALYTICS_ENDPOINT_URL_KEY,
        ANALYTICS_INSTANCE_SECRET_KEY,
        CONFIG_ENV_FILENAME,
    )
    from farna.launcher.secrets_file import LauncherSecrets
    from farna.launcher.state import LauncherState

    for name in (
        "SECRET_KEY",
        "FERNET_KEY",
        "SAQ_AUTH_PASSWORD",
        "SAQ_AUTH_USERNAME",
        ANALYTICS_ENDPOINT_URL_KEY,
        ANALYTICS_INSTANCE_SECRET_KEY,
        ANALYTICS_ENABLED_KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings_module, "pin_env_file", lambda path: None)
    monkeypatch.setattr(settings_module, "set_first_boot_guard", lambda guard: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / CONFIG_ENV_FILENAME).write_text(
        f"{ANALYTICS_ENDPOINT_URL_KEY}=https://analytics.example.test\n{ANALYTICS_ENABLED_KEY}=true\n",
        encoding="utf-8",
    )
    secrets = LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))
    state = LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)

    entry_module._compose_and_pin_config(data_dir, state, secrets)

    assert os.environ[ANALYTICS_ENDPOINT_URL_KEY] == "https://analytics.example.test"
    assert os.environ[ANALYTICS_ENABLED_KEY] == "true"
    assert len(os.environ[ANALYTICS_INSTANCE_SECRET_KEY]) == 64


def test_head_gate_uses_a_fresh_disposed_engine_per_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2581: never reuse a pooled engine across the per-check asyncio.run loops.

    A pooled connection opened under one asyncio.run loop is dead on the next
    loop, so a False first answer (migrations still running) poisoned every
    later check and the SAQ gate never opened.
    """
    import farna.db.health_checks as health_module
    from farna.launcher.supervisor import Supervisor, SupervisorKnobs

    class FakeEngine:
        def __init__(self) -> None:
            self.disposed = False

        async def dispose(self) -> None:
            self.disposed = True

    engines: list[FakeEngine] = []

    def make_engine(settings: object) -> FakeEngine:
        engines.append(FakeEngine())
        return engines[-1]

    answers = iter([False, True])

    async def fake_head(engine: object, alembic_ini: object = None) -> bool:
        return next(answers)

    monkeypatch.setattr(health_module, "db_is_at_migration_head", fake_head)
    monkeypatch.setattr(entry_module, "_head_check_engine", make_engine)
    clock = _fake_clock()
    spawned: list[list[str]] = []

    def spawn(argv: list[str], env: dict[str, str] | None) -> object:
        spawned.append(argv)
        return FakeProc()

    supervisor = Supervisor(
        SupervisorKnobs(tick_seconds=0.01, restart_backoff_initial=0.01, restart_backoff_max=0.02),
        spawner=spawn,
        clock=clock,
        sleep=lambda _s: None,
    )
    entry_module._add_saq_children(supervisor, settings=object(), composed={})
    supervisor.tick()
    clock.advance(0.02)
    supervisor.tick()

    assert len(spawned) == 3
    assert len(engines) == 2  # one private engine per check, never a shared pool
    assert all(engine.disposed for engine in engines)


def test_head_check_engine_is_pool_less() -> None:
    from sqlalchemy.pool import NullPool

    settings = SimpleNamespace(database_url="postgresql+asyncpg://u:p@127.0.0.1:15432/farna_control")
    engine = entry_module._head_check_engine(settings)

    assert isinstance(engine.pool, NullPool)


def test_redis_conf_pins_its_working_dir_inside_the_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2581: without `dir`, Redis used the launching cwd (unwritable cwd = no boot)."""
    monkeypatch.setattr(platform_module, "is_windows", lambda: False)
    data_dir = tmp_path / "Application Support" / "data"
    data_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    conf_path = entry_module._write_redis_conf(data_dir, 16379, "pw")

    lines = conf_path.read_text(encoding="utf-8").splitlines()
    redis_dir = data_dir / entry_module.REDIS_DIR_NAME
    assert entry_module._redis_quote(str(redis_dir)) in [line.removeprefix("dir ") for line in lines if line.startswith("dir ")]
    assert redis_dir.is_dir()


def test_redis_quote_escapes_quotes_and_backslashes() -> None:
    backslash = chr(92)
    raw = f'a "b" {backslash}c'
    expected = '"a ' + backslash + '"b' + backslash + '" ' + backslash * 2 + 'c"'
    assert entry_module._redis_quote(raw) == expected


# ---------------------------------------------------------------------------
# FAR-3029: ready URL announcement (foreground + detached)
# ---------------------------------------------------------------------------


def test_announce_url_prints_the_ready_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The ready URL is printed to stdout in the exact documented shape."""
    monkeypatch.setattr("farna.launcher.ui.read_api_port", lambda _data_dir: 18123)

    entry_module._announce_url(tmp_path)

    assert "Farna Control is running at http://127.0.0.1:18123/" in capsys.readouterr().out


def test_announce_url_is_silent_when_not_initialised(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("farna.launcher.ui.read_api_port", lambda _data_dir: None)

    entry_module._announce_url(tmp_path)

    assert not capsys.readouterr().out


def test_announce_url_never_raises_on_a_state_read_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Best-effort: a broken state.json must not turn a good boot into a failure."""
    from farna.launcher.ui import LaunchError

    def _boom(_data_dir: Path) -> int:
        raise LaunchError("tampered state.json")

    monkeypatch.setattr("farna.launcher.ui.read_api_port", _boom)

    entry_module._announce_url(tmp_path)  # must not raise

    assert not capsys.readouterr().out


def test_detached_failure_hint_names_the_absolute_log_and_logs_command(tmp_path: Path) -> None:
    hint = entry_module._detached_failure_hint("detached boot failed: boom", tmp_path)

    assert "detached boot failed: boom" in hint
    assert str(tmp_path / "launcher.log") in hint
    assert "farna-control logs" in hint


def test_serve_until_shutdown_forwards_the_ready_callback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    received: dict[str, object] = {}

    def _fake_serve_api(host: str, port: int, stop_event: threading.Event, force_exit: threading.Event, *, ready_fd: int | None = None, ready_callback: object = None) -> None:
        received["ready_callback"] = ready_callback

    monkeypatch.setattr(entry_module, "_serve_api", _fake_serve_api)

    def _callback() -> None:
        return None

    code = entry_module._serve_until_shutdown(
        _ServePhaseSupervisor(),
        entry_module._RunState(),
        SimpleNamespace(api_port=18001),
        serve=None,
        ready_fd=None,
        degraded_path=tmp_path / "degraded.json",
        data_dir=tmp_path,
        ready_callback=_callback,
    )

    assert code == 0
    assert received["ready_callback"] is _callback


def test_serve_api_runs_the_ready_callback_in_foreground(monkeypatch: pytest.MonkeyPatch) -> None:
    """A foreground serve announces the URL via the lifespan ready callback."""
    import uvicorn

    import farna.api.main as api_main

    class _FakeServer:
        def __init__(self, config: object) -> None:
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            api_main._signal_startup_ready()

    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    api_main.set_startup_ready_callback(None)

    stop_event = threading.Event()
    stop_event.set()
    force_exit = threading.Event()
    force_exit.set()
    fired: list[bool] = []
    try:
        entry_module._serve_api(
            "127.0.0.1",
            18000,
            stop_event,
            force_exit,
            ready_fd=None,
            ready_callback=lambda: fired.append(True),
        )
    finally:
        api_main.set_startup_ready_callback(None)

    assert fired == [True]
    assert api_main._startup_ready_callback is None


def test_detached_failure_hint_uses_an_absolute_log_path_with_a_relative_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A relative ``--data-dir`` must still name an ABSOLUTE launcher-log path."""
    monkeypatch.chdir(tmp_path)
    hint = entry_module._detached_failure_hint("detached boot failed: boom", Path("reldata"))

    expected = (Path("reldata") / entry_module.LAUNCHER_LOG_FILENAME).resolve()
    assert expected.is_absolute()
    assert str(expected) in hint


class _DetachExitError(Exception):
    """Sentinel raised by the faked ``os._exit`` so the test can assert the code."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def test_detach_intermediate_parent_announces_ready_and_exits_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The second-fork parent (the handshake waiter) announces and exits 0.

    Every other detach test makes ``os.fork`` return 0 both times (the
    grandchild), so the intermediate-parent branch was unexercised. Here the
    first fork is the child and the second is the positive-pid parent.
    """
    monkeypatch.setattr(sys, "platform", "linux")  # POSIX detach path on any host
    forks = iter([0, 4242])
    monkeypatch.setattr(os, "fork", lambda: next(forks), raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    closed: list[int] = []
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    handshake_seen: list[int] = []
    monkeypatch.setattr(entry_module, "_await_detached_handshake", lambda read_fd: handshake_seen.append(read_fd) or None)
    announced: list[Path] = []
    monkeypatch.setattr(entry_module, "_announce_url", lambda data_dir: announced.append(data_dir))

    exits: list[int] = []

    def _fake_exit(code: int) -> None:
        exits.append(code)
        raise _DetachExitError(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)

    with pytest.raises(_DetachExitError) as exc_info:
        run_start(tmp_path / "data", detach=True)

    assert exc_info.value.code == 0
    assert handshake_seen == [101]
    assert announced == [tmp_path / "data"]
    assert 102 in closed  # the write end is closed before exiting
    assert exits == [0]


def test_detach_intermediate_parent_reports_failure_and_exits_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The intermediate-parent branch's failure arm writes the hint and exits 1."""
    monkeypatch.setattr(sys, "platform", "linux")
    forks = iter([0, 4242])
    monkeypatch.setattr(os, "fork", lambda: next(forks), raising=False)
    monkeypatch.setattr(os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(os, "pipe", lambda: (101, 102))
    monkeypatch.setattr(os, "close", lambda fd: None)
    monkeypatch.setattr(entry_module, "_await_detached_handshake", lambda read_fd: "detached boot failed: boom")
    announced: list[Path] = []
    monkeypatch.setattr(entry_module, "_announce_url", lambda data_dir: announced.append(data_dir))

    exits: list[int] = []

    def _fake_exit(code: int) -> None:
        exits.append(code)
        raise _DetachExitError(code)

    monkeypatch.setattr(os, "_exit", _fake_exit)

    with pytest.raises(_DetachExitError) as exc_info:
        run_start(tmp_path / "data", detach=True)

    assert exc_info.value.code == 1
    assert exits == [1]
    assert not announced  # a failed boot never announces a URL
    err = capsys.readouterr().err
    assert "detached boot failed: boom" in err
    expected_log = (tmp_path / "data" / entry_module.LAUNCHER_LOG_FILENAME).resolve()
    assert str(expected_log) in err


def test_serve_api_keeps_starting_when_the_ready_callback_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising ready callback is swallowed; startup/teardown still complete."""
    import uvicorn

    import farna.api.main as api_main

    class _FakeServer:
        def __init__(self, config: object) -> None:
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            api_main._signal_startup_ready()

    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    api_main.set_startup_ready_callback(None)

    stop_event = threading.Event()
    stop_event.set()
    force_exit = threading.Event()
    force_exit.set()

    def _boom() -> None:
        raise RuntimeError("announce failed")

    try:
        entry_module._serve_api("127.0.0.1", 18000, stop_event, force_exit, ready_fd=None, ready_callback=_boom)
    finally:
        api_main.set_startup_ready_callback(None)

    assert api_main._startup_ready_callback is None


def test_serve_api_without_ready_fd_or_callback_wires_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both readiness hooks unset: no startup-ready callback is installed."""
    import uvicorn

    import farna.api.main as api_main

    installed: list[object] = []
    monkeypatch.setattr(api_main, "set_startup_ready_callback", lambda callback: installed.append(callback))

    class _FakeServer:
        def __init__(self, config: object) -> None:
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            return None

    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", _FakeServer)

    stop_event = threading.Event()
    stop_event.set()
    force_exit = threading.Event()
    force_exit.set()

    entry_module._serve_api("127.0.0.1", 18000, stop_event, force_exit, ready_fd=None)

    assert installed == []


@pytest.mark.parametrize(("platform_is_windows", "expected_loop"), [(True, "none"), (False, "auto")])
def test_serve_api_uses_loop_none_on_windows_so_the_selector_policy_applies(
    monkeypatch: pytest.MonkeyPatch,
    platform_is_windows: bool,
    expected_loop: str,
) -> None:
    """FAR-2346: uvicorn's default loop factory overrides the selector policy.

    On Windows the config must pass loop="none" so Server.run's asyncio.run
    defers to the installed WindowsSelectorEventLoopPolicy (async psycopg
    cannot use ProactorEventLoop). POSIX keeps loop="auto" (uvloop).
    """
    import uvicorn

    import farna.launcher.platform as platform_module

    captured: list[dict[str, object]] = []

    class _FakeServer:
        def __init__(self, config: object) -> None:
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            return None

    def _capture_config(*args: object, **kwargs: object) -> object:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(platform_module, "is_windows", lambda: platform_is_windows)
    monkeypatch.setattr(uvicorn, "Config", _capture_config)
    monkeypatch.setattr(uvicorn, "Server", _FakeServer)

    stop_event = threading.Event()
    stop_event.set()
    force_exit = threading.Event()
    force_exit.set()

    entry_module._serve_api("127.0.0.1", 18000, stop_event, force_exit, ready_fd=None)

    assert len(captured) == 1
    assert captured[0]["loop"] == expected_loop


def test_boot_ensure_delegates_to_the_workspace_network_ensure(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3050: the launcher boot seam is a thin call into the core ensure.

    The boot-order test records the seam; this pins that the seam actually
    performs the ensure (a no-op stub would leave a native install without the
    workspace network, which is the bug).
    """
    import farna.core.bundled_runner.workspace_network as workspace_network_module

    calls: list[str] = []
    monkeypatch.setattr(
        workspace_network_module,
        "ensure_workspace_network_at_boot",
        lambda: calls.append("ensure"),
    )

    entry_module._ensure_runner_workspace_network()

    assert calls == ["ensure"]


def test_saq_children_receive_the_licence_pair() -> None:
    """A worker without the pair would resolve Community while the API reports Team."""
    supervisor = MagicMock()
    pair = {"FARNA_CONTROL_LICENSE_KEY": "licence", "FARNA_CONTROL_LICENSE_PUBLIC_KEY": "anchor"}

    entry_module._add_saq_children(supervisor, settings=object(), composed=pair)

    specs = [call.args[0] for call in supervisor.add.call_args_list]
    assert len(specs) == 3
    for spec in specs:
        env = spec.env_builder({})
        assert env["FARNA_CONTROL_LICENSE_KEY"] == "licence"
        assert env["FARNA_CONTROL_LICENSE_PUBLIC_KEY"] == "anchor"


def test_saq_runs_worker_launches_through_the_supervised_wrapper() -> None:
    """FAR-3115: the runs worker goes via saq_supervised; the system worker stays direct.

    ``python -m saq`` owns its own ``__main__``, so the runs worker can only arm
    the kernel parent-death guard from a pre-exec wrapper. The system worker
    (``python -m farna.core.saq_worker``) arms itself at entry and is unchanged.
    """
    from farna.core.saq_supervised import RUNS_SETTINGS_MODULE

    supervisor = MagicMock()
    entry_module._add_saq_children(supervisor, settings=object(), composed={})

    specs = {call.args[0].name: call.args[0] for call in supervisor.add.call_args_list}
    assert specs["saq-runs"].argv_builder() == [
        sys.executable,
        "-B",
        "-m",
        "farna.core.saq_supervised",
        RUNS_SETTINGS_MODULE,
    ]
    assert specs["saq-system"].argv_builder() == [sys.executable, "-B", "-m", "farna.core.saq_worker"]


def test_saq_default_registers_two_runs_workers_and_system() -> None:
    supervisor = MagicMock()

    entry_module._add_saq_children(supervisor, settings=object(), composed={})

    names = [call.args[0].name for call in supervisor.add.call_args_list]
    assert names == ["saq-runs", "saq-runs-2", "saq-system"]


def test_saq_runs_worker_count_one_registers_single_runs_worker() -> None:
    supervisor = MagicMock()

    entry_module._add_saq_children(supervisor, settings=SimpleNamespace(saq_runs_worker_count=1), composed={})

    names = [call.args[0].name for call in supervisor.add.call_args_list]
    assert names == ["saq-runs", "saq-system"]


@pytest.mark.parametrize(
    ("configured", "expected_names"),
    [
        (9, ["saq-runs", "saq-runs-2", "saq-runs-3", "saq-runs-4", "saq-system"]),
        (0, ["saq-runs", "saq-system"]),
        (-3, ["saq-runs", "saq-system"]),
    ],
)
def test_saq_runs_worker_count_is_clamped(configured: int, expected_names: list[str]) -> None:
    supervisor = MagicMock()

    entry_module._add_saq_children(
        supervisor,
        settings=SimpleNamespace(saq_runs_worker_count=configured),
        composed={},
    )

    names = [call.args[0].name for call in supervisor.add.call_args_list]
    assert names == expected_names


def test_saq_system_child_does_not_inherit_runs_worker_topology() -> None:
    supervisor = MagicMock()
    entry_module._add_saq_children(supervisor, settings=SimpleNamespace(saq_runs_worker_count=2), composed={})
    specs = {call.args[0].name: call.args[0] for call in supervisor.add.call_args_list}
    base = {"SAQ_RUNS_WORKER_COUNT": "9", "SAQ_RUNS_WORKER_INDEX": "7"}

    first_env = specs["saq-runs"].env_builder(dict(base))
    second_env = specs["saq-runs-2"].env_builder(dict(base))
    system_env = specs["saq-system"].env_builder(dict(base))

    assert first_env["SAQ_RUNS_WORKER_COUNT"] == "2"
    assert first_env["SAQ_RUNS_WORKER_INDEX"] == "0"
    assert second_env["SAQ_RUNS_WORKER_COUNT"] == "2"
    assert second_env["SAQ_RUNS_WORKER_INDEX"] == "1"
    assert "SAQ_RUNS_WORKER_COUNT" not in system_env
    assert "SAQ_RUNS_WORKER_INDEX" not in system_env


def test_saq_three_runs_workers_share_argv_and_gate_with_unique_names() -> None:
    from farna.core.saq_supervised import RUNS_SETTINGS_MODULE

    supervisor = MagicMock()

    entry_module._add_saq_children(supervisor, settings=SimpleNamespace(saq_runs_worker_count=3), composed={})

    specs = [call.args[0] for call in supervisor.add.call_args_list]
    assert [spec.name for spec in specs] == ["saq-runs", "saq-runs-2", "saq-runs-3", "saq-system"]
    runs_specs = specs[:3]
    expected_argv = [sys.executable, "-B", "-m", "farna.core.saq_supervised", RUNS_SETTINGS_MODULE]
    for index, spec in enumerate(runs_specs):
        assert spec.argv_builder() == expected_argv
        assert spec.start_condition is runs_specs[0].start_condition
        assert spec.shutdown_priority == 0
        env = spec.env_builder({})
        assert env["SAQ_RUNS_WORKER_COUNT"] == "3"
        assert env["SAQ_RUNS_WORKER_INDEX"] == str(index)
        assert env["SAQ_WORKER_DB_POOL_SIZE"] == "20"
    system_env = specs[3].env_builder({})
    assert "SAQ_RUNS_WORKER_COUNT" not in system_env
    assert "SAQ_RUNS_WORKER_INDEX" not in system_env
    assert system_env["SAQ_WORKER_DB_POOL_SIZE"] == "20"


def test_saq_runs_worker_pool_default_and_operator_override() -> None:
    supervisor = MagicMock()
    entry_module._add_saq_children(supervisor, settings=object(), composed={})
    specs = {call.args[0].name: call.args[0] for call in supervisor.add.call_args_list}
    for name in ("saq-runs", "saq-runs-2", "saq-system"):
        assert specs[name].env_builder({})["SAQ_WORKER_DB_POOL_SIZE"] == "20"

    for name in ("saq-runs", "saq-runs-2", "saq-system"):
        inherited = specs[name].env_builder({"SAQ_WORKER_DB_POOL_SIZE": "33"})
        assert inherited["SAQ_WORKER_DB_POOL_SIZE"] == "33"

    composed_supervisor = MagicMock()
    entry_module._add_saq_children(
        composed_supervisor,
        settings=object(),
        composed={"SAQ_WORKER_DB_POOL_SIZE": "44"},
    )
    composed_specs = {call.args[0].name: call.args[0] for call in composed_supervisor.add.call_args_list}
    for name in ("saq-runs", "saq-runs-2", "saq-system"):
        composed_env = composed_specs[name].env_builder({})
        assert composed_env["SAQ_WORKER_DB_POOL_SIZE"] == "44"


def test_boot_establishes_a_discovered_local_docker_socket(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FAR-3070: the boot exports a discovered local socket to every child."""
    import farna.core.runtime_provider.docker_endpoint as docker_endpoint_module

    # Empty (not deleted): the boot writes FARNA_CONTROL_DOCKER_HOST, and
    # monkeypatch.delenv on an absent var does not clean up a later write.
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "")
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.setenv("DOCKER_CONTEXT", "default")  # never read a real ~/.docker/config.json
    socket_path = tmp_path / "docker.sock"
    monkeypatch.setattr(docker_endpoint_module, "local_docker_socket_paths", lambda home=None: (socket_path,))
    monkeypatch.setattr(docker_endpoint_module, "_is_unix_socket", lambda path: path == socket_path)
    monkeypatch.setattr(docker_endpoint_module, "windows_docker_engine_pipe_present", lambda: False)

    entry_module._establish_docker_endpoint()

    assert os.environ["FARNA_CONTROL_DOCKER_HOST"] == f"unix://{socket_path}"
    assert "Bundled Runner using" in capsys.readouterr().err


def test_boot_reports_a_remote_context_without_establishing_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FAR-3070: a remote Docker context is not auto-established; the boot
    surfaces the explicit-configuration/TLS remediation instead."""
    import hashlib
    import json

    import farna.core.runtime_provider.docker_endpoint as docker_endpoint_module

    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "")
    monkeypatch.setenv("DOCKER_HOST", "")
    # Deleted (not empty) so the config.json context is actually consulted.
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    home = tmp_path / "home"
    docker_dir = home / ".docker"
    docker_dir.mkdir(parents=True)
    (docker_dir / "config.json").write_text(json.dumps({"currentContext": "remote"}), encoding="utf-8")
    meta_dir = docker_dir / "contexts" / "meta" / hashlib.sha256(b"remote").hexdigest()
    meta_dir.mkdir(parents=True)
    (meta_dir / "meta.json").write_text(json.dumps({"Endpoints": {"docker": {"Host": "tcp://remote-engine:2376"}}}), encoding="utf-8")
    monkeypatch.setattr(docker_endpoint_module, "_home", lambda home=None: home or tmp_path / "home")
    monkeypatch.setattr(docker_endpoint_module, "local_docker_socket_paths", lambda home=None: ())
    monkeypatch.setattr(docker_endpoint_module, "windows_docker_engine_pipe_present", lambda: False)

    entry_module._establish_docker_endpoint()

    assert not os.environ.get("FARNA_CONTROL_DOCKER_HOST")
    assert "Docker endpoint unavailable" in capsys.readouterr().err
