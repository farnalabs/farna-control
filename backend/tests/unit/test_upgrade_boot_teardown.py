"""FAR-3115 - the upgrade boot's teardown must PROVE the system worker is gone.

The upgrade boots the new bundle as a foreground ``launcher start`` child and
then tears it down. A process-group kill alone cannot prove the SAQ system
worker died: the supervisor spawns every child through a shim in its OWN
session (``farna.launcher.supervisor._default_spawner``), so the group signal
reaches the launcher only. Nightly run 48621693578 reported a successful
in-place upgrade, then the next start refused because the orphaned worker still
held ``127.0.0.1:8081``.

These tests pin the acceptance properties of the fix:

* the booted stack is stopped through the VERIFIED stop path (``request_stop``
  for the boot's data dir), with the process-group kill only as the fallback;
* the teardown waits for the system worker's port and succeeds once it frees;
* a port that stays held fails the upgrade loudly, naming the holder, and never
  reports success;
* a boot that failed before the runtime manifest existed still tears down via
  the process group;
* the port must STAY free for a settle window that covers the measured ~16s
  late-bind latency, and the loop polls for the whole window;
* a late binder is reaped ONLY when the boot can prove it started it, and an
  unproven holder is left alone with the loud failure naming it.
"""

from __future__ import annotations

import signal
import subprocess
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from farna.launcher import upgrade as upgrade_module
from farna.launcher.port_holder import PortHolder
from farna.launcher.supervisor import HeldSystemPort, LauncherError, ProcessIdentity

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
        patch.object(upgrade_module, "_settle_system_worker_port", return_value=None),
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
        patch.object(upgrade_module, "_settle_system_worker_port", return_value=None),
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
        patch.object(upgrade_module, "_settle_system_worker_port", return_value=None),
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
        patch.object(upgrade_module, "_settle_system_worker_port", return_value=None),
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
        patch.object(upgrade_module, "_settle_system_worker_port", return_value=None),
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


# ---------------------------------------------------------------------------
# (e) a single "free" observation is not proof: the worker can bind LATE
#
# Canary run 48652887969: run_boot reported success ("upgraded 0.4.8 -> 0.4.8")
# and its port check passed, yet ~16s later the harness stop found PID 100076
# holding 127.0.0.1:8081. The supervisor spawns the SAQ system worker through a
# shim in its OWN session, so a boot stopped while that worker was still
# starting can bind the port AFTER the bounded port wait returned free. The
# teardown therefore settles on the port (must STAY free) and reaps a holder
# that appears inside the window.
# ---------------------------------------------------------------------------


def _fast_settle_windows() -> ExitStack:
    """Patches that keep the settle/reap windows short in tests."""
    stack = ExitStack()
    stack.enter_context(patch.object(upgrade_module, "_BOOT_PORT_SETTLE_SECONDS", 0.05))
    stack.enter_context(patch.object(upgrade_module, "_BOOT_PORT_SETTLE_POLL_SECONDS", 0.002))
    stack.enter_context(patch.object(upgrade_module, "_BOOT_REAP_GRACE_SECONDS", 0.01))
    stack.enter_context(patch.object(upgrade_module, "_BOOT_REAP_SETTLE_SECONDS", 0.01))
    return stack


def test_a_port_that_stays_free_is_settled_without_reaping(tmp_path: Path) -> None:
    """A port free for the whole settle window returns with no reap.

    The teardown must POLL (a single free observation is what missed the late
    binder) yet touch nothing when it stays free.
    """
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", return_value=True) as port_free,
        patch.object(upgrade_module, "find_port_holder") as find_holder,
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    # More than one observation proves the port was SETTLED on, not trusted
    # after the first "free" reading.
    assert port_free.call_count >= 2
    find_holder.assert_not_called()


def test_a_holder_appearing_during_the_settle_window_is_reaped(tmp_path: Path) -> None:
    """A worker that binds AFTER the port wait went free is SIGTERMed, then the boot succeeds."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    state = {"free": False}
    calls = {"n": 0}
    signals: list[tuple[int, int]] = []

    def fake_port_free(port: int, *, host: str = "127.0.0.1") -> bool:
        calls["n"] += 1
        # First settle poll: still free (the wait below it returned free). The
        # next poll sees the late binder.
        return True if calls["n"] == 1 else state["free"]

    def fake_kill(pid: int, signum: int) -> None:
        signals.append((pid, signum))
        if signum == signal.SIGTERM:
            state["free"] = True  # the reaped worker released the port

    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", side_effect=fake_port_free),
        patch.object(upgrade_module, "find_port_holder", return_value=PortHolder(pid=300076, command="python3")),
        patch.object(upgrade_module, "read_proc_starttime", return_value=123),
        patch.object(upgrade_module, "_identity_is_current", return_value=True),
        # The holder was captured in the boot's descendant snapshot before the
        # verified stop, which is how ownership is proven after reparenting.
        patch.object(
            upgrade_module,
            "_boot_descendant_snapshot",
            return_value=[ProcessIdentity(pid=300076, starttime=123)],
        ),
        patch("os.kill", side_effect=fake_kill),
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    assert signals == [(300076, signal.SIGTERM)]
    assert calls["n"] >= 2


def test_a_holder_that_survives_the_reap_fails_loudly_naming_it(tmp_path: Path) -> None:
    """A worker that survives SIGTERM and SIGKILL makes the teardown FAIL, naming it."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    signals: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        signals.append((pid, signum))  # never frees the port: the worker survives

    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", return_value=False),
        patch.object(upgrade_module, "find_port_holder", return_value=PortHolder(pid=300777, command="python3")),
        patch.object(upgrade_module, "read_proc_starttime", return_value=456),
        patch.object(upgrade_module, "_identity_is_current", return_value=True),
        patch.object(
            upgrade_module,
            "_boot_descendant_snapshot",
            return_value=[ProcessIdentity(pid=300777, starttime=456)],
        ),
        patch("os.kill", side_effect=fake_kill),
        pytest.raises(upgrade_module.UpgradeError) as caught,
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    message = str(caught.value)
    assert "300777" in message
    assert "8081" in message
    assert "nothing was left safely stopped" in message
    # SIGTERM first, then the identity-checked SIGKILL escalation.
    assert signals == [(300777, signal.SIGTERM), (300777, signal.SIGKILL)]


def test_an_unidentified_holder_that_frees_during_the_grace_succeeds(tmp_path: Path) -> None:
    """A bound-but-unnamed port has nothing safe to signal: it is waited on, not killed."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    calls = {"n": 0}

    def fake_port_free(port: int, *, host: str = "127.0.0.1") -> bool:
        calls["n"] += 1
        # Free on the first settle poll, then the (unnamed) holder appears, then
        # it frees again within the reap grace.
        return calls["n"] != 2

    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", side_effect=fake_port_free),
        patch.object(upgrade_module, "find_port_holder", return_value=None),
        patch("os.kill") as kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    kill.assert_not_called()


def test_an_unidentified_holder_that_stays_held_fails_loudly(tmp_path: Path) -> None:
    """A bound port whose owner cannot be named still fails the teardown, never silently."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", return_value=False),
        patch.object(upgrade_module, "find_port_holder", return_value=None),
        pytest.raises(upgrade_module.UpgradeError) as caught,
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    message = str(caught.value)
    assert "8081" in message
    assert "could not be identified" in message
    assert "nothing was left safely stopped" in message


def test_a_holder_that_exits_before_the_signal_is_not_signalled(tmp_path: Path) -> None:
    """A holder whose identity is already stale is never signalled; the port is just re-checked."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    calls = {"n": 0}

    def fake_port_free(port: int, *, host: str = "127.0.0.1") -> bool:
        calls["n"] += 1
        return calls["n"] != 2  # free, holder appears, then free again

    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", side_effect=fake_port_free),
        patch.object(upgrade_module, "find_port_holder", return_value=PortHolder(pid=300555, command="python3")),
        patch.object(upgrade_module, "read_proc_starttime", return_value=111),
        patch.object(upgrade_module, "_identity_is_current", return_value=False),
        patch("os.kill") as kill,
    ):
        assert upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000) == 0

    kill.assert_not_called()


def test_a_holder_that_goes_stale_after_sigterm_is_not_sigkilled(tmp_path: Path) -> None:
    """The SIGKILL escalation is identity-checked: a PID recycled after SIGTERM is not killed."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    signals: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        signals.append((pid, signum))  # never frees the port

    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "loopback_port_is_free", return_value=False),
        patch.object(upgrade_module, "find_port_holder", return_value=PortHolder(pid=300666, command="python3")),
        patch.object(upgrade_module, "read_proc_starttime", return_value=222),
        patch.object(upgrade_module, "_identity_is_current", side_effect=[True, False]),
        patch.object(
            upgrade_module,
            "_boot_descendant_snapshot",
            return_value=[ProcessIdentity(pid=300666, starttime=222)],
        ),
        patch.object(upgrade_module, "_kill_quietly") as kill_quietly,
        patch("os.kill", side_effect=fake_kill),
        pytest.raises(upgrade_module.UpgradeError) as caught,
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    assert signals == [(300666, signal.SIGTERM)]
    kill_quietly.assert_not_called()
    assert "300666" in str(caught.value)


# ---------------------------------------------------------------------------
# (f) the settle window covers the MEASURED late-bind latency, and it POLLS
#
# Canary run 48652887969 bound 8081 ~16s after run_boot reported success, so a
# 5s settle window could not have caught it. The documented latency is defined
# once in the module (``_DOCUMENTED_LATE_BIND_SECONDS``); these tests pin the
# window against it and prove the loop keeps polling for the whole window.
# ---------------------------------------------------------------------------


def test_the_settle_window_covers_the_documented_late_bind_latency() -> None:
    """A settle window shorter than the measured 16s late bind would miss the worker."""
    assert upgrade_module._DOCUMENTED_LATE_BIND_SECONDS >= 16.0
    # At least the measured latency PLUS a margin: one sample from one host
    # cannot be the window, and a future shrink must fail here.
    assert upgrade_module._BOOT_PORT_SETTLE_SECONDS >= upgrade_module._DOCUMENTED_LATE_BIND_SECONDS + 2.0


def test_the_settle_loop_polls_for_the_full_window_not_a_single_sleep() -> None:
    """A free port is observed repeatedly until the deadline, never trusted once."""
    clock = {"now": 1000.0}
    observations: list[float] = []
    sleeps: list[float] = []

    def fake_clock() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    def fake_port_free(port: int) -> bool:
        observations.append(clock["now"])
        return True

    with patch.object(upgrade_module, "_BOOT_PORT_SETTLE_SECONDS", 1.0):
        result = upgrade_module._settle_system_worker_port(
            8081,
            boot_pid=4242,
            data_dir=Path("/tmp/data"),
            boot_children=[],
            clock=fake_clock,
            sleep=fake_sleep,
            port_is_free=fake_port_free,
        )

    assert result is None
    # The first reading, then every poll until the deadline: a single
    # sleep-then-check would leave exactly one observation.
    assert observations[0] == 1000.0
    assert observations[-1] >= 1001.0
    assert len(observations) > 1
    assert sleeps == [upgrade_module._BOOT_PORT_SETTLE_POLL_SECONDS] * len(sleeps)


# ---------------------------------------------------------------------------
# (g) the reaper only signals a holder the boot can PROVE it started
# ---------------------------------------------------------------------------


def _reap_with_holder(
    *,
    holder: PortHolder,
    starttime: int,
    boot_children: list[ProcessIdentity],
    data_dir: Path,
) -> tuple[list[tuple[int, int]], HeldSystemPort | None]:
    """Drive one reap pass with a held port; return the signals and the result."""
    signals: list[tuple[int, int]] = []

    def fake_kill(pid: int, signum: int) -> None:
        signals.append((pid, signum))

    with (
        patch.object(upgrade_module, "find_port_holder", return_value=holder),
        patch.object(upgrade_module, "read_proc_starttime", return_value=starttime),
        patch.object(upgrade_module, "_identity_is_current", return_value=True),
        patch.object(upgrade_module, "_await_boot_port_free", return_value=True),
        patch("os.kill", side_effect=fake_kill),
    ):
        held = upgrade_module._reap_boot_system_worker(
            8081,
            boot_pid=4242,
            data_dir=data_dir,
            boot_children=boot_children,
        )

    return signals, held


def test_a_snapshot_proven_holder_is_reaped(tmp_path: Path) -> None:
    """A holder present in the pre-stop descendant snapshot is signalled (SIGTERM)."""
    holder = PortHolder(pid=300900, command="python3")
    signals, held = _reap_with_holder(
        holder=holder,
        starttime=777,
        boot_children=[ProcessIdentity(pid=300900, starttime=777)],
        data_dir=tmp_path / "data",
    )
    assert signals == [(300900, signal.SIGTERM)]
    assert held is None


def test_a_holder_proven_by_a_live_parent_chain_is_reaped(tmp_path: Path) -> None:
    """A holder whose parent chain still reaches the boot pid is signalled."""
    holder = PortHolder(pid=300901, command="python3")
    parents = {300901: 300902, 300902: 4242}
    with patch.object(upgrade_module, "_parent_of", side_effect=parents.get):
        signals, held = _reap_with_holder(
            holder=holder,
            starttime=888,
            boot_children=[],
            data_dir=tmp_path / "data",
        )
    assert signals == [(300901, signal.SIGTERM)]
    assert held is None


def test_a_holder_proven_by_its_data_dir_reference_is_reaped(tmp_path: Path) -> None:
    """A holder whose command line names this boot's data dir is signalled."""
    holder = PortHolder(pid=300902, command="python3")
    data_dir = tmp_path / "data"
    with patch.object(
        upgrade_module,
        "_process_location_strings",
        return_value=["python", "-m", "farna.core.saq_worker", "--data-dir", str(data_dir)],
    ):
        signals, held = _reap_with_holder(
            holder=holder,
            starttime=999,
            boot_children=[],
            data_dir=data_dir,
        )
    assert signals == [(300902, signal.SIGTERM)]
    assert held is None


def test_an_unproven_holder_is_not_signalled_and_the_teardown_fails_loudly(tmp_path: Path) -> None:
    """No snapshot match, no live descent and no data-dir reference: never signalled."""
    data_dir = tmp_path / "data"
    process = _stub_process(running=True)
    holder = PortHolder(pid=300903, command="python3")
    with (
        _fast_settle_windows(),
        patch("farna.launcher.upgrade.subprocess.Popen", return_value=process),
        patch("farna.launcher.upgrade.tempfile.TemporaryFile", return_value=_stub_stderr()),
        patch("urllib.request.urlopen", return_value=_healthy_response()),
        patch.object(upgrade_module, "request_stop", return_value=0),
        patch.object(upgrade_module, "wait_for_system_port_free", return_value=None),
        patch.object(upgrade_module, "_boot_descendant_snapshot", return_value=[]),
        patch.object(upgrade_module, "loopback_port_is_free", return_value=False),
        patch.object(upgrade_module, "find_port_holder", return_value=holder),
        patch.object(upgrade_module, "read_proc_starttime", return_value=555),
        patch.object(upgrade_module, "_identity_is_current", return_value=True),
        patch.object(upgrade_module, "_parent_of", return_value=1),
        patch.object(upgrade_module, "_process_location_strings", return_value=[]),
        patch("os.kill") as kill,
        pytest.raises(upgrade_module.UpgradeError) as caught,
    ):
        upgrade_module.run_boot(_boot_argv(data_dir), api_port=8000)

    kill.assert_not_called()
    message = str(caught.value)
    assert "300903" in message
    assert "8081" in message
    assert "nothing was left safely stopped" in message


def test_snapshot_membership_requires_a_start_time_token() -> None:
    """An unreadable holder start time can never match by pid alone (recycled PID)."""
    snapshot = [ProcessIdentity(pid=300904, starttime=None)]
    identity = ProcessIdentity(pid=300904, starttime=None)
    assert upgrade_module._matches_snapshot(300904, identity, snapshot) is False
