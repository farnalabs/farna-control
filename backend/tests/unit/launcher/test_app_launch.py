"""Unit tests for the Finder launch path (FAR-3021).

Locks the four pieces of a double-click launch: resolving the bundle from the
launcher's env exports, reading the API port from ``state.json``, installing the
LaunchAgent when the stack is not healthy and opening the UI once it is, plus the
failure dialog. Every side-effect seam is injected so nothing here sleeps,
spawns a service or opens a window.
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest

import farna.launcher.app_launch as app_launch
from farna.launcher.app_launch import (
    LaunchError,
    bundle_launcher,
    bundle_root_from_env,
    main,
    open_url,
    probe_ready,
    read_api_port,
    show_failure_dialog,
)

DATA_DIR_NAME = "Farna Control"


def _write_state(data_dir: Path, port: object) -> Path:
    path = data_dir / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"payload": {"api_port": port}, "mac": "fixture"}), encoding="utf-8")
    return path


@pytest.fixture
def bundle_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "Farna Control.app"
    (root / "frontend-dist").mkdir(parents=True)
    monkeypatch.setenv("FARNA_CONTROL_FRONTEND_DIST", str(root / "frontend-dist"))
    return root


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


# ---------------------------------------------------------------------------
# Bundle resolution
# ---------------------------------------------------------------------------


def test_bundle_root_prefers_the_frontend_dist_export(bundle_root: Path) -> None:
    assert bundle_root_from_env() == bundle_root


def test_bundle_root_falls_back_to_the_bundled_bin_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "Farna Control.app"
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.setenv("FARNA_CONTROL_BUNDLED_BIN_DIR", str(root / "bin"))

    assert bundle_root_from_env() == root


def test_bundle_root_requires_an_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_BUNDLED_BIN_DIR", raising=False)

    with pytest.raises(LaunchError, match="cannot locate"):
        bundle_root_from_env()


def test_bundle_launcher_is_the_renamed_executable(tmp_path: Path) -> None:
    assert bundle_launcher(tmp_path) == tmp_path / "Contents" / "MacOS" / "FarnaControl"


def test_default_data_dir_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import entry as entry_module

    monkeypatch.setattr(entry_module, "default_data_dir", lambda: Path("/delegated/data"))
    assert app_launch.default_data_dir() == Path("/delegated/data")


def test_default_launchd_plist_path_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import service as service_module

    monkeypatch.setattr(service_module, "default_launchd_plist_path", lambda: Path("/delegated.plist"))
    assert app_launch.default_launchd_plist_path() == Path("/delegated.plist")


def test_install_launch_agent_uses_the_service_seam(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.launcher import service as service_module

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(service_module, "install", lambda **kwargs: seen.append(kwargs))

    app_launch.install_launch_agent(executable=tmp_path / "launcher", unit_path=tmp_path / "agent.plist", data_dir=tmp_path / "data")

    assert seen == [{"executable": tmp_path / "launcher", "unit_path": tmp_path / "agent.plist", "data_dir": tmp_path / "data"}]


# ---------------------------------------------------------------------------
# state.json parsing
# ---------------------------------------------------------------------------


def test_read_api_port_returns_the_payload_port(tmp_path: Path) -> None:
    state = _write_state(tmp_path, 18000)

    assert read_api_port(state) == 18000


def test_read_api_port_missing_state_is_not_an_error(tmp_path: Path) -> None:
    assert read_api_port(tmp_path / "absent.json") is None


@pytest.mark.parametrize("port", ["not-a-port", True, 0, 70000, None])
def test_read_api_port_rejects_an_invalid_port(tmp_path: Path, port: object) -> None:
    state = _write_state(tmp_path, port)

    with pytest.raises(LaunchError, match="not a valid TCP port"):
        read_api_port(state)


def test_read_api_port_rejects_invalid_json(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text("{not json", encoding="utf-8")

    with pytest.raises(LaunchError, match="could not read"):
        read_api_port(state)


def test_read_api_port_rejects_a_non_envelope(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text("[]", encoding="utf-8")

    with pytest.raises(LaunchError, match="not a launcher state envelope"):
        read_api_port(state)


def test_read_api_port_rejects_a_missing_payload(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text('{"payload": []}', encoding="utf-8")

    with pytest.raises(LaunchError, match="not a launcher state envelope"):
        read_api_port(state)


# ---------------------------------------------------------------------------
# Readiness probe
# ---------------------------------------------------------------------------


def test_probe_ready_accepts_a_success_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_launch.urlrequest, "urlopen", lambda url, timeout: _Response(204))

    assert probe_ready(18000) is True


def test_probe_ready_rejects_an_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_launch.urlrequest, "urlopen", lambda url, timeout: _Response(500))

    assert probe_ready(18000) is False


def test_probe_ready_treats_a_connection_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(url: str, timeout: float) -> _Response:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(app_launch.urlrequest, "urlopen", refuse)

    assert probe_ready(18000) is False


def test_probe_ready_treats_a_value_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(url: str, timeout: float) -> _Response:
        raise ValueError("bad url")

    monkeypatch.setattr(app_launch.urlrequest, "urlopen", explode)

    assert probe_ready(18000) is False


# ---------------------------------------------------------------------------
# Opening the UI
# ---------------------------------------------------------------------------


def test_open_url_uses_the_default_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(app_launch.subprocess, "run", lambda argv, check: calls.append(argv))

    open_url(18000)

    assert calls == [["/usr/bin/open", "http://127.0.0.1:18000/"]]


def test_open_url_honours_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", "xdg-open --new-window")
    monkeypatch.setattr(app_launch.subprocess, "run", lambda argv, check: calls.append(argv))

    open_url(19000)

    assert calls == [["xdg-open", "--new-window", "http://127.0.0.1:19000/"]]


def test_open_url_rejects_a_malformed_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", '"unbalanced')

    with pytest.raises(LaunchError, match="invalid FARNA_CONTROL_OPEN_COMMAND"):
        open_url(18000)


def test_open_url_reports_a_missing_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: list[str], check: bool) -> None:
        raise OSError("no opener")

    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(app_launch.subprocess, "run", refuse)

    with pytest.raises(LaunchError, match="could not open"):
        open_url(18000)


# ---------------------------------------------------------------------------
# Failure dialog
# ---------------------------------------------------------------------------


def test_show_failure_dialog_invokes_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(app_launch.subprocess, "run", lambda argv, **kwargs: calls.append(argv))

    show_failure_dialog('cannot start "Farna Control"')

    assert len(calls) == 1
    assert calls[0][0] == "osascript"
    assert "display dialog" in calls[0][2]
    assert 'with title "Farna Control"' in calls[0][2]
    assert '\\"Farna Control\\"' in calls[0][2]


def test_show_failure_dialog_is_best_effort_without_osascript(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(argv: list[str], **kwargs: object) -> None:
        raise OSError("osascript missing")

    monkeypatch.setattr(app_launch.subprocess, "run", refuse)

    show_failure_dialog("boom")

    assert "could not show a dialog" in capsys.readouterr().err


def test_applescript_string_escapes_quotes_and_backslashes() -> None:
    assert app_launch._applescript_string('a "b" \\ c') == '"a \\"b\\" \\\\ c"'


# ---------------------------------------------------------------------------
# main() orchestration
# ---------------------------------------------------------------------------


def test_main_healthy_service_opens_without_installing(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / DATA_DIR_NAME / "data"
    data_dir.mkdir(parents=True)
    _write_state(data_dir, 18123)
    installed: list[dict[str, Any]] = []
    opened: list[int] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert not installed
    assert opened == [18123]


def test_main_first_launch_without_state_installs_then_opens(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "fresh-data"
    data_dir.mkdir()
    installed: list[dict[str, Any]] = []
    opened: list[int] = []

    def booting_installer(**kwargs: object) -> None:
        installed.append(kwargs)
        _write_state(data_dir, 18122)

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=booting_installer,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert len(installed) == 1
    assert opened == [18122]


def test_main_unhealthy_service_installs_then_opens(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, 18124)
    answers = iter([False, True])
    installed: list[dict[str, Any]] = []
    opened: list[int] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: installed.append(kwargs),
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert len(installed) == 1
    assert installed[0]["executable"] == bundle_launcher(bundle_root)
    assert installed[0]["data_dir"] == data_dir
    assert opened == [18124]


def test_main_start_failure_shows_the_dialog_and_returns_nonzero(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, 18125)
    dialogs: list[str] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: False,
        installer=lambda **kwargs: None,
        opener=lambda port: None,
        dialog=dialogs.append,
        timeout=0.0,
    )

    assert code == 1
    assert len(dialogs) == 1
    assert "launcher.log" in dialogs[0]
    assert str(data_dir / "launcher.log") in dialogs[0]


def test_main_rejects_an_invalid_state_before_installing(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, "bad-port")
    installed: list[dict[str, Any]] = []
    dialogs: list[str] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        opener=lambda port: None,
        dialog=dialogs.append,
    )

    assert code == 1
    assert not installed
    assert len(dialogs) == 1


def test_main_reports_a_missing_bundle_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_BUNDLED_BIN_DIR", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, 18126)
    dialogs: list[str] = []

    code = main(data_dir=data_dir, probe=lambda port: True, dialog=dialogs.append)

    assert code == 1
    assert len(dialogs) == 1
    assert "cannot locate" in dialogs[0]


def test_main_reports_an_installer_failure(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, 18127)
    dialogs: list[str] = []

    def failing_installer(**kwargs: object) -> None:
        raise RuntimeError("launchctl load failed")

    code = main(
        data_dir=data_dir,
        probe=lambda port: False,
        installer=failing_installer,
        opener=lambda port: None,
        dialog=dialogs.append,
    )

    assert code == 1
    assert len(dialogs) == 1
    assert "could not start the Farna Control service" in dialogs[0]
    assert "launchctl load failed" in dialogs[0]


def test_main_reports_an_opener_failure(bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_state(data_dir, 18128)
    dialogs: list[str] = []

    def failing_opener(port: int) -> None:
        raise LaunchError("opener missing")

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        opener=failing_opener,
        dialog=dialogs.append,
    )

    assert code == 1
    assert len(dialogs) == 1
    assert "opener missing" in dialogs[0]


def test_main_without_a_data_dir_uses_the_default(monkeypatch: pytest.MonkeyPatch, bundle_root: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "default-data"
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: data_dir)
    opened: list[int] = []
    _write_state(data_dir, 18000)

    code = main(probe=lambda port: True, opener=opened.append, dialog=lambda message: None)

    assert code == 0
    assert data_dir.is_dir()
    assert opened == [18000]


def test_main_reports_a_default_data_dir_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> Path:
        raise LaunchError("no usable data dir")

    monkeypatch.setattr(app_launch, "default_data_dir", refuse)
    dialogs: list[str] = []

    code = main(dialog=dialogs.append)

    assert code == 1
    assert dialogs == ["no usable data dir"]


def test_wait_until_ready_treats_an_invalid_state_as_not_ready(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text("{broken", encoding="utf-8")
    slept: list[float] = []

    port = app_launch._wait_until_ready(
        state,
        probe=lambda candidate: True,
        clock=lambda: 0.0,
        sleep=slept.append,
        timeout=0.0,
        interval=0.5,
    )

    assert port is None
    assert not slept


def test_wait_until_ready_sleeps_until_the_deadline(tmp_path: Path) -> None:
    ticks = iter([0.0, 0.0, 10.0])
    slept: list[float] = []

    port = app_launch._wait_until_ready(
        tmp_path / "absent.json",
        probe=lambda candidate: False,
        clock=lambda: next(ticks),
        sleep=slept.append,
        timeout=5.0,
        interval=0.5,
    )

    assert port is None
    assert slept == [0.5]
