"""Unit tests for the Finder launch path (FAR-3021).

Locks the double-click launch: resolving the real app bundle from the launcher's
env exports, the HMAC-verified ``state.json`` read, the one-time pre-rebrand
migration, the LaunchAgent install (with its failure surfacing), the readiness
probe, the opener, and the failure dialog. Every side-effect seam is injected so
nothing here sleeps, spawns a service or opens a window.
"""

from __future__ import annotations

import http.client
import http.server
import json
import plistlib
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

import farna.launcher.app_launch as app_launch
from farna.launcher import secrets_file
from farna.launcher import service as service_module
from farna.launcher import state as state_module
from farna.launcher.app_launch import (
    LaunchError,
    app_bundle_version,
    app_root_for_launcher,
    bundle_launcher,
    bundle_root_from_env,
    main,
    migrate_legacy_data_dir,
    open_url,
    probe_ready,
    read_api_port,
    running_service_version,
    show_failure_dialog,
    show_starting_notification,
)

# The macOS Finder-launch path is POSIX/macOS-specific in places: ``os.getuid``,
# macOS ``/Volumes/...`` path semantics, and the launcher secrets file, which
# refuses Windows (TODO(P3) ACL seam). Only those tests are skipped on Windows:
# the platform-agnostic helpers (bundle resolution, the bounded command helpers,
# the HMAC state reader's missing-state case, the readiness probe, the opener,
# the dialogs and the LaunchAgent-install seam) still run there, and Linux CI
# runs every test for real.
requires_posix = pytest.mark.skipif(
    sys.platform == "win32",
    reason="needs POSIX/macOS semantics: os.getuid, macOS /Volumes paths, or the POSIX-only launcher secrets file (TODO(P3))",
)

DATA_DIR_NAME = "Farna Control"
APP_VERSION = "0.4.2"
_LEGACY_KEYS = {"postgres_port": 15432, "redis_port": 16379}


def _seed_launcher_state(data_dir: Path, port: object) -> Path:
    """Create the real secrets file and an HMAC-signed state.json."""
    data_dir.mkdir(parents=True, exist_ok=True)
    secrets = secrets_file.load_or_create(data_dir / secrets_file.SECRETS_FILENAME)
    state_path = data_dir / state_module.STATE_FILENAME
    state_module.save_state(
        state_module.LauncherState(postgres_port=_LEGACY_KEYS["postgres_port"], redis_port=_LEGACY_KEYS["redis_port"], api_port=port),  # type: ignore[arg-type]
        state_path,
        secrets.state_hmac_key,
    )
    return state_path


@pytest.fixture
def app_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Create the real installed layout: <app>/Contents/Resources/bundle/{bin,frontend-dist}.

    Also writes the bundle's ``Info.plist`` and a matching installed LaunchAgent
    (FAR-3037): the healthy-launch tests need the running service's version to
    equal this bundle's version, or the launcher correctly reinstalls it.
    """
    app = tmp_path / "Farna Control.app"
    bundle = app / "Contents" / "Resources" / "bundle"
    (bundle / "frontend-dist").mkdir(parents=True)
    (bundle / "bin").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleDisplayName": "Farna Control",
                "CFBundleName": "Farna Control",
                "CFBundleShortVersionString": APP_VERSION,
            },
            fmt=plistlib.FMT_XML,
        )
    )
    launcher = app / "Contents" / "MacOS" / "FarnaControl"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    agent = tmp_path / "LaunchAgents" / service_module.LAUNCHD_PLIST_FILENAME
    agent.parent.mkdir(parents=True)
    agent.write_bytes(
        plistlib.dumps(
            {
                "Label": service_module.LAUNCHD_LABEL,
                "ProgramArguments": [str(launcher), "start"],
            },
            fmt=plistlib.FMT_XML,
        )
    )
    monkeypatch.setattr(app_launch, "default_launchd_plist_path", lambda: agent)
    # The default live-version seam would hit the seeded port; the app_bundle
    # fixture models a healthy service already serving this bundle's version.
    monkeypatch.setattr(app_launch, "running_service_version", lambda _port: APP_VERSION)
    monkeypatch.setenv("FARNA_CONTROL_FRONTEND_DIST", str(bundle / "frontend-dist"))
    monkeypatch.setenv("FARNA_CONTROL_BUNDLED_BIN_DIR", str(bundle / "bin"))
    return app


def _successful_install() -> service_module.ServiceInstallResult:
    return service_module.ServiceInstallResult(
        unit_path=Path("/tmp/agent.plist"),
        executable=Path("/tmp/launcher"),
        enabled=True,
        started=True,
        linger_enabled=True,
        warnings=[],
    )


class _Server:
    """A real loopback HTTP server for the readiness and version tests."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        handler_status = status
        handler_body = body

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(handler_status)
                self.send_header("Content-Length", str(len(handler_body)))
                self.end_headers()
                self.wfile.write(handler_body)

            def log_message(self, *args: object) -> None:
                return

        self.server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=10)
        self.server.server_close()


class _FakeSplash:
    """Records the boot-splash lifecycle without binding a socket."""

    port = 19999

    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.started = False
        self.stopped = False
        self.ready_target: str | None = None
        self.error: str | None = None
        self.polls = True
        self.redirect_timeout: float | None = None

    def start(self) -> str:
        self.started = True
        self.events.append("splash-start")
        return f"http://127.0.0.1:{self.port}/"

    def set_ready(self, target_url: str) -> None:
        self.ready_target = target_url

    def set_error(self, message: str) -> None:
        self.error = message

    def wait_for_redirect(self, timeout: float) -> bool:
        self.redirect_timeout = timeout
        return self.polls

    def stop(self) -> None:
        self.stopped = True


class _RaisingSplash(_FakeSplash):
    """A splash whose server cannot bind."""

    def start(self) -> str:
        raise OSError("cannot bind loopback")


def _use_splash(monkeypatch: pytest.MonkeyPatch, splash: _FakeSplash) -> None:
    """Make the launcher build *splash* through the module-level factory seam."""
    monkeypatch.setattr(app_launch, "SPLASH_FACTORY", lambda: splash)


def _refuse_splash(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    """Make building a splash fail the test."""

    def refuse() -> _FakeSplash:
        pytest.fail(message)

    monkeypatch.setattr(app_launch, "SPLASH_FACTORY", refuse)


# ---------------------------------------------------------------------------
# Bundle resolution
# ---------------------------------------------------------------------------


def test_bundle_root_prefers_the_frontend_dist_export(app_bundle: Path) -> None:
    assert bundle_root_from_env() == app_bundle


def test_bundle_root_falls_back_to_the_bundled_bin_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = tmp_path / "Farna Control.app"
    (app / "Contents" / "Resources" / "bundle" / "bin").mkdir(parents=True)
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.setenv("FARNA_CONTROL_BUNDLED_BIN_DIR", str(app / "Contents" / "Resources" / "bundle" / "bin"))

    assert bundle_root_from_env() == app


def test_bundle_root_requires_an_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_BUNDLED_BIN_DIR", raising=False)

    with pytest.raises(LaunchError, match="cannot locate"):
        bundle_root_from_env()


def test_bundle_root_rejects_a_shallow_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_FRONTEND_DIST", "/frontend-dist")

    with pytest.raises(LaunchError, match="not inside"):
        bundle_root_from_env()


def test_bundle_launcher_resolves_the_real_app_root(app_bundle: Path) -> None:
    assert bundle_launcher(bundle_root_from_env()) == app_bundle / "Contents" / "MacOS" / "FarnaControl"


def test_validate_bundle_launcher_rejects_a_missing_executable(tmp_path: Path) -> None:
    with pytest.raises(LaunchError, match="missing its executable launcher"):
        app_launch.validate_bundle_launcher(tmp_path)


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/Volumes/Farna Control/Farna Control.app", marks=requires_posix),
        "/private/var/folders/x/AppTranslocation/ABC/d/Farna Control.app",
    ],
)
def test_ensure_application_location_rejects_dmg_and_translocation(path: str) -> None:
    with pytest.raises(LaunchError, match="Drag Farna Control to Applications"):
        app_launch.ensure_application_location(Path(path))


def test_ensure_application_location_accepts_an_installed_app(app_bundle: Path) -> None:
    assert app_launch.ensure_application_location(app_bundle) is None


def test_default_data_dir_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.launcher import entry as entry_module

    monkeypatch.setattr(entry_module, "default_data_dir", lambda: Path("/delegated/data"))
    assert app_launch.default_data_dir() == Path("/delegated/data")


def test_default_launchd_plist_path_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_module, "default_launchd_plist_path", lambda: Path("/delegated.plist"))
    assert app_launch.default_launchd_plist_path() == Path("/delegated.plist")


def test_legacy_paths_delegate_to_their_owners(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.launcher import platform as platform_module

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(platform_module, "legacy_data_dir", lambda: tmp_path / "legacy" / "data")
    assert app_launch.legacy_plist_path() == tmp_path / "Library" / "LaunchAgents" / service_module.LEGACY_LAUNCHD_PLIST_FILENAME
    assert app_launch.legacy_data_root() == tmp_path / "legacy"


# ---------------------------------------------------------------------------
# Pre-rebrand migration
# ---------------------------------------------------------------------------


def _migration_paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    default_dir = tmp_path / "Application Support" / DATA_DIR_NAME / "data"
    legacy_root = tmp_path / "Application Support" / "legacy-root"
    plist = tmp_path / "LaunchAgents" / "legacy.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/>", encoding="utf-8")
    return default_dir, legacy_root, plist


def test_migrate_legacy_data_dir_moves_and_removes_the_plist(tmp_path: Path) -> None:
    default_dir, legacy_root, plist = _migration_paths(tmp_path)
    legacy_root.mkdir(parents=True)
    calls: list[tuple[object, ...]] = []

    migrate_legacy_data_dir(
        default_dir,
        legacy_root=legacy_root,
        plist_path=plist,
        unload=lambda path: calls.append(("unload", path)),
        is_loaded=lambda: calls.append(("loaded",)) or False,
        move=lambda src, dst: calls.append(("move", src, dst)),
    )

    assert ("unload", plist) in calls
    assert ("move", legacy_root, default_dir.parent) in calls
    assert not plist.exists()


def test_migrate_legacy_data_dir_keeps_the_new_root_when_both_exist(tmp_path: Path) -> None:
    default_dir, legacy_root, plist = _migration_paths(tmp_path)
    legacy_root.mkdir(parents=True)
    default_dir.parent.mkdir(parents=True)
    moves: list[tuple[Path, Path]] = []

    migrate_legacy_data_dir(
        default_dir,
        legacy_root=legacy_root,
        plist_path=plist,
        unload=lambda path: None,
        is_loaded=lambda: False,
        move=lambda src, dst: moves.append((src, dst)),
    )

    assert not moves
    assert not plist.exists()
    assert default_dir.parent.is_dir()


def test_migrate_legacy_data_dir_with_no_legacy_is_a_noop(tmp_path: Path) -> None:
    default_dir = tmp_path / DATA_DIR_NAME / "data"
    calls: list[str] = []

    migrate_legacy_data_dir(
        default_dir,
        legacy_root=tmp_path / "absent-legacy",
        plist_path=tmp_path / "absent.plist",
        unload=lambda path: calls.append("unload"),
        is_loaded=lambda: calls.append("loaded") or False,
        move=lambda src, dst: calls.append("move"),
    )

    assert not calls


def test_migrate_legacy_data_dir_refuses_when_the_agent_is_still_loaded(tmp_path: Path) -> None:
    default_dir, legacy_root, plist = _migration_paths(tmp_path)
    legacy_root.mkdir(parents=True)
    moves: list[tuple[Path, Path]] = []

    with pytest.raises(LaunchError, match="still loaded"):
        migrate_legacy_data_dir(
            default_dir,
            legacy_root=legacy_root,
            plist_path=plist,
            unload=lambda path: None,
            is_loaded=lambda: True,
            move=lambda src, dst: moves.append((src, dst)),
        )

    assert not moves
    assert plist.exists()


def test_migrate_legacy_data_dir_default_seams_with_a_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default seam resolution runs before the plist-present branch."""
    default_dir = tmp_path / "Application Support" / DATA_DIR_NAME / "data"
    legacy = tmp_path / "legacy-root"
    legacy.mkdir()
    plist = tmp_path / "legacy.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(app_launch, "legacy_plist_path", lambda: plist)
    monkeypatch.setattr(app_launch, "legacy_data_root", lambda: legacy)
    monkeypatch.setattr(app_launch, "_unload_legacy_agent", lambda path: None)
    monkeypatch.setattr(app_launch, "_legacy_agent_loaded", lambda: False)
    monkeypatch.setattr(app_launch, "_default_move", lambda src, dst: moved.append((src, dst)))

    migrate_legacy_data_dir(default_dir)

    assert not plist.exists()
    assert moved == [(legacy, default_dir.parent)]


def test_migrate_legacy_data_dir_default_seams_without_a_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default seam resolution runs when there is no legacy agent to unload."""
    default_dir = tmp_path / "Application Support" / DATA_DIR_NAME / "data"
    legacy = tmp_path / "legacy-root"
    legacy.mkdir()
    moved: list[tuple[Path, Path]] = []
    monkeypatch.setattr(app_launch, "legacy_plist_path", lambda: tmp_path / "absent.plist")
    monkeypatch.setattr(app_launch, "legacy_data_root", lambda: legacy)
    monkeypatch.setattr(app_launch, "_unload_legacy_agent", lambda path: pytest.fail("must not unload"))
    monkeypatch.setattr(app_launch, "_legacy_agent_loaded", lambda: pytest.fail("must not probe"))
    monkeypatch.setattr(app_launch, "_default_move", lambda src, dst: moved.append((src, dst)))

    migrate_legacy_data_dir(default_dir)

    assert moved == [(legacy, default_dir.parent)]


# ---------------------------------------------------------------------------
# Bounded-command helpers
# ---------------------------------------------------------------------------


def test_run_bounded_returns_the_completed_process(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = subprocess.CompletedProcess(["x"], 0, "out", "")
    seen: dict[str, object] = {}

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        seen.update(kwargs)
        return expected

    monkeypatch.setattr(app_launch.subprocess, "run", run)

    assert app_launch._run_bounded(["x"]) is expected
    assert seen == {
        "argv": ["x"],
        "check": False,
        "capture_output": True,
        "text": True,
        "timeout": app_launch.COMMAND_TIMEOUT_SECONDS,
    }


def test_run_bounded_returns_none_on_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(app_launch.subprocess, "run", run)

    assert app_launch._run_bounded(["x"]) is None


def test_run_bounded_returns_none_on_an_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("cannot exec")

    monkeypatch.setattr(app_launch.subprocess, "run", run)

    assert app_launch._run_bounded(["x"]) is None


def test_unload_legacy_agent_uses_the_bounded_launchctl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    plist = tmp_path / "legacy.plist"
    monkeypatch.setattr(app_launch, "_run_bounded", lambda argv: calls.append(argv))

    app_launch._unload_legacy_agent(plist)

    assert calls == [[app_launch.LAUNCHCTL, "unload", "-w", str(plist)]]


def test_default_move_moves_a_real_directory(tmp_path: Path) -> None:
    source = tmp_path / "old-root"
    source.mkdir()
    (source / "marker").write_text("kept", encoding="utf-8")
    destination = tmp_path / "new-root"

    app_launch._default_move(source, destination)

    assert (destination / "marker").read_text(encoding="utf-8") == "kept"
    assert not source.exists()


@requires_posix
@pytest.mark.parametrize(("returncode", "expected"), [(0, True), (1, False)])
def test_legacy_agent_loaded_reads_launchctl(monkeypatch: pytest.MonkeyPatch, returncode: int, expected: bool) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        app_launch,
        "_run_bounded",
        lambda argv: calls.append(argv) or subprocess.CompletedProcess(argv, returncode, "", ""),
    )

    assert app_launch._legacy_agent_loaded() is expected
    assert calls[0][:2] == [app_launch.LAUNCHCTL, "print"]
    assert calls[0][2].endswith(f"/{service_module.LEGACY_LAUNCHD_LABEL}")


@requires_posix
def test_legacy_agent_loaded_fails_closed_when_the_probe_cannot_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_launch, "_run_bounded", lambda argv: None)

    assert app_launch._legacy_agent_loaded() is True


# ---------------------------------------------------------------------------
# Version-aware upgrade (FAR-3037)
# ---------------------------------------------------------------------------


def test_app_root_for_launcher_resolves_the_bundle(app_bundle: Path) -> None:
    assert app_root_for_launcher(bundle_launcher(app_bundle)) == app_bundle


def test_app_bundle_version_reads_the_bundle_stamp(app_bundle: Path) -> None:
    assert app_bundle_version(app_bundle) == APP_VERSION


def test_app_bundle_version_is_none_when_unreadable(tmp_path: Path) -> None:
    assert app_bundle_version(tmp_path / "missing.app") is None
    broken = tmp_path / "Broken.app" / "Contents"
    broken.mkdir(parents=True)
    (broken / "Info.plist").write_bytes(b"not a plist")
    assert app_bundle_version(tmp_path / "Broken.app") is None


def test_app_bundle_version_is_none_without_the_key(tmp_path: Path) -> None:
    app = tmp_path / "NoVersion.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleName": "Farna Control"}))
    assert app_bundle_version(app) is None


@pytest.mark.parametrize("payload", [["not", "a", "dict"], {"CFBundleShortVersionString": ""}])
def test_app_bundle_version_is_none_for_an_unusable_stamp(tmp_path: Path, payload: object) -> None:
    app = tmp_path / "Odd.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps(payload))
    assert app_bundle_version(app) is None


def test_running_service_version_reads_the_deployment_endpoint() -> None:
    body = json.dumps({"version": APP_VERSION, "git_sha": "abc"}).encode("utf-8")
    server = _Server(200, body)
    try:
        assert running_service_version(server.port) == APP_VERSION
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        pytest.param(500, json.dumps({"version": APP_VERSION}).encode("utf-8"), id="non-2xx"),
        pytest.param(200, b"not json", id="invalid-json"),
        pytest.param(200, b'["not", "a", "dict"]', id="non-dict"),
        pytest.param(200, b"{}", id="missing-version"),
        pytest.param(200, b'{"version": ""}', id="empty-version"),
        pytest.param(200, b'{"version": 42}', id="non-string-version"),
    ],
)
def test_running_service_version_fails_closed(status: int, body: bytes) -> None:
    server = _Server(status, body)
    try:
        assert running_service_version(server.port) is None
    finally:
        server.stop()


def test_running_service_version_returns_none_on_a_connection_error() -> None:
    assert running_service_version(1) is None


@requires_posix
def test_ensure_service_same_version_keeps_the_healthy_service(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18201)
    installed: list[dict[str, Any]] = []
    notifications: list[str] = []
    probed_ports: list[int] = []

    app_launch._ensure_service(
        bundle_launcher(app_bundle),
        data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: notifications.append("notify"),
        running_version=lambda port: probed_ports.append(port) or APP_VERSION,
        current_version=lambda _root: APP_VERSION,
    )

    assert not installed
    assert not notifications
    assert probed_ports == [18201]


@requires_posix
def test_ensure_service_live_version_older_than_the_on_disk_bundle_reinstalls(app_bundle: Path, tmp_path: Path) -> None:
    """Same-path replacement: the LIVE service is old while the bundle on disk is new."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18202)
    events: list[str] = []

    app_launch._ensure_service(
        bundle_launcher(app_bundle),
        data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: events.append(f"install:{kwargs['executable']}"),
        notify=lambda: events.append("notify"),
        running_version=lambda _port: "0.4.1",
        current_version=lambda _root: APP_VERSION,
    )

    assert events == ["notify", f"install:{bundle_launcher(app_bundle)}"]


@requires_posix
def test_ensure_service_unreadable_live_version_reinstalls(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18203)
    installed: list[dict[str, Any]] = []

    app_launch._ensure_service(
        bundle_launcher(app_bundle),
        data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        running_version=lambda _port: None,
        current_version=lambda _root: APP_VERSION,
    )

    assert len(installed) == 1


@requires_posix
def test_ensure_service_unknown_current_version_reinstalls(app_bundle: Path, tmp_path: Path) -> None:
    """Fail closed: an unreadable current bundle version must reinstall, not keep the service."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18204)
    installed: list[dict[str, Any]] = []

    app_launch._ensure_service(
        bundle_launcher(app_bundle),
        data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        running_version=lambda _port: APP_VERSION,
        current_version=lambda _root: None,
    )

    assert len(installed) == 1


@requires_posix
def test_ensure_service_unhealthy_reinstalls_without_reading_versions(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18205)
    installed: list[dict[str, Any]] = []

    app_launch._ensure_service(
        bundle_launcher(app_bundle),
        data_dir,
        probe=lambda port: False,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        running_version=lambda _port: pytest.fail("must not read the version when unhealthy"),
        current_version=lambda _root: pytest.fail("must not read the version when unhealthy"),
    )

    assert len(installed) == 1


# ---------------------------------------------------------------------------
# state.json parsing
# ---------------------------------------------------------------------------


@requires_posix
def test_read_api_port_returns_the_payload_port(tmp_path: Path) -> None:
    _seed_launcher_state(tmp_path, 18000)

    assert read_api_port(tmp_path) == 18000


def test_read_api_port_missing_state_is_not_an_error(tmp_path: Path) -> None:
    assert read_api_port(tmp_path) is None


@requires_posix
@pytest.mark.parametrize("port", ["not-a-port", True, 0, 70000, None])
def test_read_api_port_rejects_an_invalid_port(tmp_path: Path, port: object) -> None:
    _seed_launcher_state(tmp_path, port)

    with pytest.raises(LaunchError, match="could not read"):
        read_api_port(tmp_path)


@requires_posix
def test_read_api_port_rejects_a_tampered_mac(tmp_path: Path) -> None:
    state_path = _seed_launcher_state(tmp_path, 18000)
    envelope = json.loads(state_path.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    state_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(LaunchError, match="HMAC"):
        read_api_port(tmp_path)


@requires_posix
def test_read_api_port_rejects_a_missing_secrets_file(tmp_path: Path) -> None:
    (tmp_path / state_module.STATE_FILENAME).write_text("{}", encoding="utf-8")

    with pytest.raises(LaunchError, match="could not read"):
        read_api_port(tmp_path)


# ---------------------------------------------------------------------------
# Readiness probe
# ---------------------------------------------------------------------------


def test_probe_ready_accepts_a_success_status() -> None:
    server = _Server(204)
    try:
        assert probe_ready(server.port) is True
    finally:
        server.stop()


def test_probe_ready_rejects_an_error_status() -> None:
    server = _Server(500)
    try:
        assert probe_ready(server.port) is False
    finally:
        server.stop()


def test_probe_ready_treats_a_connection_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RefusingConnection:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def request(self, *args: object, **kwargs: object) -> None:
            raise OSError("connection refused")

        def close(self) -> None:
            return None

    monkeypatch.setattr(http.client, "HTTPConnection", _RefusingConnection)

    assert probe_ready(18000) is False


def test_probe_ready_treats_a_protocol_error_as_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BadProtocol:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def request(self, *args: object, **kwargs: object) -> None:
            raise http.client.HTTPException("bad status line")

        def close(self) -> None:
            return None

    monkeypatch.setattr(http.client, "HTTPConnection", _BadProtocol)

    assert probe_ready(18000) is False


# ---------------------------------------------------------------------------
# Opening the UI
# ---------------------------------------------------------------------------


def test_open_url_uses_the_default_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(sys, "platform", "darwin")  # the macOS Finder default opener
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(
        app_launch.subprocess,
        "run",
        lambda argv, check, timeout, **kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )

    open_url(18000)

    assert calls == [["/usr/bin/open", "http://127.0.0.1:18000/"]]


def test_open_url_honours_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", "xdg-open --new-window")
    monkeypatch.setattr(
        app_launch.subprocess,
        "run",
        lambda argv, check, timeout, **kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )

    open_url(19000)

    assert calls == [["xdg-open", "--new-window", "http://127.0.0.1:19000/"]]


def test_open_url_rejects_a_malformed_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_OPEN_COMMAND", '"unbalanced')

    with pytest.raises(LaunchError, match="invalid FARNA_CONTROL_OPEN_COMMAND"):
        open_url(18000)


def test_open_url_reports_a_missing_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: list[str], check: bool, timeout: float, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("no opener")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(app_launch.subprocess, "run", refuse)

    with pytest.raises(LaunchError, match="could not open"):
        open_url(18000)


def test_open_url_rejects_a_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(
        app_launch.subprocess,
        "run",
        lambda argv, check, timeout, **kwargs: subprocess.CompletedProcess(argv, 2, "", "no browser"),
    )

    with pytest.raises(LaunchError, match="opener exited 2"):
        open_url(18000)


def test_open_url_reports_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(argv: list[str], check: bool, timeout: float, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("FARNA_CONTROL_OPEN_COMMAND", raising=False)
    monkeypatch.setattr(app_launch.subprocess, "run", slow)

    with pytest.raises(LaunchError, match="did not finish"):
        open_url(18000)


# ---------------------------------------------------------------------------
# Failure dialog
# ---------------------------------------------------------------------------


def test_show_failure_dialog_invokes_the_system_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(app_launch.subprocess, "run", lambda argv, **kwargs: calls.append(argv))

    show_failure_dialog('cannot start "Farna Control"')

    assert len(calls) == 1
    assert calls[0][0] == "/usr/bin/osascript"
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
# Starting notification (FAR-3027)
# ---------------------------------------------------------------------------


def test_show_starting_notification_invokes_the_system_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    """The notification is one bounded osascript display-notification call."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(app_launch.subprocess, "run", lambda argv, **kwargs: calls.append((argv, kwargs)))

    show_starting_notification()

    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:2] == ["/usr/bin/osascript", "-e"]
    assert 'display notification "Starting Farna Control. The first run can take a minute." with title "Farna Control"' in argv[2]
    assert kwargs["check"] is False
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == app_launch.COMMAND_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "failure",
    [
        OSError("osascript missing"),
        subprocess.SubprocessError("automation denied"),
        subprocess.TimeoutExpired(cmd="osascript", timeout=1),
    ],
)
def test_show_starting_notification_swallows_an_osascript_failure(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    """A missing/denied/timed-out notification must never raise into the launch."""

    def refuse(argv: list[str], **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(app_launch.subprocess, "run", refuse)

    assert show_starting_notification() is None


# ---------------------------------------------------------------------------
# LaunchAgent install
# ---------------------------------------------------------------------------


def test_install_launch_agent_passes_through_a_successful_result(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(service_module, "install", lambda **kwargs: seen.append(kwargs) or _successful_install())

    app_launch.install_launch_agent(executable=tmp_path / "launcher", unit_path=tmp_path / "agent.plist", data_dir=tmp_path / "data")

    assert seen == [{"executable": tmp_path / "launcher", "unit_path": tmp_path / "agent.plist", "data_dir": tmp_path / "data"}]


def test_install_launch_agent_surfaces_a_failed_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    failed = service_module.ServiceInstallResult(
        unit_path=tmp_path / "agent.plist",
        executable=tmp_path / "launcher",
        enabled=False,
        started=False,
        linger_enabled=True,
        warnings=["`launchctl load -w` failed: operation not permitted"],
    )
    monkeypatch.setattr(service_module, "install", lambda **kwargs: failed)

    with pytest.raises(LaunchError, match="operation not permitted"):
        app_launch.install_launch_agent(executable=tmp_path / "launcher", unit_path=tmp_path / "agent.plist", data_dir=tmp_path / "data")


# ---------------------------------------------------------------------------
# main() orchestration
# ---------------------------------------------------------------------------


@requires_posix
def test_main_healthy_service_opens_without_installing(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / DATA_DIR_NAME / "data"
    _seed_launcher_state(data_dir, 18123)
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


@requires_posix
def test_main_upgrades_a_healthy_but_older_service(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    """FAR-3037: a healthy OLD service must be reinstalled against this bundle."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18151)
    installed: list[dict[str, Any]] = []
    opened: list[int] = []
    splash = _FakeSplash()
    _use_splash(monkeypatch, splash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
        running_version=lambda _port: "0.4.1",
        current_version=lambda _root: APP_VERSION,
    )

    assert code == 0
    assert len(installed) == 1
    assert installed[0]["executable"] == bundle_launcher(app_bundle)
    assert splash.started
    assert splash.ready_target == "http://127.0.0.1:18151/"
    assert splash.stopped
    assert opened == [_FakeSplash.port]


@requires_posix
def test_main_first_launch_without_state_installs_then_opens(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "fresh-data"
    data_dir.mkdir()
    installed: list[dict[str, Any]] = []
    opened: list[int] = []
    splash = _FakeSplash()
    splash.polls = False
    _use_splash(monkeypatch, splash)

    def booting_installer(**kwargs: object) -> None:
        installed.append(kwargs)
        _seed_launcher_state(data_dir, 18122)

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=booting_installer,
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert len(installed) == 1
    assert splash.started
    assert splash.ready_target == "http://127.0.0.1:18122/"
    assert splash.stopped
    assert opened == [_FakeSplash.port, 18122]


@requires_posix
def test_main_unhealthy_service_installs_then_opens(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18124)
    answers = iter([False, True])
    installed: list[dict[str, Any]] = []
    opened: list[int] = []
    splash = _FakeSplash()
    splash.polls = False
    _use_splash(monkeypatch, splash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert len(installed) == 1
    assert installed[0]["executable"] == bundle_launcher(app_bundle)
    assert installed[0]["data_dir"] == data_dir
    assert splash.stopped
    assert opened == [_FakeSplash.port, 18124]


@requires_posix
def test_main_notifies_before_starting_the_service(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    """FAR-3027: the starting notification fires on the unhealthy path, before install."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18141)
    answers = iter([False, True])
    events: list[str] = []
    splash = _FakeSplash()
    _use_splash(monkeypatch, splash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: events.append("install"),
        notify=lambda: events.append("notify"),
        opener=lambda port: None,
        dialog=lambda message: None,
    )

    assert code == 0
    assert events == ["notify", "install"]
    assert splash.stopped


@requires_posix
def test_main_already_healthy_does_not_notify(app_bundle: Path, tmp_path: Path) -> None:
    """FAR-3027: a launch that finds the service healthy stays silent."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18142)
    notifications: list[str] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        notify=lambda: notifications.append("notify"),
        opener=lambda port: None,
        dialog=lambda message: None,
    )

    assert code == 0
    assert not notifications


@requires_posix
def test_main_notification_failure_does_not_change_the_exit_code(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    """FAR-3027: a failing default notification must not fail the launch."""
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18143)
    answers = iter([False, True])

    def refuse(argv: list[str], **kwargs: object) -> None:
        raise OSError("osascript missing")

    monkeypatch.setattr(app_launch.subprocess, "run", refuse)
    splash = _FakeSplash()
    splash.polls = False
    _use_splash(monkeypatch, splash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: None,
        opener=lambda port: None,
        dialog=lambda message: None,
    )

    assert code == 0
    assert splash.stopped


@requires_posix
def test_main_start_failure_shows_the_dialog_and_returns_nonzero(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18125)
    dialogs: list[str] = []
    observed: dict[str, object] = {}
    splash = _FakeSplash()
    _use_splash(monkeypatch, splash)

    def dialog(message: str) -> None:
        observed["stopped"] = splash.stopped
        observed["error"] = splash.error
        dialogs.append(message)

    code = main(
        data_dir=data_dir,
        probe=lambda port: False,
        installer=lambda **kwargs: None,
        notify=lambda: None,
        opener=lambda port: None,
        dialog=dialog,
        timeout=0.0,
    )

    assert code == 1
    assert len(dialogs) == 1
    assert "launcher.log" in dialogs[0]
    assert str(data_dir / "launcher.log") in dialogs[0]
    assert observed == {"stopped": False, "error": "Farna Control did not become ready"}
    assert splash.stopped


@requires_posix
def test_main_rejects_an_invalid_state_before_installing(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, "bad-port")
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


@requires_posix
def test_main_reports_a_missing_bundle_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FARNA_CONTROL_FRONTEND_DIST", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_BUNDLED_BIN_DIR", raising=False)
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18126)
    dialogs: list[str] = []

    code = main(data_dir=data_dir, probe=lambda port: True, dialog=dialogs.append)

    assert code == 1
    assert len(dialogs) == 1
    assert "cannot locate" in dialogs[0]


@requires_posix
def test_main_validates_the_launcher_even_when_the_service_is_healthy(app_bundle: Path, tmp_path: Path) -> None:
    launcher = app_bundle / "Contents" / "MacOS" / "FarnaControl"
    launcher.unlink()
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18129)
    dialogs: list[str] = []

    code = main(data_dir=data_dir, probe=lambda port: True, dialog=dialogs.append)

    assert code == 1
    assert len(dialogs) == 1
    assert "missing its executable launcher" in dialogs[0]
    assert str(data_dir / "launcher.log") in dialogs[0]


@requires_posix
def test_main_refuses_a_dmg_or_translocated_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(
        "FARNA_CONTROL_FRONTEND_DIST",
        "/Volumes/Farna Control/Farna Control.app/Contents/Resources/bundle/frontend-dist",
    )
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18130)
    dialogs: list[str] = []

    code = main(data_dir=data_dir, probe=lambda port: True, dialog=dialogs.append)

    assert code == 1
    assert "Drag Farna Control to Applications" in dialogs[0]


@pytest.mark.parametrize(
    "bundle_root",
    [
        pytest.param("/Volumes/Farna Control/Farna Control.app", marks=requires_posix),
        "/private/var/folders/x/AppTranslocation/ABC/d/Farna Control.app",
    ],
)
def test_main_refuses_a_bad_location_before_the_default_migration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bundle_root: str) -> None:
    """FAR-3021: a DMG/translocated launch must not touch the real legacy data/agent."""
    monkeypatch.setenv("FARNA_CONTROL_FRONTEND_DIST", f"{bundle_root}/Contents/Resources/bundle/frontend-dist")
    data_dir = tmp_path / "default-data"
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: data_dir)
    migrated: list[Path] = []
    dialogs: list[str] = []

    code = main(
        probe=lambda port: True,
        opener=lambda port: None,
        dialog=dialogs.append,
        migrate=migrated.append,
    )

    assert code == 1
    assert not migrated
    assert "Drag Farna Control to Applications" in dialogs[0]


def test_main_reports_a_migration_failure(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "default-data"
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: data_dir)
    monkeypatch.delenv("FARNA_CONTROL_DATA_DIR", raising=False)
    dialogs: list[str] = []

    def failing_migrate(path: Path) -> None:
        raise LaunchError("the pre-rebrand service is still loaded")

    code = main(probe=lambda port: True, opener=lambda port: None, dialog=dialogs.append, migrate=failing_migrate)

    assert code == 1
    assert "still loaded" in dialogs[0]


def test_main_reports_a_data_dir_create_failure(app_bundle: Path, tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("file", encoding="utf-8")
    dialogs: list[str] = []

    code = main(data_dir=blocked, probe=lambda port: True, opener=lambda port: None, dialog=dialogs.append)

    assert code == 1
    assert "could not create" in dialogs[0]


@requires_posix
def test_main_reports_an_installer_failure(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18127)
    dialogs: list[str] = []
    splash = _FakeSplash()
    _use_splash(monkeypatch, splash)

    def failing_installer(**kwargs: object) -> None:
        raise RuntimeError("launchctl load failed")

    code = main(
        data_dir=data_dir,
        probe=lambda port: False,
        installer=failing_installer,
        notify=lambda: None,
        opener=lambda port: None,
        dialog=dialogs.append,
    )

    assert code == 1
    assert len(dialogs) == 1
    assert "could not start the Farna Control service" in dialogs[0]
    assert "launchctl load failed" in dialogs[0]
    assert splash.error == "could not start the Farna Control service: launchctl load failed"
    assert splash.stopped


@requires_posix
def test_main_reports_an_opener_failure(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18128)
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


@requires_posix
def test_main_without_a_data_dir_uses_the_default(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "default-data"
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: data_dir)
    _seed_launcher_state(data_dir, 18000)
    opened: list[int] = []
    migrated: list[Path] = []

    code = main(
        probe=lambda port: True,
        opener=opened.append,
        dialog=lambda message: None,
        migrate=migrated.append,
    )

    assert code == 0
    assert data_dir.is_dir()
    assert opened == [18000]
    assert migrated == [data_dir]


@requires_posix
def test_main_honours_the_data_dir_env(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    env_dir = tmp_path / "env-data"
    _seed_launcher_state(env_dir, 18131)
    monkeypatch.setenv("FARNA_CONTROL_DATA_DIR", str(env_dir))
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: pytest.fail("default_data_dir must not be used"))
    opened: list[int] = []

    code = main(probe=lambda port: True, opener=opened.append, dialog=lambda message: None)

    assert code == 0
    assert opened == [18131]


@requires_posix
def test_main_runs_migration_for_the_default_data_dir(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "default-data"
    _seed_launcher_state(data_dir, 18132)
    monkeypatch.delenv("FARNA_CONTROL_DATA_DIR", raising=False)
    monkeypatch.setattr(app_launch, "default_data_dir", lambda: data_dir)
    migrated: list[Path] = []

    code = main(
        probe=lambda port: True,
        opener=lambda port: None,
        dialog=lambda message: None,
        migrate=migrated.append,
    )

    assert code == 0
    assert migrated == [data_dir]


@requires_posix
def test_main_skips_migration_for_an_explicit_data_dir(app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18133)
    migrated: list[Path] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        opener=lambda port: None,
        dialog=lambda message: None,
        migrate=migrated.append,
    )

    assert code == 0
    assert not migrated


def test_main_reports_a_default_data_dir_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> Path:
        raise RuntimeError("no usable data dir")

    monkeypatch.setattr(app_launch, "default_data_dir", refuse)
    dialogs: list[str] = []

    code = main(dialog=dialogs.append)

    assert code == 1
    assert dialogs == ["no usable data dir"]


@requires_posix
def test_main_already_ready_skips_the_splash(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18159)
    opened: list[int] = []
    _refuse_splash(monkeypatch, "the splash must not start when the service is ready")

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert opened == [18159]


@requires_posix
def test_main_not_ready_opens_the_splash_before_installing_and_redirects(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18160)
    answers = iter([False, True])
    events: list[str] = []
    splash = _FakeSplash(events)
    _use_splash(monkeypatch, splash)
    monkeypatch.setattr(app_launch, "SPLASH_REDIRECT_TIMEOUT_SECONDS", 0.25)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: events.append("install"),
        notify=lambda: None,
        opener=lambda port: events.append(f"open:{port}"),
        dialog=lambda message: None,
    )

    assert code == 0
    assert splash.started
    assert splash.ready_target == "http://127.0.0.1:18160/"
    assert splash.redirect_timeout == 0.25
    assert splash.stopped
    assert events.index("splash-start") < events.index(f"open:{_FakeSplash.port}")
    assert events.index(f"open:{_FakeSplash.port}") < events.index("install")


@requires_posix
def test_main_splash_falls_back_to_opening_the_target(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18161)
    answers = iter([False, True])
    opened: list[int] = []
    splash = _FakeSplash()
    splash.polls = False
    _use_splash(monkeypatch, splash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: None,
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert splash.stopped
    assert opened == [_FakeSplash.port, 18161]


@requires_posix
def test_main_splash_start_failure_continues_without_it(
    monkeypatch: pytest.MonkeyPatch,
    app_bundle: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18162)
    answers = iter([False, True])
    opened: list[int] = []
    monkeypatch.setattr(app_launch, "SPLASH_FACTORY", _RaisingSplash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: None,
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert opened == [18162]
    assert "could not start the boot splash" in capsys.readouterr().err


@requires_posix
def test_main_splash_start_failure_on_a_version_restart_continues_without_it(
    monkeypatch: pytest.MonkeyPatch,
    app_bundle: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18168)
    opened: list[int] = []
    monkeypatch.setattr(app_launch, "SPLASH_FACTORY", _RaisingSplash)

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: None,
        notify=lambda: None,
        opener=opened.append,
        dialog=lambda message: None,
        running_version=lambda _port: "0.4.1",
        current_version=lambda _root: APP_VERSION,
    )

    assert code == 0
    assert opened == [18168]
    assert "could not start the boot splash" in capsys.readouterr().err


@requires_posix
def test_main_splash_open_failure_continues_to_the_redirect(
    monkeypatch: pytest.MonkeyPatch,
    app_bundle: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18163)
    answers = iter([False, True])
    opened: list[int] = []
    splash = _FakeSplash()
    _use_splash(monkeypatch, splash)

    def opener(port: int) -> None:
        if port == _FakeSplash.port:
            raise LaunchError("no browser")
        opened.append(port)

    code = main(
        data_dir=data_dir,
        probe=lambda port: next(answers),
        installer=lambda **kwargs: None,
        notify=lambda: None,
        opener=opener,
        dialog=lambda message: None,
    )

    assert code == 0
    assert splash.ready_target == "http://127.0.0.1:18163/"
    assert splash.stopped
    assert not opened
    assert "could not open the boot splash" in capsys.readouterr().err


@requires_posix
def test_main_no_open_env_skips_the_splash_and_browser(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18164)
    monkeypatch.setenv("FARNA_CONTROL_NO_OPEN", "1")
    _refuse_splash(monkeypatch, "must not start the splash")

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: pytest.fail("must not install a healthy service"),
        opener=lambda port: pytest.fail("must not open a browser"),
        dialog=lambda message: None,
    )

    assert code == 0


@requires_posix
def test_main_no_open_env_value_other_than_one_keeps_the_ui(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18165)
    monkeypatch.setenv("FARNA_CONTROL_NO_OPEN", "0")
    opened: list[int] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        opener=opened.append,
        dialog=lambda message: None,
    )

    assert code == 0
    assert opened == [18165]


@requires_posix
def test_main_no_open_argv_flag_skips_the_splash_and_browser(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18166)
    monkeypatch.delenv("FARNA_CONTROL_NO_OPEN", raising=False)
    monkeypatch.setattr(sys, "argv", ["farna-control", "--no-open"])
    _refuse_splash(monkeypatch, "must not start the splash")

    code = main(
        data_dir=data_dir,
        probe=lambda port: True,
        installer=lambda **kwargs: pytest.fail("must not install a healthy service"),
        opener=lambda port: pytest.fail("must not open a browser"),
        dialog=lambda message: None,
    )

    assert code == 0


@requires_posix
def test_main_no_open_still_starts_the_service(monkeypatch: pytest.MonkeyPatch, app_bundle: Path, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_launcher_state(data_dir, 18167)
    monkeypatch.setenv("FARNA_CONTROL_NO_OPEN", "1")
    _refuse_splash(monkeypatch, "must not start the splash")
    installed: list[dict[str, Any]] = []

    code = main(
        data_dir=data_dir,
        probe=lambda port: False,
        installer=lambda **kwargs: installed.append(kwargs),
        notify=lambda: None,
        opener=lambda port: pytest.fail("must not open a browser"),
        dialog=lambda message: None,
    )

    assert code == 0
    assert len(installed) == 1


def test_wait_until_ready_treats_an_invalid_state_as_not_ready(tmp_path: Path) -> None:
    (tmp_path / state_module.STATE_FILENAME).write_text("{broken", encoding="utf-8")
    slept: list[float] = []

    port = app_launch._wait_until_ready(
        tmp_path,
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
        tmp_path,
        probe=lambda candidate: False,
        clock=lambda: next(ticks),
        sleep=slept.append,
        timeout=5.0,
        interval=0.5,
    )

    assert port is None
    assert slept == [0.5]
