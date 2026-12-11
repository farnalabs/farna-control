"""FAR-3115 - the upgrade boot's teardown must PROVE the system worker is gone.

The upgrade boots the new bundle as a foreground ``launcher start`` child and
then tears it down. A process-group kill alone cannot prove the SAQ system
worker died: the supervisor spawns every child through a shim in its OWN
session (``farna.launcher.supervisor._default_spawner``), so the group signal
reaches the launcher only. Nightly run 48621693578 reported a successful
in-place upgrade, then the next start refused because the orphaned worker still
held ``127.0.0.1:8081``.

These tests pin the four acceptance properties of the fix:

* the booted stack is stopped through the VERIFIED stop path (``request_stop``
  for the boot's data dir), with the process-group kill only as the fallback;
* the teardown waits for the system worker's port and succeeds once it frees;
* a port that stays held fails the upgrade loudly, naming the holder, and never
  reports success;
* a boot that failed before the runtime manifest existed still tears down via
  the process group.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from farna.launcher import upgrade as upgrade_module
from farna.launcher.port_holder import PortHolder
from farna.launcher.supervisor import HeldSystemPort, LauncherError

# ---------------------------------------------------------------------------
# Seams
# ---------------------------------------------------------------------------


def _boot_argv(data_dir: Path | None) -> list[str]:
    """A launcher boot argv, carrying ``--data-dir`` exactly when given."""
    argv = [str(data_dir.parent / "bundle" / "launcher") if data_dir else "/tmp/launcher", "start"]
    if data_dir is not None:
        argv.extend(["--data-dir", str(data_dir)])
    return argv


def _stub_process(*, running: bool, returncode: int = 0) -> MagicMock:
    process = MagicMock()
    process.poll.return_value = None if running else returncode
    process.pid = 4242
    process.returncode = returncode
    return process


def _stub_stderr(text: bytes = b"") -> MagicMock:
    stderr_file = MagicMock()
    stderr_file.read.return_value = text
    return stderr_file


def _healthy_response() -> MagicMock:
    response = MagicMock()
    response.status = 200
    response.read.return_value = b'{"status": "ok"}'
    response.__enter__ = lambda self: self
    response.__exit__ = MagicMock(return_value=False)
    return response


# ---------------------------------------------------------------------------
# (a) the verified stop path is PRIMARY, the process-group kill is the fallback
# ---------------------------------------------------------------------------


def test_teardown_uses_the_verified_stop_not_only_the_process_group(tmp_path: Path) -> None:
    """The boot is stopped through ``request_stop`` for ITS data dir."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0) as request_stop,
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "_terminate_boot_process_group") as group_kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    request_stop.assert_called_once_with(data_dir)
    # The process-group kill must NOT run when the verified stop proved the
    # booted stack gone: it is the fallback, never the primary teardown.
    group_kill.assert_not_called()


# ---------------------------------------------------------------------------
# (b) the teardown waits for the port and succeeds when it frees
# ---------------------------------------------------------------------------


def test_teardown_waits_for_the_system_port_and_succeeds_when_it_frees(tmp_path: Path) -> None:
    """A port that comes free passes the bisected, bounded wait and the boot succeeds."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None) as port_wait,
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    port_wait.assert_called_once_with(
        port=upgrade_module.system_worker_port(),
        timeout=upgrade_module._BOOT_PORT_FREE_TIMEOUT_SECONDS,
    )


# ---------------------------------------------------------------------------
# (c) a port that stays held fails loudly, naming the holder
# ---------------------------------------------------------------------------


def test_teardown_fails_loudly_naming_the_holder_when_the_port_stays_held(tmp_path: Path) -> None:
    """A leaked worker makes the boot raise (never return success), naming PID and port."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    held = HeldSystemPort(port=8081, holder=PortHolder(pid=100103, command="python3"))
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=held),
        pytest.raises(upgrade_module.UpgradeError) as caught,
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    message = str(caught.value)
    assert "8081" in message
    assert "100103" in message
    assert "system worker" in message
    assert "nothing was left safely stopped" in message


# ---------------------------------------------------------------------------
# (d) a boot that failed before the manifest exists still stops via the group
# ---------------------------------------------------------------------------


def test_boot_failed_before_the_manifest_still_tears_down_via_the_process_group(tmp_path: Path) -> None:
    """A refused verified stop (no manifest / no holder) falls back to the group kill."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=False, returncode=1)
    refusal = LauncherError(f"Refusing to stop: the data dir {data_dir} is locked but no holder is recorded")
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr(b"boot failed\n")),
        patch.object(upgrade_module, "request_stop", side_effect=refusal) as request_stop,
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "_terminate_boot_process_group") as group_kill,
        pytest.raises(upgrade_module.UpgradeError, match="did not reach a healthy /healthz"),
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    request_stop.assert_called_once_with(data_dir)
    group_kill.assert_called_once_with(process)


# ---------------------------------------------------------------------------
# Fallback edges and argv parsing
# ---------------------------------------------------------------------------


def test_unconfirmed_verified_stop_falls_back_to_the_process_group(tmp_path: Path) -> None:
    """``request_stop`` reporting an unconfirmed stop still gets the group kill."""
    process = _stub_process(running=True)
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=1),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "_terminate_boot_process_group") as group_kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(tmp_path / "data"), api_port=8000) == 0

    group_kill.assert_called_once_with(process)


def test_boot_child_surviving_the_verified_stop_falls_back_to_the_process_group(tmp_path: Path) -> None:
    """A boot child still alive after the verified stop is killed by the fallback."""
    process = _stub_process(running=True)
    process.wait.side_effect = subprocess.TimeoutExpired("boot", 5)
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "_terminate_boot_process_group") as group_kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(tmp_path / "data"), api_port=8000) == 0

    group_kill.assert_called_once_with(process)


def test_boot_argv_without_a_data_dir_uses_the_process_group_only() -> None:
    """A synthetic boot argv (no ``--data-dir``) is not a launcher boot: group kill only."""
    process = _stub_process(running=True)
    with (
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop") as request_stop,
        patch.object(upgrade_module, "wait_for_system_port_free") as port_wait,
        patch.object(upgrade_module, "_terminate_boot_process_group") as group_kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(None), api_port=8000) == 0

    request_stop.assert_not_called()
    port_wait.assert_not_called()
    group_kill.assert_called_once_with(process)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["launcher", "start", "--data-dir", "/tmp/farna-data"], Path("/tmp/farna-data")),
        (["launcher", "start", "--data-dir=/tmp/farna-data"], Path("/tmp/farna-data")),
        (["launcher", "start"], None),
        (["launcher", "start", "--data-dir"], None),
        (["launcher", "start", "--data-dir="], None),
    ],
)
def test_boot_data_dir_reads_both_flag_forms(argv: list[str], expected: Path | None) -> None:
    """The data dir is read from the argv the boot was actually started with."""
    assert upgrade_module._boot_data_dir(argv) == expected
