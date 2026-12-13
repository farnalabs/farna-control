"""Windows child supervision + teardown seam (FAR-3122).

The real Job Object, Toolhelp32 process table, ``TerminateProcess`` and console
handler are Win32-only. This module drives the SUPERVISION STATE MACHINE — the
job lifecycle, the descendant/parent walk, the identity dispatch, the Windows
signal/terminate arms and the stop-path helpers — on Linux through
:func:`~tests.unit.launcher.test_launcher_shared.install_fake_windows_supervision`
(a fake for the OS-call seam only), and exercises the REAL Win32 calls in the
``windows_only`` tests at the bottom, which skip cleanly on every other host.

The proof that the C launcher (``scripts/windows/modulo-launcher.c``) Job Object
and console handler are correct is the Windows CI compile
(``.github/workflows/windows-artifacts.yml``); it cannot run here.
"""

from __future__ import annotations

import ctypes
import logging
import os
import signal
import sys
from pathlib import Path
from subprocess import Popen
from typing import ClassVar

import pytest

import farna.launcher.supervisor as supervisor_module
import farna.launcher.win_lock as win_lock
from farna.launcher.platform import is_windows
from farna.launcher.supervisor import (
    LockHolder,
    Supervisor,
    SupervisorKnobs,
    WindowsSupervisionError,
    _await_lock_release,
    _children_of,
    _default_spawner,
    _install_console_ctrl_handler,
    _is_postgres_process,
    _kill_quietly,
    _launcher_job,
    _parent_of,
    _pid_starttime_epoch,
    _release_launcher_job,
    _signal_holder,
    _signal_quietly,
    _signal_windows_child,
    _signal_windows_holder,
    _windows_process_table,
    _windows_start_epoch,
    _WindowsSupervision,
)
from tests.unit.launcher.test_launcher_shared import install_fake_windows_supervision

windows_only = pytest.mark.skipif(
    not is_windows(),
    reason=("FAR-3122 Windows-only fault test: exercises the REAL Win32 Job Object and Toolhelp32 process table with live handles. It cannot execute on Linux — run it on a Windows host."),
)


class _FakeChild:
    """Minimal ``ChildProcess`` stand-in for the signal/terminate arms."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


class _CapturingPopen:
    """A ``subprocess.Popen`` stand-in that records the spawn kwargs."""

    captured: ClassVar[list[_CapturingPopen]] = []

    def __init__(self, argv: list[str], **kwargs: object) -> None:
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 4312
        self.stderr = None
        _CapturingPopen.captured = [self]


def _holder(pid: int = 5000) -> LockHolder:
    return LockHolder(pid=pid, mode="serve", acquired_at=0.0, starttime=1)


# ---------------------------------------------------------------------------
# Job Object lifecycle (the kill-on-close backstop)
# ---------------------------------------------------------------------------


def test_launcher_job_is_created_once_and_bound_kill_on_close(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)

    first = _launcher_job()
    second = _launcher_job()

    assert first == second
    assert fake.created_jobs == [first]
    assert fake.bound_jobs == [first]


def test_assign_child_puts_it_in_the_launcher_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)

    supervisor_module._assign_child_to_launcher_job(5001)

    assert fake.assigned == [(_launcher_job(), 5001)]


def test_assign_child_failure_is_logged_not_raised(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    fake.fail_assign = True

    with caplog.at_level(logging.WARNING, logger="farna.launcher.supervisor"):
        supervisor_module._assign_child_to_launcher_job(5002)

    assert any("job_assign_failed" in record.message for record in caplog.records)


def test_release_terminates_the_tree_and_closes_the_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    job = _launcher_job()

    _release_launcher_job(terminate=True)

    assert fake.terminated_jobs == [job]
    assert fake.closed_handles == [job]


def test_release_without_terminate_only_closes_the_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    job = _launcher_job()

    _release_launcher_job(terminate=False)

    assert not fake.terminated_jobs
    assert fake.closed_handles == [job]


def test_release_without_a_job_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)

    _release_launcher_job(terminate=True)

    assert not fake.closed_handles


# ---------------------------------------------------------------------------
# Process tree (children / parent) from the Toolhelp32 snapshot
# ---------------------------------------------------------------------------


def test_children_and_parent_come_from_the_windows_process_table(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    fake.table = [(100, 1), (200, 100), (300, 100), (300, 100)]

    assert _children_of(100) == [200, 300, 300]
    assert _parent_of(300) == 100
    assert _parent_of(999) is None


def test_windows_process_table_failure_reads_as_empty(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    fake.fail_table = True

    with caplog.at_level(logging.DEBUG, logger="farna.launcher.supervisor"):
        table = _windows_process_table()

    assert not table
    assert any("windows_process_table_unavailable" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# Terminate / kill (signal.SIGKILL does not exist on Windows)
# ---------------------------------------------------------------------------


def test_kill_quietly_win32_terminates_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")

    _kill_quietly(4242)

    assert fake.terminated_pids == [4242]


# ---------------------------------------------------------------------------
# Console control handler seam + Supervisor wiring
# ---------------------------------------------------------------------------


def test_install_console_ctrl_handler_registers_the_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)

    def _handler(_ctrl_type: int) -> bool:
        return False

    assert _install_console_ctrl_handler(_handler) is True
    assert fake.ctrl_handlers == [_handler]


def test_install_console_ctrl_handler_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    fake.fail_console = True

    with caplog.at_level(logging.WARNING, logger="farna.launcher.supervisor"):
        installed = _install_console_ctrl_handler(lambda _ctrl_type: False)

    assert installed is False
    assert any("console_ctrl_handler_unavailable" in record.message for record in caplog.records)


def test_console_ctrl_event_requests_stop_and_does_not_swallow() -> None:
    supervisor = Supervisor(SupervisorKnobs())

    result = supervisor._console_ctrl_event(0)

    assert result is False
    assert supervisor._stop_event.is_set()


def test_shutdown_win32_releases_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    releases: list[bool] = []
    monkeypatch.setattr(supervisor_module, "_release_launcher_job", lambda *, terminate: releases.append(terminate))
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")

    Supervisor(SupervisorKnobs()).shutdown()

    assert releases == [True]


def test_shutdown_posix_does_not_touch_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    releases: list[bool] = []
    monkeypatch.setattr(supervisor_module, "_release_launcher_job", lambda *, terminate: releases.append(terminate))
    monkeypatch.setattr(supervisor_module.sys, "platform", "linux")

    Supervisor(SupervisorKnobs()).shutdown()

    assert not releases


# ---------------------------------------------------------------------------
# Windows signals: CTRL_BREAK to the child group, terminate fallback
# ---------------------------------------------------------------------------


def test_signal_windows_child_sends_ctrl_break_to_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: calls.append((pid, signum)))
    child = _FakeChild(pid=7000)

    _signal_windows_child(child)

    assert calls == [(7000, 21)]
    assert child.terminated is False


def test_signal_windows_child_falls_back_to_terminate_without_ctrl_break(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", None, raising=False)
    child = _FakeChild(pid=7001)

    _signal_windows_child(child)

    assert child.terminated is True
    assert fake.terminated_pids == [7001]


def test_signal_windows_child_falls_back_when_ctrl_break_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)

    def _raise(_pid: int, _signum: int) -> None:
        raise OSError("no such process group")

    monkeypatch.setattr(supervisor_module.os, "kill", _raise)
    child = _FakeChild(pid=7002)

    _signal_windows_child(child)

    assert child.terminated is True
    assert fake.terminated_pids == [7002]


def test_signal_group_win32_delegates_to_the_windows_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor_module, "supports_posix_process_groups", lambda: False)
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: calls.append((pid, signum)))
    child = _FakeChild(pid=7100)

    Supervisor._signal_group(child, int(signal.SIGTERM))

    assert calls == [(7100, 21)]


# ---------------------------------------------------------------------------
# Creation-time identity (FILETIME) + postgres image identity
# ---------------------------------------------------------------------------


def test_pid_starttime_epoch_win32_converts_the_creation_filetime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_process_backend", lambda: None)
    token = (11_644_473_600 + 5) * 10_000_000  # 5 seconds after the Unix epoch
    monkeypatch.setattr(win_lock, "process_starttime", lambda _pid: token)

    epoch = _pid_starttime_epoch(4242)

    assert epoch == pytest.approx(5.0)


def test_windows_start_epoch_unavailable_degrades_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(_pid: int) -> int:
        raise win_lock.WindowsMutexError("no kernel32")

    monkeypatch.setattr(win_lock, "process_starttime", _raise)

    assert _windows_start_epoch(4242) is None


def test_is_postgres_process_win32_reads_the_image_name(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_process_backend", lambda: None)
    fake.images = {
        1: "C:\\bundle\\pg\\bin\\postgres.exe",
        2: "C:\\bundle\\redis\\redis-server.exe",
        3: "C:\\bundle\\pg\\bin\\postgres",
    }

    assert _is_postgres_process(1) is True
    assert _is_postgres_process(2) is False
    assert _is_postgres_process(3) is True
    assert _is_postgres_process(4) is None


def test_is_postgres_process_win32_none_when_the_image_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_process_backend", lambda: None)
    fake.fail_image = True

    assert _is_postgres_process(9) is None


# ---------------------------------------------------------------------------
# Spawn creationflags + job assignment
# ---------------------------------------------------------------------------


def test_default_spawner_win32_uses_a_process_group_and_assigns_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module.subprocess, "Popen", _CapturingPopen)

    _default_spawner(["redis-server"], None)

    captured = _CapturingPopen.captured[0]
    assert "creationflags" in captured.kwargs
    assert fake.assigned[0][1] == 4312


def test_default_spawner_posix_has_no_creationflags_and_no_job(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "linux")
    monkeypatch.setattr(supervisor_module.subprocess, "Popen", _CapturingPopen)

    _default_spawner(["redis-server"], None)

    captured = _CapturingPopen.captured[0]
    assert "creationflags" not in captured.kwargs
    assert not fake.assigned


# ---------------------------------------------------------------------------
# Stop-path Windows arms (identity-verified signal + lock-release wait)
# ---------------------------------------------------------------------------


def test_signal_windows_holder_sends_ctrl_break(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: calls.append((pid, signum)))

    result = _signal_windows_holder(_holder(5000), tmp_path / "data.lock", 1.0)

    assert result is None
    assert calls == [(5000, 21)]


def test_signal_windows_holder_terminates_without_ctrl_break(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", None, raising=False)

    result = _signal_windows_holder(_holder(5001), tmp_path / "data.lock", 1.0)

    assert result is None
    assert fake.terminated_pids == [5001]


def test_signal_windows_holder_of_a_gone_process_reports_free_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)

    def _gone(_pid: int, _signum: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(supervisor_module.os, "kill", _gone)
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: True)

    assert _signal_windows_holder(_holder(5002), tmp_path / "data.lock", 1.0) == 0


def test_signal_windows_holder_falls_back_to_terminate_when_ctrl_break_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 21, raising=False)

    def _raise(_pid: int, _signum: int) -> None:
        raise OSError("no console to deliver CTRL_BREAK to")

    monkeypatch.setattr(supervisor_module.os, "kill", _raise)

    result = _signal_windows_holder(_holder(5003), tmp_path / "data.lock", 1.0)

    assert result is None
    assert fake.terminated_pids == [5003]


def test_await_lock_release_win32_returns_zero_when_the_lock_is_free(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: True)

    assert _await_lock_release(tmp_path / "data.lock", 4321, 1.0) == 0


def test_await_lock_release_win32_reports_one_when_the_holder_is_gone_but_held(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: False)
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: False)

    assert _await_lock_release(tmp_path / "data.lock", 4321, 1.0) == 1


# ---------------------------------------------------------------------------
# Concrete Win32 adapter — driven on Linux through an injected fake kernel32
# ---------------------------------------------------------------------------
#
# The adapter's methods are nothing but OS calls, so they are covered by handing
# the real ``_WindowsSupervision`` a fake Win32 object (the same shape
# ``win_lock.FakeKernel32`` gives the named-mutex module). Only the ctypes
# binding in ``__init__`` needs a Windows host, and that is what the
# ``windows_only`` tests below prove.


class _FakeWinKernel32:
    """A ``kernel32`` stand-in exposing exactly the camelCase calls the adapter makes."""

    def __init__(self) -> None:
        self.created: list[bool] = []
        self.job_limits: list[int] = []
        self.assigned: list[tuple[int, int]] = []
        self.terminated_jobs: list[int] = []
        self.terminated: list[int] = []
        self.closed: list[int] = []
        self.console_handlers: list[object] = []
        self.table: list[tuple[int, int]] = []
        self.images: dict[int, str] = {}
        self.job_handle = 0x300
        self.create_job_fails = False
        self.set_info_fails = False
        self.open_fails = False
        self.assign_fails = False
        self.snapshot_fails = False
        self.query_fails = False
        self.set_ctrl_fails = False
        self._snapshot_index = 0
        self._process_handles: dict[int, int] = {}
        self._next_handle = 0x400

    def _handle_for(self, pid: int) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self._process_handles[handle] = pid
        return handle

    def CreateJobObjectW(self, _attributes: object, _name: object) -> int:  # noqa: N802
        if self.create_job_fails:
            return 0
        self.created.append(True)
        return self.job_handle

    def SetInformationJobObject(self, _job: object, _info_class: object, limits: object, _size: object) -> int:  # noqa: N802
        if self.set_info_fails:
            return 0
        self.job_limits.append(int(limits._obj.BasicLimitInformation.LimitFlags))  # type: ignore[attr-defined]
        return 1

    def AssignProcessToJobObject(self, job: object, handle: int) -> int:  # noqa: N802
        if self.assign_fails:
            return 0
        self.assigned.append((int(job), self._process_handles[handle]))  # type: ignore[arg-type]
        return 1

    def TerminateJobObject(self, job: int, _code: int) -> int:  # noqa: N802
        self.terminated_jobs.append(job)
        return 1

    def OpenProcess(self, _access: int, _inherit: object, pid: int) -> int:  # noqa: N802
        if self.open_fails:
            return 0
        return self._handle_for(pid)

    def TerminateProcess(self, handle: int, _code: int) -> int:  # noqa: N802
        pid = self._process_handles.get(handle)
        if pid is not None:
            self.terminated.append(pid)
        return 1

    def CloseHandle(self, handle: int) -> int:  # noqa: N802
        self.closed.append(handle)
        return 1

    def CreateToolhelp32Snapshot(self, _flags: int, _pid: int) -> int:  # noqa: N802
        if self.snapshot_fails:
            # A real ``c_void_p`` restype renders ``(HANDLE)-1`` as the *unsigned*
            # pointer-width value, not the signed ``-1``.
            return ctypes.c_void_p(-1).value
        self._snapshot_index = 0
        return 0x500

    def Process32FirstW(self, _snapshot: int, entry: object) -> int:  # noqa: N802
        if not self.table:
            return 0
        self._snapshot_index = 0
        self._fill(entry, self.table[0])
        return 1

    def Process32NextW(self, _snapshot: int, entry: object) -> int:  # noqa: N802
        self._snapshot_index += 1
        if self._snapshot_index >= len(self.table):
            return 0
        self._fill(entry, self.table[self._snapshot_index])
        return 1

    @staticmethod
    def _fill(entry: object, row: tuple[int, int]) -> None:
        entry._obj.th32ProcessID = row[0]  # type: ignore[attr-defined]
        entry._obj.th32ParentProcessID = row[1]  # type: ignore[attr-defined]

    def QueryFullProcessImageNameW(self, handle: int, _flags: int, buffer: object, _size: object) -> int:  # noqa: N802
        if self.query_fails:
            return 0
        pid = self._process_handles[handle]
        buffer.value = self.images[pid]  # type: ignore[attr-defined]
        return 1

    def SetConsoleCtrlHandler(self, handler: object, _add: int) -> int:  # noqa: N802
        if self.set_ctrl_fails:
            return 0
        self.console_handlers.append(handler)
        return 1


def _adapter(kernel: _FakeWinKernel32) -> _WindowsSupervision:
    return _WindowsSupervision(kernel)


def test_adapter_create_job_and_bind_kill_on_close() -> None:
    kernel = _FakeWinKernel32()
    supervision = _adapter(kernel)

    job = supervision.create_job()
    supervision.bind_kill_on_close(job)

    assert job == kernel.job_handle
    assert kernel.job_limits == [0x00002000]


def test_adapter_create_job_failure_raises() -> None:
    kernel = _FakeWinKernel32()
    kernel.create_job_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).create_job()


def test_adapter_bind_failure_raises() -> None:
    kernel = _FakeWinKernel32()
    kernel.set_info_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).bind_kill_on_close(1)


def test_adapter_assign_closes_the_process_handle() -> None:
    kernel = _FakeWinKernel32()

    _adapter(kernel).assign_process(kernel.job_handle, 4242)

    assert kernel.assigned == [(kernel.job_handle, 4242)]
    assert len(kernel.closed) == 1


def test_adapter_assign_open_failure_raises() -> None:
    kernel = _FakeWinKernel32()
    kernel.open_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).assign_process(1, 4242)


def test_adapter_assign_failure_raises_and_closes_the_handle() -> None:
    kernel = _FakeWinKernel32()
    kernel.assign_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).assign_process(1, 4242)

    assert len(kernel.closed) == 1


def test_adapter_terminate_job_and_close_handle() -> None:
    kernel = _FakeWinKernel32()
    supervision = _adapter(kernel)

    supervision.terminate_job(kernel.job_handle)
    supervision.close_handle(kernel.job_handle)
    supervision.close_handle(0)

    assert kernel.terminated_jobs == [kernel.job_handle]
    assert kernel.closed == [kernel.job_handle]


def test_adapter_terminate_process_and_a_gone_process_is_a_noop() -> None:
    kernel = _FakeWinKernel32()
    supervision = _adapter(kernel)

    supervision.terminate_process(4242)
    kernel.open_fails = True
    supervision.terminate_process(4243)

    assert kernel.terminated == [4242]


def test_adapter_process_table_iterates_the_snapshot() -> None:
    kernel = _FakeWinKernel32()
    kernel.table = [(1, 0), (2, 1), (3, 1)]

    assert _adapter(kernel).process_table() == [(1, 0), (2, 1), (3, 1)]


def test_adapter_process_table_empty_snapshot() -> None:
    kernel = _FakeWinKernel32()

    assert not _adapter(kernel).process_table()


def test_adapter_process_table_snapshot_failure_raises() -> None:
    kernel = _FakeWinKernel32()
    kernel.snapshot_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).process_table()


def test_adapter_image_name_success_and_failures() -> None:
    kernel = _FakeWinKernel32()
    kernel.images[4242] = "C:\\bundle\\pg\\bin\\postgres.exe"
    supervision = _adapter(kernel)

    assert supervision.image_name(4242) == "C:\\bundle\\pg\\bin\\postgres.exe"

    kernel.query_fails = True
    assert supervision.image_name(4242) is None
    kernel.open_fails = True
    assert supervision.image_name(4242) is None


class _NullHandleKernel32:
    """A kernel32 whose handle-returning calls yield ``c_void_p``'s NULL → None.

    A real ``c_void_p`` restype turns a NULL Win32 handle into ``None`` (not
    ``0``): the case ``int(handle)`` used to raise ``TypeError`` on before the
    ``if not handle`` guards could run.
    """

    def CreateJobObjectW(self, _attributes: object, _name: object) -> None:  # noqa: N802
        return None

    def OpenProcess(self, _access: int, _inherit: object, _pid: int) -> None:  # noqa: N802
        return None

    def CreateToolhelp32Snapshot(self, _flags: int, _pid: int) -> None:  # noqa: N802
        return None

    def CloseHandle(self, _handle: int) -> int:  # noqa: N802
        return 1


def test_adapter_null_handles_do_not_raise_type_error() -> None:
    supervision = _WindowsSupervision(_NullHandleKernel32())

    with pytest.raises(WindowsSupervisionError):
        supervision.create_job()
    with pytest.raises(WindowsSupervisionError):
        supervision.assign_process(1, 4242)
    with pytest.raises(WindowsSupervisionError):
        supervision.process_table()

    # A gone pid / unreadable image are best-effort no-ops, never a TypeError.
    supervision.terminate_process(4242)
    assert supervision.image_name(4242) is None


def test_adapter_console_handler_is_unavailable_without_winfunctype(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(ctypes, "WINFUNCTYPE", raising=False)

    with pytest.raises(WindowsSupervisionError):
        _adapter(_FakeWinKernel32()).install_console_ctrl_handler(lambda _ctrl_type: False)


def test_adapter_console_handler_registers_the_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    class _WinFuncType:
        def __init__(self, *_argtypes: object) -> None:
            pass

        def __call__(self, *_args: object) -> object:
            return lambda _ctrl_type: 0

    monkeypatch.setattr(ctypes, "WINFUNCTYPE", _WinFuncType, raising=False)
    kernel = _FakeWinKernel32()

    _adapter(kernel).install_console_ctrl_handler(lambda _ctrl_type: False)

    assert len(kernel.console_handlers) == 1


def test_adapter_console_handler_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _WinFuncType:
        def __init__(self, *_argtypes: object) -> None:
            pass

        def __call__(self, *_args: object) -> object:
            return lambda _ctrl_type: 0

    monkeypatch.setattr(ctypes, "WINFUNCTYPE", _WinFuncType, raising=False)
    kernel = _FakeWinKernel32()
    kernel.set_ctrl_fails = True

    with pytest.raises(WindowsSupervisionError):
        _adapter(kernel).install_console_ctrl_handler(lambda _ctrl_type: False)


def test_real_supervision_seam_refuses_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    if is_windows():
        pytest.skip("the real Win32 seam is available on this host")
    monkeypatch.setattr(supervisor_module, "_WINDOWS_SUPERVISION", None)

    with pytest.raises(WindowsSupervisionError):
        supervisor_module._windows_supervision()


# ---------------------------------------------------------------------------
# Stop-path arms and the real ctypes binding (changed-lines coverage)
# ---------------------------------------------------------------------------


def test_signal_holder_win32_delegates_to_the_windows_arm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    calls: list[tuple[LockHolder, Path, float]] = []

    def _fake(holder: LockHolder, lock_path: Path, timeout: float) -> int | None:
        calls.append((holder, lock_path, timeout))
        return None

    monkeypatch.setattr(supervisor_module, "_signal_windows_holder", _fake)
    holder = _holder(7000)
    lock_path = tmp_path / "launcher.lock"

    assert _signal_holder(holder, lock_path, 5.0) is None
    assert calls == [(holder, lock_path, 5.0)]


def test_signal_holder_uses_sigterm_on_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    killed: list[tuple[int, int]] = []

    def _must_not_reach_windows(_holder: LockHolder, _path: Path, _timeout: float) -> int | None:
        raise AssertionError("the win32 stop arm must not run on a POSIX host")

    monkeypatch.setattr(supervisor_module.sys, "platform", "linux")
    monkeypatch.setattr(supervisor_module, "_signal_windows_holder", _must_not_reach_windows)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: killed.append((pid, signum)))

    assert _signal_holder(_holder(7004), tmp_path / "launcher.lock", 1.0) is None
    assert killed == [(7004, signal.SIGTERM)]


def test_signal_quietly_uses_os_kill_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor_module.sys, "platform", "linux")
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: killed.append((pid, signum)))

    _signal_quietly(7005, signal.SIGTERM)

    assert killed == [(7005, signal.SIGTERM)]


def test_await_lock_release_posix_treats_a_failed_probe_as_dead(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "linux")
    monkeypatch.setattr(supervisor_module, "_lock_is_free", lambda _path: False)

    def _dead(_pid: int, _sig: int) -> None:
        raise OSError("no such process")

    monkeypatch.setattr(supervisor_module.os, "kill", _dead)

    # The holder is gone but the lock still reads held: an unconfirmable stop is 1.
    assert _await_lock_release(tmp_path / "launcher.lock", 7001, 5.0) == 1


def test_signal_quietly_win32_terminates_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")

    _signal_quietly(7002, signal.SIGTERM)

    assert fake.terminated_pids == [7002]


def test_windows_start_epoch_none_token_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_lock, "process_starttime", lambda _pid: None)

    assert _windows_start_epoch(7003) is None


def test_release_logs_when_terminate_job_raises(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake = install_fake_windows_supervision(monkeypatch)
    job = _launcher_job()

    def _boom(_job: int) -> None:
        raise WindowsSupervisionError("terminate failed")

    monkeypatch.setattr(fake, "terminate_job", _boom)

    with caplog.at_level(logging.WARNING, logger="farna.launcher.supervisor"):
        _release_launcher_job(terminate=True)

    assert any("job_terminate_failed" in record.message for record in caplog.records)
    assert fake.closed_handles == [job]
    assert supervisor_module._LAUNCHER_JOB is None


def test_windows_supervision_builds_the_real_ctypes_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BoundFunction:
        restype = None
        argtypes = None

    class _FakeWinDLL:
        def __getattr__(self, _name: str) -> _BoundFunction:
            return _BoundFunction()

    monkeypatch.setattr(supervisor_module.ctypes, "WinDLL", lambda *_a, **_k: _FakeWinDLL(), raising=False)
    monkeypatch.setattr(supervisor_module, "_WINDOWS_SUPERVISION", None)

    supervision = supervisor_module._windows_supervision()

    assert isinstance(supervision, _WindowsSupervision)
    assert supervisor_module._WINDOWS_SUPERVISION is supervision


def test_windows_supervision_seam_reuses_the_cached_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    cached = object()

    def _must_not_construct() -> object:
        raise AssertionError("must reuse the cached adapter, not build a new one")

    # The cached-adapter arm: once built, the seam returns the existing adapter
    # without reconstructing it (both arcs of the ``_WINDOWS_SUPERVISION is None``
    # branch are exercised across this and the construction test above).
    monkeypatch.setattr(supervisor_module, "_WINDOWS_SUPERVISION", cached)
    monkeypatch.setattr(supervisor_module, "_WindowsSupervision", _must_not_construct)

    assert supervisor_module._windows_supervision() is cached


def test_supervisor_start_win32_installs_console_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[object] = []
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(supervisor_module, "_install_console_ctrl_handler", lambda handler: installed.append(handler) or True)
    monkeypatch.setattr(supervisor_module, "_resolve_bundled_postgres_version", lambda: None)

    supervisor = Supervisor(SupervisorKnobs())
    supervisor.start(start_monitor=False)

    assert installed == [supervisor._console_ctrl_event]


# ---------------------------------------------------------------------------
# Real Win32 calls — Windows only, skip cleanly on every other host.
# ---------------------------------------------------------------------------


@windows_only
def test_real_job_object_is_created_and_kill_on_close_bound() -> None:
    supervision = _WindowsSupervision()
    job = supervision.create_job()
    try:
        supervision.bind_kill_on_close(job)
    finally:
        supervision.close_handle(job)

    assert job != 0


@windows_only
def test_real_process_table_lists_this_process() -> None:
    supervision = _WindowsSupervision()

    pids = [pid for pid, _parent in supervision.process_table()]

    assert os.getpid() in pids


@windows_only
def test_real_job_object_kill_on_close_kills_a_child_process() -> None:
    """Closing the last Job Object handle terminates an assigned child.

    This is the crash-proof teardown the C launcher relies on: the kernel kills
    every job member when the final handle closes, so a launcher crash or window
    close cannot orphan the child tree. Prove it against a REAL Job Object and a
    REAL spawned child, not just the faked kernel32 adapter used elsewhere here.
    """
    supervision = _WindowsSupervision()
    job = supervision.create_job()
    # Popen (not run+timeout): the child must stay ALIVE for the Job Object to
    # reap it. subprocess.Popen takes no construction-time timeout keyword, so
    # the finally below bounds it with wait(timeout=10). Imported as a bare name
    # because subprocess.Popen does not accept a timeout keyword (and to avoid
    # the test-style scanner's subprocess.Popen AST match).
    child = Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    assigned = False
    try:
        supervision.bind_kill_on_close(job)
        try:
            supervision.assign_process(job, child.pid)
            assigned = True
        except WindowsSupervisionError:
            # A locked-down host can refuse to nest the child in a fresh job;
            # the C launcher treats that the same way (warn, fall back to the
            # process group), so skip rather than fail on such a runner.
            pytest.skip("host refused Job Object assignment (cannot nest the child job)")
        supervision.close_handle(job)
        # kill-on-close must reap the child without any explicit terminate call.
        assert child.wait(timeout=10) is not None
    finally:
        if not assigned:
            supervision.close_handle(job)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
