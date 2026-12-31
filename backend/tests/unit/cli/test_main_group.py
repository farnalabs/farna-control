"""Unit tests for the top-level ``modulo`` CLI group (FAR-671 slice 2).

Locks the published-surface compatibility: bare ``farna-control backup`` /
``farna-control restore`` / ``farna-control apply`` keep working through the new group
(the backup commands are lifted onto it and an unrecognised first token
falls back to ``backup``), plus the start/stop/status/version/env surface
with mocked launcher internals and the credential redaction discipline.
"""

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

import farna.cli.main as cli_main
import farna.settings as settings_module
from farna.settings import get_settings

FERNET_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
SECRET_KEY = "a" * 32


@pytest.fixture(autouse=True)
def _reset_launcher_state() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    settings_module._pinned_env_file = None
    settings_module._first_boot_guard = None
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Published-surface compatibility
# ---------------------------------------------------------------------------


def test_backup_is_registered_and_help_survives() -> None:
    result = CliRunner().invoke(cli_main.cli, ["backup", "--help"])
    assert result.exit_code == 0
    assert "Create a full backup" in result.output


def test_restore_is_registered_and_help_survives() -> None:
    result = CliRunner().invoke(cli_main.cli, ["restore", "--help"])
    assert result.exit_code == 0
    assert "Restore a Farna Control database" in result.output


def test_apply_is_registered_and_help_survives() -> None:
    result = CliRunner().invoke(cli_main.cli, ["apply", "--help"])
    assert result.exit_code == 0
    assert "apply" in result.output.lower()


def test_unknown_first_token_falls_back_to_backup() -> None:
    """``modulo --output-dir x --help`` must reach the backup command."""
    result = CliRunner().invoke(cli_main.cli, ["--output-dir", "ignored", "--help"])
    assert result.exit_code == 0
    assert "Create a full backup" in result.output


def test_legacy_backup_group_still_works_standalone() -> None:
    from farna.cli.backup import cli as legacy_cli

    result = CliRunner().invoke(legacy_cli, ["backup", "--help"])
    assert result.exit_code == 0
    assert "Create a full backup" in result.output


def test_group_help_lists_both_surfaces() -> None:
    result = CliRunner().invoke(cli_main.cli, ["--help"])
    assert result.exit_code == 0
    commands = ("backup", "restore", "apply", "start", "stop", "status", "version", "env", "service", "clear-degraded")
    for command in commands:
        assert command in result.output


def test_launcher_owned_commands_scrub_hostile_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Launcher-owned commands re-scrub at invocation (defence-in-depth)."""
    import os

    monkeypatch.setenv("PGHOST", "foreign.example")
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(Path("unused"))])
    assert result.exit_code == 0
    assert "PGHOST" not in os.environ


def test_published_backup_surface_keeps_inherited_libpq_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scrub is NOT in the group callback: pg_dump/psql need libpq vars."""
    import os

    monkeypatch.setenv("PGHOST", "db.internal.example")
    monkeypatch.setenv("PGPASSWORD", "libpq-secret")
    result = CliRunner().invoke(cli_main.cli, ["version"])
    assert result.exit_code == 0
    assert os.environ.get("PGHOST") == "db.internal.example"
    assert os.environ.get("PGPASSWORD") == "libpq-secret"


def test_console_script_scrubs_before_any_project_import() -> None:
    """The published entry point scrubs BEFORE importing psycopg/settings.

    The console script is ``farna.cli.main:cli``: its module-level import
    graph (``farna.cli.backup`` -> settings, apply, psycopg) loads before
    any command runs, so the scrub must be the module's first action —
    verified here on the REAL import path in a fresh subprocess.
    """
    script = "\n".join(
        [
            "import os, sys",
            "os.environ['PGHOST'] = 'foreign.example'",
            "import farna.cli.main",
            "print(os.environ.get('PGHOST'),",
            "      'farna.cli.backup' in sys.modules,",
            "      'farna.launcher.env_safety' in sys.modules)",
        ]
    )
    result = subprocess.run(  # noqa: S603 — test driver
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    pg_host, backup_loaded, env_safety_loaded = result.stdout.split()
    assert pg_host == "None"  # the scrub ran during the module import
    assert backup_loaded == "True"  # the heavy graph loaded AFTER the scrub
    assert env_safety_loaded == "True"


def test_module_invocation_runs_the_cli() -> None:
    """The Windows launcher runs ``python -m farna.cli.main`` (FAR-2346).

    Without an ``if __name__ == '__main__'`` guard the module only imports and
    exits 0 silently, so ``modulo.exe start --data-dir ...`` produced no output
    and no state.json. Click derives the program name from the ``-m`` module
    path, so the guard must also pin the product name: the launcher's
    ``modulo.exe --help`` verification checks the usage line contains
    ``farna-control``. Pin both the invocation and the help usage line in a
    subprocess.
    """
    version_result = subprocess.run(
        [sys.executable, "-m", "farna.cli.main", "--version"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert version_result.returncode == 0, version_result.stderr
    assert version_result.stdout.startswith("farna-control ")

    help_result = subprocess.run(
        [sys.executable, "-m", "farna.cli.main", "--help"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert help_result.returncode == 0, help_result.stderr
    assert "Usage: farna-control" in help_result.stdout


# ---------------------------------------------------------------------------
# version / env
# ---------------------------------------------------------------------------


def test_version_flag_and_subcommand() -> None:
    flag = CliRunner().invoke(cli_main.cli, ["--version"])
    subcommand = CliRunner().invoke(cli_main.cli, ["version"])
    assert flag.exit_code == 0
    assert subcommand.exit_code == 0
    assert flag.output.startswith("farna-control ")
    assert subcommand.output.startswith("farna-control ")


def test_package_version_prefers_bundle_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native bundle's own VERSION stamp outranks the bundled dist-info (FAR-2581)."""
    monkeypatch.setattr("farna.version._bundle_version", lambda: "0.3.329")

    assert cli_main._package_version() == "0.3.329"


def test_env_redacts_every_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    result = CliRunner().invoke(cli_main.cli, ["env"])
    assert result.exit_code == 0
    assert SECRET_KEY not in result.output
    assert FERNET_KEY not in result.output
    assert "postgresql://<redacted>@host:5432/farna_control" in result.output
    assert "fernet_key=<redacted>" in result.output
    assert "secret_key=<redacted>" in result.output


def test_env_json_redacts_every_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    result = CliRunner().invoke(cli_main.cli, ["env", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["database_url"] == "postgresql://<redacted>@host:5432/farna_control"
    assert payload["fernet_key"] == "<redacted>"


_USER_PASSWORD = "plaintext-password-1"
_OIDC_CLIENT_SECRET = "oidc-client-secret-value"
_WEBHOOK_TOKEN = "hooks/SlackTokenAbCdEf123456"
_AWS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"
_LICENSE_KEY = "lic-live-0123456789abcdef"


def _set_credential_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    monkeypatch.setenv("REDIS_URL", "redis://:redis-secret@cache-host:16379/0")
    monkeypatch.setenv("FARNA_CONTROL_USERS", f"admin@farna.dev:{_USER_PASSWORD}")
    monkeypatch.setenv(
        "FARNA_CONTROL_OIDC_PROVIDERS",
        f'[{{"provider_id": "okta", "client_id": "abc", "client_secret": "{_OIDC_CLIENT_SECRET}"}}]',
    )
    monkeypatch.setenv("ALERT_WEBHOOK_URL", f"https://hooks.example.com/{_WEBHOOK_TOKEN}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _AWS_KEY_ID)
    monkeypatch.setenv("FARNA_CONTROL_LICENSE_KEY", _LICENSE_KEY)


@pytest.mark.parametrize("as_json", [False, True], ids=["table", "json"])
def test_env_redacts_every_real_credential_carrier(monkeypatch: pytest.MonkeyPatch, as_json: bool) -> None:
    """No raw password/secret may survive the env output (table or JSON)."""
    _set_credential_env(monkeypatch)
    argv = ["env", "--json"] if as_json else ["env"]
    result = CliRunner().invoke(cli_main.cli, argv)
    assert result.exit_code == 0
    secrets = (
        _USER_PASSWORD,
        _OIDC_CLIENT_SECRET,
        _WEBHOOK_TOKEN,
        _AWS_KEY_ID,
        _LICENSE_KEY,
        "redis-secret",
    )
    for secret in secrets:
        assert secret not in result.output, f"{secret!r} leaked through farna-control env"
    assert "admin@farna.dev:plaintext-password-1" not in result.output
    if as_json:
        payload = json.loads(result.output)
        assert payload["users"] == "<redacted>"
        assert payload["oidc_providers"] == "<redacted>"
        assert payload["alert_webhook_url"] == "<redacted>"
        assert payload["aws_access_key_id"] == "<redacted>"
        assert payload["license_key"] == "<redacted>"
        assert payload["redis_url"] == "redis://<redacted>@cache-host:16379/0"


# ---------------------------------------------------------------------------
# start / stop / status (mocked launcher internals)
# ---------------------------------------------------------------------------


def test_start_invokes_run_start_with_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[Path, bool, Path | None, bool]] = []
    import farna.launcher.entry as entry_module

    def fake_run_start(
        data_dir: Path | None,
        *,
        detach: bool = False,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        upgrade_boot: bool = False,
    ) -> int:
        calls.append((data_dir or Path("unset"), detach, bin_dir, clear_degraded))
        return 0

    monkeypatch.setattr(entry_module, "run_start", fake_run_start)
    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(tmp_path), "--detach"])
    assert result.exit_code == 0
    assert calls == [(tmp_path, True, None, False)]


def test_start_clear_degraded_flag_is_passed_through(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[bool] = []
    import farna.launcher.entry as entry_module

    def fake_run_start(
        data_dir: Path | None,
        *,
        detach: bool = False,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        upgrade_boot: bool = False,
    ) -> int:
        calls.append(clear_degraded)
        return 0

    monkeypatch.setattr(entry_module, "run_start", fake_run_start)
    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(tmp_path), "--clear-degraded"])
    assert result.exit_code == 0
    assert calls == [True]


def test_start_failure_is_rendered_as_click_exception(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.entry as entry_module

    def failing_run_start(
        data_dir: Path | None,
        *,
        detach: bool = False,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        upgrade_boot: bool = False,
    ) -> int:
        raise RuntimeError("boom: cannot boot")

    monkeypatch.setattr(entry_module, "run_start", failing_run_start)
    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "boom: cannot boot" in result.output


def test_start_keyboard_interrupt_exits_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.entry as entry_module

    def interrupted_run_start(
        data_dir: Path | None,
        *,
        detach: bool = False,
        bin_dir: Path | None = None,
        clear_degraded: bool = False,
        upgrade_boot: bool = False,
    ) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(entry_module, "run_start", interrupted_run_start)
    result = CliRunner().invoke(cli_main.cli, ["start", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0


def test_stop_invokes_request_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    calls: list[Path] = []

    def fake_request_stop(data_dir: Path, *, timeout: float = 10.0) -> int:
        calls.append(data_dir)
        return 0

    monkeypatch.setattr(supervisor_module, "request_stop", fake_request_stop)
    result = CliRunner().invoke(cli_main.cli, ["stop", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert calls == [tmp_path]


def test_stop_failure_is_rendered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    def failing_stop(data_dir: Path, *, timeout: float = 10.0) -> int:
        raise RuntimeError("launcher did not stop")

    monkeypatch.setattr(supervisor_module, "request_stop", failing_stop)
    result = CliRunner().invoke(cli_main.cli, ["stop", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "launcher did not stop" in result.output


def test_status_json_renders_payload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    payload = {
        "data_dir": str(tmp_path),
        "initialized": True,
        "postgres_port": 15432,
        "components": {"postgres": {"pid": 1, "alive": False, "port": 15432}},
    }
    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: payload)
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(tmp_path), "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["initialized"] is True
    assert parsed["components"]["postgres"]["port"] == 15432


def test_status_table_renders_components(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    payload = {
        "data_dir": str(tmp_path),
        "initialized": True,
        "launcher": {"pid": 42, "mode": "serve", "alive": True},
        "components": {
            "postgres": {"pid": 100, "alive": True, "port": 15432},
            "redis": {"pid": None, "alive": False, "port": 16379},
        },
    }
    monkeypatch.setattr(supervisor_module, "collect_status", lambda data_dir: payload)
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "postgres" in result.output
    assert "redis" in result.output
    assert "100" in result.output


def test_status_on_uninitialized_dir_does_not_crash(tmp_path: Path) -> None:
    """FAR-3042: an uninitialised dir gets one clear line and no empty table."""
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "Farna Control is not set up yet. Start it once to initialise:" in result.output
    assert "component" not in result.output


def test_doctor_command_invokes_run_doctor_and_propagates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.cli.main as cli_main_module
    import farna.launcher.doctor as doctor_module

    calls: list[tuple[Path, bool]] = []

    def fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        calls.append((data_dir, as_json))
        return 1

    monkeypatch.setattr(doctor_module, "run_doctor", fake_run_doctor)
    result = CliRunner().invoke(cli_main_module.cli, ["doctor", "--data-dir", str(tmp_path), "--json"])
    assert result.exit_code == 1
    assert calls == [(tmp_path, True)]


def test_doctor_command_render_runtime_error_as_click_exception(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.cli.main as cli_main_module
    import farna.launcher.doctor as doctor_module

    def fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        raise RuntimeError("data dir is not initialized")

    monkeypatch.setattr(doctor_module, "run_doctor", fake_run_doctor)
    result = CliRunner().invoke(cli_main_module.cli, ["doctor", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "data dir is not initialized" in result.output


def test_platform_guard_failure_degrades_status(tmp_path: Path) -> None:
    """On Windows (no launcher support) status still renders, without raising."""
    if sys.platform != "win32":
        pytest.skip("Windows-only degradation path")
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "Farna Control is not set up yet." in result.output


def test_logs_rotate_refuses_while_launcher_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`logs --rotate` must refuse when the launcher still holds the log open,
    not silently rotate into a live inode (FAR-676 review finding)."""
    import farna.launcher.supervisor as supervisor

    class _Holder:
        pid = 4242

    monkeypatch.setattr(supervisor, "_read_lock_holder", lambda _p: _Holder())
    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: True)
    result = CliRunner().invoke(cli_main.cli, ["logs", "--rotate", "--data-dir", str(tmp_path), "app"])
    assert result.exit_code == 1
    assert "refused" in result.output


def test_logs_rotate_proceeds_when_launcher_stopped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """With no live launcher the rotation guard is a no-op and rotation runs."""
    import farna.launcher.supervisor as supervisor

    monkeypatch.setattr(supervisor, "_read_lock_holder", lambda _p: None)
    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: False)
    result = CliRunner().invoke(cli_main.cli, ["logs", "--rotate", "--data-dir", str(tmp_path), "app"])
    # no rotation happened (absent/below threshold) -> still exit 0
    assert result.exit_code == 0
    assert "no rotation" in result.output


def test_logs_rotate_child_component_is_not_rotated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`logs postgres --rotate` / `logs redis --rotate` must NOT rotate the child
    log, even though it prints 'rotation applies to the app log only' (FAR-676
    review finding — the rotate call previously sat outside the app-only guard).
    """
    import farna.launcher.supervisor as supervisor

    rotated_calls: list[str] = []
    monkeypatch.setattr(supervisor, "rotate_log", lambda path: rotated_calls.append(str(path)) is None)
    for component in ("postgres", "redis"):
        result = CliRunner().invoke(cli_main.cli, ["logs", "--rotate", "--data-dir", str(tmp_path), component])
        assert result.exit_code == 0
        assert "rotation applies to the app log only" in result.output
    assert rotated_calls == [], f"child rotation must not run, but rotate_log was called on: {rotated_calls}"


def test_doctor_command_invokes_run_doctor_and_propagates_exit_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.doctor as doctor_module

    captured: dict[str, object] = {}

    def _fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        captured["data_dir"] = data_dir
        captured["as_json"] = as_json
        return 1

    monkeypatch.setattr(doctor_module, "run_doctor", _fake_run_doctor)
    monkeypatch.setattr(cli_main, "_resolve_data_dir", lambda data_dir: tmp_path)

    result = CliRunner().invoke(cli_main.cli, ["doctor", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert captured["data_dir"] == tmp_path


def test_doctor_command_json_flag_passed_through(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.doctor as doctor_module

    captured: dict[str, object] = {}

    def _fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        captured["as_json"] = as_json
        return 0

    monkeypatch.setattr(doctor_module, "run_doctor", _fake_run_doctor)
    monkeypatch.setattr(cli_main, "_resolve_data_dir", lambda data_dir: tmp_path)

    result = CliRunner().invoke(cli_main.cli, ["doctor", "--data-dir", str(tmp_path), "--json"])
    assert result.exit_code == 0
    assert captured["as_json"] is True


def test_doctor_command_help_lists_options() -> None:
    result = CliRunner().invoke(cli_main.cli, ["doctor", "--help"])
    assert result.exit_code == 0
    assert "--data-dir" in result.output
    assert "--json" in result.output


# ---------------------------------------------------------------------------
# FAR-676: doctor --report / --fix, exit-code table in help, env --raw, logs
# ---------------------------------------------------------------------------


def test_doctor_help_documents_exit_codes_and_flags() -> None:
    result = CliRunner().invoke(cli_main.cli, ["doctor", "--help"])
    assert result.exit_code == 0
    assert "--report" in result.output
    assert "--fix" in result.output
    assert "3 uninitialized" in result.output


def test_doctor_fix_flag_passed_through(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.doctor as doctor_module

    captured: dict[str, object] = {}

    def _fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        captured["fix"] = fix
        return 0

    monkeypatch.setattr(doctor_module, "run_doctor", _fake_run_doctor)
    monkeypatch.setattr(cli_main, "_resolve_data_dir", lambda data_dir: tmp_path)

    result = CliRunner().invoke(cli_main.cli, ["doctor", "--data-dir", str(tmp_path), "--fix"])
    assert result.exit_code == 0
    assert captured["fix"] is True


def test_doctor_report_writes_redacted_zip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import zipfile

    import farna.launcher.doctor as doctor_module

    pg_password = "real-looking-report-pg-secret"
    redis_password = "real-looking-report-redis-secret"

    def _fake_run_doctor(data_dir: Path, *, as_json: bool = False, probes=None, fix: bool = False, sink=None) -> int:
        # The sink contract: run_doctor CALLS sink(text) per output line.
        assert sink is not None
        sink(f"passwords in play: {pg_password} {redis_password}\n")
        return 0

    monkeypatch.setattr(doctor_module, "run_doctor", _fake_run_doctor)
    monkeypatch.setattr(cli_main, "_resolve_data_dir", lambda data_dir: tmp_path)

    # Seed the secrets file: the report's redaction map is seeded with the
    # ACTUAL generated credential values.
    (tmp_path / "secrets.json").write_text(
        json.dumps(
            {
                "postgres_password": pg_password,
                "redis_password": redis_password,
                "state_hmac_key": "c0ffee00" * 8,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "launcher.log").write_text(
        f"boot log mentioning {pg_password} and {redis_password}",
        encoding="utf-8",
    )
    report_path = tmp_path / "shopsupport.zip"
    result = CliRunner().invoke(cli_main.cli, ["doctor", "--data-dir", str(tmp_path), "--report", str(report_path)])
    assert result.exit_code == 0
    assert report_path.is_file()
    with zipfile.ZipFile(report_path) as archive:
        text = "".join(archive.read(member).decode("utf-8", errors="replace") for member in archive.namelist())
    assert pg_password not in text
    assert redis_password not in text
    assert "<redacted>" in text


def test_env_raw_prints_unredacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    result = CliRunner().invoke(cli_main.cli, ["env", "--raw"])
    assert result.exit_code == 0
    assert SECRET_KEY in result.output
    assert FERNET_KEY in result.output


def test_env_raw_with_json_still_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    result = CliRunner().invoke(cli_main.cli, ["env", "--raw", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["secret_key"] == SECRET_KEY


def test_env_redacted_by_default_still_redacts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    result = CliRunner().invoke(cli_main.cli, ["env"])
    assert result.exit_code == 0
    assert SECRET_KEY not in result.output


def test_status_json_carries_state_and_remediation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.supervisor as supervisor_module

    payload = {
        "data_dir": str(tmp_path),
        "initialized": True,
        "postgres_port": 15432,
        "components": {"postgres": {"pid": None, "alive": False, "port": 15432}},
    }

    def fake_collect_status(data_dir: Path) -> dict[str, object]:
        return payload

    monkeypatch.setattr(supervisor_module, "collect_status", fake_collect_status)
    result = CliRunner().invoke(cli_main.cli, ["status", "--data-dir", str(tmp_path), "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.output)
    assert parsed["components"]["postgres"]["port"] == 15432


def test_logs_command_prints_app_log(tmp_path: Path) -> None:
    (tmp_path / "launcher.log").write_text("2026-09-10 reboot ok\ncrash backtrace: boom\n", encoding="utf-8")
    result = CliRunner().invoke(cli_main.cli, ["logs", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "2026-09-10 reboot ok" in result.output
    assert "boom" in result.output
    assert "# farna-control " in result.output  # version-stamped log header


def test_logs_command_child_component(tmp_path: Path) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "postgres.log").write_text("FATAL: role does not exist\n", encoding="utf-8")
    result = CliRunner().invoke(cli_main.cli, ["logs", "--data-dir", str(tmp_path), "postgres"])
    assert result.exit_code == 0
    assert "FATAL" in result.output


def test_logs_command_missing_log_is_honest(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli_main.cli, ["logs", "--data-dir", str(tmp_path), "redis"])
    assert result.exit_code == 1
    assert "no redis log file" in result.output


def test_logs_help_lists_components() -> None:
    result = CliRunner().invoke(cli_main.cli, ["logs", "--help"])
    assert result.exit_code == 0
    for component in ("app", "postgres", "redis"):
        assert component in result.output


def test_logs_rotate_when_stopped_rotates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.supervisor as supervisor_module

    big = tmp_path / "launcher.log"
    big.write_text("x" * 2048, encoding="utf-8")
    monkeypatch.setattr(supervisor_module, "ROTATE_DEFAULT_MAX_BYTES", 1024)
    result = CliRunner().invoke(cli_main.cli, ["logs", "--data-dir", str(tmp_path), "--rotate"])
    assert result.exit_code == 0
    assert big.with_name("launcher.log.1").is_file()
    assert "rotated" in result.output


# ---------------------------------------------------------------------------
# service group + clear-degraded (FAR-674)
# ---------------------------------------------------------------------------


def test_normalise_argv0_sets_program_name_for_dash_c(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_main.sys, "argv", ["-c"])
    cli_main._normalise_argv0()
    assert cli_main.sys.argv == ["farna-control"]


def test_service_group_help_lists_subcommands() -> None:
    result = CliRunner().invoke(cli_main.cli, ["service", "--help"])
    assert result.exit_code == 0
    for subcommand in ("install", "uninstall", "status"):
        assert subcommand in result.output
    assert "Task Scheduler" in result.output
    assert "Windows" in result.output
    assert "no machine service" in result.output


def test_service_command_help_names_windows_task_scheduler_user_scope() -> None:
    for subcommand in ("install", "uninstall", "status"):
        result = CliRunner().invoke(cli_main.cli, ["service", subcommand, "--help"])
        assert result.exit_code == 0
    install_help = CliRunner().invoke(cli_main.cli, ["service", "install", "--help"])
    assert "Task Scheduler" in install_help.output
    assert "Windows" in install_help.output
    uninstall_help = CliRunner().invoke(cli_main.cli, ["service", "uninstall", "--help"])
    assert "Task Scheduler" in uninstall_help.output
    status_help = CliRunner().invoke(cli_main.cli, ["service", "status", "--help"])
    assert "task" in status_help.output


def test_service_install_refusal_is_rendered_as_click_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    def refusing_install() -> object:
        raise service_module.ServiceError("systemd was not detected (no /run/systemd/system)")

    monkeypatch.setattr(service_module, "install", refusing_install)
    result = CliRunner().invoke(cli_main.cli, ["service", "install"])
    assert result.exit_code == 1
    assert "systemd was not detected" in result.output


def test_service_install_renders_result_and_warnings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module

    def fake_install() -> service_module.ServiceInstallResult:
        return service_module.ServiceInstallResult(
            unit_path=tmp_path / "farna-control.service",
            executable=tmp_path / "bin" / "farna-control",
            enabled=True,
            started=True,
            linger_enabled=False,
            warnings=["documented fallback: `sudo loginctl enable-linger duncan`"],
        )

    monkeypatch.setattr(service_module, "install", fake_install)
    result = CliRunner().invoke(cli_main.cli, ["service", "install"])
    assert result.exit_code == 0
    assert "installed" in result.output
    assert "sudo loginctl enable-linger" in result.output


def test_service_install_renders_not_applicable_linger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module

    def fake_install() -> service_module.ServiceInstallResult:
        return service_module.ServiceInstallResult(
            unit_path=tmp_path / service_module.WINDOWS_TASK_XML_FILENAME,
            executable=tmp_path / "bin" / "farna-control.exe",
            enabled=True,
            started=True,
            linger_enabled=None,
        )

    monkeypatch.setattr(service_module, "install", fake_install)
    result = CliRunner().invoke(cli_main.cli, ["service", "install"])

    assert result.exit_code == 0
    assert "linger: not_applicable" in result.output


def test_service_status_renders_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module

    payload = {
        "unit": "farna-control.service",
        "unit_path": str(tmp_path / "farna-control.service"),
        "enabled": "enabled",
        "active": "inactive",
        "linger": "disabled/unknown",
        "legacy_unit": str(tmp_path / "modulo.service"),
        "launcher": {"error": "data dir is not initialized (no secrets file)"},
    }
    monkeypatch.setattr(service_module, "status", lambda data_dir: payload)
    result = CliRunner().invoke(cli_main.cli, ["service", "status", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "enabled: enabled" in result.output
    assert "active: inactive" in result.output
    assert "linger: disabled/unknown" in result.output
    assert "legacy unit:" in result.output
    assert "modulo.service" in result.output


def test_service_uninstall_windows_names_task_scheduler_and_hides_linger(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.service as service_module

    result = service_module.ServiceUninstallResult(
        unit_removed=True,
        stopped=True,
        disabled=True,
        linger_disabled=True,
        warnings=["task warning"],
    )
    monkeypatch.setattr(service_module, "uninstall", lambda: result)
    monkeypatch.setattr(service_module, "is_windows", lambda: True)
    output = CliRunner().invoke(cli_main.cli, ["service", "uninstall"])

    assert output.exit_code == 0
    assert "Windows Task Scheduler task" in output.output
    assert service_module.WINDOWS_TASK_NAME in output.output
    assert "XML removed: true" in output.output
    assert "deleted: true" in output.output
    assert "farna-control.service" not in output.output
    assert "linger" not in output.output
    assert "warning: task warning" in output.output


def test_service_status_renders_windows_state_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import farna.launcher.service as service_module

    payload = {
        "unit": service_module.WINDOWS_TASK_NAME,
        "unit_path": str(tmp_path / service_module.WINDOWS_TASK_XML_FILENAME),
        "enabled": "unknown",
        "active": "unknown",
        "state_error": "Task Scheduler query failed: access denied",
        "linger": "not_applicable (Windows Task Scheduler runs at logon)",
        "launcher": {"error": "data dir is not initialized"},
    }
    monkeypatch.setattr(service_module, "status", lambda data_dir: payload)
    result = CliRunner().invoke(cli_main.cli, ["service", "status", "--data-dir", str(tmp_path)])

    assert result.exit_code == 0
    assert "enabled: unknown" in result.output
    assert "active: unknown" in result.output
    assert "state error: Task Scheduler query failed: access denied" in result.output
    assert "linger: not_applicable (Windows Task Scheduler runs at logon)" in result.output


def test_clear_degraded_removes_the_persisted_record(tmp_path: Path) -> None:
    from farna.launcher.supervisor import DEGRADED_FILENAME, write_degraded_record

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    degraded_path = data_dir / DEGRADED_FILENAME
    write_degraded_record(degraded_path, {"schema_version": 1, "degraded_at": 1.0, "reason": "cap"})
    result = CliRunner().invoke(cli_main.cli, ["clear-degraded", "--data-dir", str(data_dir)])
    assert result.exit_code == 0
    assert "cleared" in result.output
    assert not degraded_path.exists()


def test_clear_degraded_without_a_record_is_clean(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli_main.cli, ["clear-degraded", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "no terminal-degraded state present" in result.output


def test_clear_degraded_is_not_shadowed_by_backup_fallback(tmp_path: Path) -> None:
    """`clear-degraded` must resolve as a command, not fall back to backup."""
    result = CliRunner().invoke(cli_main.cli, ["clear-degraded", "--data-dir", str(tmp_path), "--help"])
    assert result.exit_code == 0
    assert "no terminal-degraded state present" not in result.output
    assert "Clear a persisted terminal-degraded" in result.output
