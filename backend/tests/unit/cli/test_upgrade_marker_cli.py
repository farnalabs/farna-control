"""FAR-3453: CLI coverage for the upgrade-marker gate and acknowledgement.

``start --check-upgrade-marker`` is the systemd ``ExecStartPre`` check: it must
be read-only so the one-shot native fallback is not consumed before ExecStart
runs. ``acknowledge-upgrade-failure`` is the operator's explicit resume after
reviewing a recorded fallback.
"""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

import farna.cli.main as cli_main
from farna.launcher.entry import _assert_upgrade_marker_allows_start


def _seed_marker(tmp_path: Path, *, state: str = "intent") -> tuple[Path, Path, Path]:
    from farna.launcher import upgrade as upgrade_module

    install_root = tmp_path / "install"
    previous = install_root / "versions" / "1.0.0"
    previous.mkdir(parents=True)
    (install_root / "versions" / "2.0.0").mkdir(parents=True)
    source_root = previous / "backend" / "src" / "farna"
    (source_root / "launcher").mkdir(parents=True, exist_ok=True)
    (source_root / "cli").mkdir(parents=True, exist_ok=True)
    capability = upgrade_module.UPGRADE_MARKER_GATE_CAPABILITY
    (source_root / "launcher" / "upgrade.py").write_text(f'UPGRADE_MARKER_GATE_CAPABILITY = "{capability}"\n', encoding="utf-8")
    (source_root / "launcher" / "entry.py").write_text("def _assert_upgrade_marker_allows_start(data_dir):\n    return None\n", encoding="utf-8")
    (source_root / "cli" / "main.py").write_text('COMMANDS = ("acknowledge-upgrade-failure",)\n', encoding="utf-8")
    current = install_root / "current"
    current.symlink_to("versions/2.0.0")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    marker = data_dir / "upgrade.json"
    marker.write_text(
        json.dumps(
            {
                "state": state,
                "previous_version": "1.0.0",
                "target_version": "2.0.0",
                "fallback_used": state == "fallback",
                "install_root": str(install_root),
            }
        ),
        encoding="utf-8",
    )
    return install_root, data_dir, marker


def test_check_upgrade_marker_flag_is_read_only_for_an_intent_marker(tmp_path: Path) -> None:
    install_root, data_dir, marker = _seed_marker(tmp_path)

    result = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "intent"
    assert payload["fallback_used"] is False


def test_check_upgrade_marker_flag_refuses_a_fallback_marker(tmp_path: Path) -> None:
    install_root, data_dir, marker = _seed_marker(tmp_path, state="fallback")

    result = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    assert "already ran once" in result.output
    assert "Traceback" not in result.output
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "fallback"


def test_check_upgrade_marker_flag_reports_a_corrupt_marker_as_a_click_error(tmp_path: Path) -> None:
    _install_root, data_dir, marker = _seed_marker(tmp_path)
    marker.write_text(json.dumps({"state": "bogus"}), encoding="utf-8")

    result = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    assert "invalid state" in result.output
    assert "Traceback" not in result.output


def test_acknowledge_upgrade_failure_clears_the_fallback_refusal(tmp_path: Path) -> None:
    _install_root, data_dir, marker = _seed_marker(tmp_path, state="fallback")

    result = CliRunner().invoke(cli_main.cli, ["acknowledge-upgrade-failure", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "acknowledged"
    # The acknowledged marker now lets a subsequent start pass the gate.
    _assert_upgrade_marker_allows_start(data_dir)


def test_acknowledge_upgrade_failure_reports_a_missing_marker_as_a_click_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    result = CliRunner().invoke(cli_main.cli, ["acknowledge-upgrade-failure", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    assert "cannot update missing upgrade marker" in result.output
    assert "Traceback" not in result.output


def test_start_upgrade_boot_flag_is_forwarded_to_run_start(monkeypatch, tmp_path: Path) -> None:
    import farna.launcher.entry as entry_module

    calls: list[bool] = []

    def fake_run_start(data_dir, *, detach=False, bin_dir=None, clear_degraded=False, upgrade_boot=False):
        calls.append(upgrade_boot)
        return 0

    monkeypatch.setattr(entry_module, "run_start", fake_run_start)
    result = CliRunner().invoke(cli_main.cli, ["start", "--upgrade-boot", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert calls == [True]
