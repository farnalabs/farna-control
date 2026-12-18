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
    install_root = tmp_path / "install"
    (install_root / "versions" / "1.0.0").mkdir(parents=True)
    (install_root / "versions" / "2.0.0").mkdir(parents=True)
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


def test_check_upgrade_marker_flag_reports_a_corrupt_state_as_a_clean_error(tmp_path: Path) -> None:
    install_root, data_dir, marker = _seed_marker(tmp_path)
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["state"] = "bogus"
    marker.write_text(json.dumps(payload), encoding="utf-8")

    result = CliRunner().invoke(cli_main.cli, ["start", "--check-upgrade-marker", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    assert "invalid state" in result.output
    assert "Traceback" not in result.output
    assert (install_root / "current").resolve() == (install_root / "versions" / "2.0.0").resolve()


def test_acknowledge_upgrade_failure_clears_the_fallback_refusal(tmp_path: Path) -> None:
    _install_root, data_dir, marker = _seed_marker(tmp_path, state="fallback")

    result = CliRunner().invoke(cli_main.cli, ["acknowledge-upgrade-failure", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "acknowledged"
    # The acknowledged marker now lets a subsequent start pass the gate.
    _assert_upgrade_marker_allows_start(data_dir)


def test_acknowledge_upgrade_failure_reports_a_missing_marker_as_a_clean_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    result = CliRunner().invoke(cli_main.cli, ["acknowledge-upgrade-failure", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    assert "cannot update missing upgrade marker" in result.output
    assert "Traceback" not in result.output
