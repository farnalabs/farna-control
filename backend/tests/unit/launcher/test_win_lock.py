"""Unit tests for the Windows named-mutex data-dir lock (FAR-2346).

The real ``win_lock`` logic is driven on EVERY host through an injected
kernel32 stand-in (only the OS calls are replaced), so the state machine —
recursive-ownership refusal, abandoned-mutex recovery, probe release and the
FILETIME identity conversion — is covered by ordinary Linux CI. The
``windows_only`` tests at the bottom exercise the REAL Win32 calls and skip
cleanly everywhere else.
"""

from __future__ import annotations

import ctypes
import os
import threading
import types
from pathlib import Path

import pytest

import farna.launcher.win_lock as win_lock
from farna.launcher.platform import is_windows
from tests.unit.launcher.test_launcher_shared import install_fake_win_kernel32


@pytest.fixture(autouse=True)
def _isolated_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with no mutex owned by this process."""
    monkeypatch.setattr(win_lock, "_OWNED", {})


def _lock_path(tmp_path: Path) -> Path:
    return tmp_path / "data.lock"


def test_mutex_name_is_namespaced_deterministic_and_path_specific(tmp_path: Path) -> None:
    first = win_lock.mutex_name(tmp_path / "a" / "data.lock")
    second = win_lock.mutex_name(tmp_path / "b" / "data.lock")

    assert first.startswith("Local\\FarnaControl.DataDirLock.")
    assert first == win_lock.mutex_name(tmp_path / "a" / "data.lock")
    assert first != second
    assert len(first) == len("Local\\FarnaControl.DataDirLock.") + 32


def test_acquire_takes_the_mutex_and_records_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)

    mutex = win_lock.acquire(path)
    try:
        name = win_lock.mutex_name(path)
        assert fake.created == [name]
        assert {name: threading.get_ident()} == win_lock._OWNED
        assert mutex.handle in fake._handles
    finally:
        mutex.release()


def test_same_process_reentry_is_refused_before_touching_the_kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)

    mutex = win_lock.acquire(path)
    try:
        with pytest.raises(win_lock.WindowsMutexHeldError) as raised:
            win_lock.acquire(path)
        assert raised.value.same_process is True
        assert len(fake.created) == 1
    finally:
        mutex.release()


def test_concurrent_holder_is_refused_and_the_handle_is_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)
    fake.wait_results[win_lock.mutex_name(path)] = win_lock._WAIT_TIMEOUT

    with pytest.raises(win_lock.WindowsMutexHeldError) as raised:
        win_lock.acquire(path)

    assert raised.value.same_process is False
    assert fake.closed  # the losing handle was closed, never leaked
    assert not win_lock._OWNED


def test_abandoned_mutex_is_recovered_after_a_crashed_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)
    fake.wait_results[win_lock.mutex_name(path)] = win_lock._WAIT_ABANDONED

    mutex = win_lock.acquire(path)
    try:
        assert win_lock.mutex_name(path) in win_lock._OWNED
    finally:
        mutex.release()


def test_unexpected_wait_result_is_an_error_and_closes_the_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)
    fake.wait_results[win_lock.mutex_name(path)] = 0x1

    with pytest.raises(win_lock.WindowsMutexError, match="WaitForSingleObject"):
        win_lock.acquire(path)

    assert fake.closed


def test_create_mutex_failure_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.create_fails = True

    with pytest.raises(win_lock.WindowsMutexError, match="CreateMutexW"):
        win_lock.acquire(_lock_path(tmp_path))


def test_release_releases_and_closes_exactly_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    mutex = win_lock.acquire(_lock_path(tmp_path))
    handle = mutex.handle

    mutex.release()

    assert fake.release_calls == [handle]
    assert fake.closed == [handle]
    assert not win_lock._OWNED
    assert mutex.handle == 0

    mutex.release()  # idempotent: no second release/close
    assert fake.release_calls == [handle]
    assert fake.closed == [handle]


def test_release_failure_keeps_the_ownership_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.release_fails = True
    path = _lock_path(tmp_path)
    mutex = win_lock.acquire(path)
    name = win_lock.mutex_name(path)

    with caplog.at_level("WARNING", logger="farna.launcher.win_lock"):
        mutex.release()

    assert name in win_lock._OWNED
    assert "release_mutex_failed" in caplog.text
    assert fake.closed  # the handle is still closed, even when the release failed


def test_release_from_a_non_owning_thread_keeps_the_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """ReleaseMutex is thread-affine: a cross-thread release must fail loudly.

    The ownership record is KEPT so a later acquire still refuses as
    same-process instead of pretending the lock is free.
    """
    fake = install_fake_win_kernel32(monkeypatch)
    fake.release_fails = True
    path = _lock_path(tmp_path)
    mutex = win_lock.acquire(path)
    name = win_lock.mutex_name(path)
    win_lock._OWNED[name] = -1  # pretend another thread took it

    with caplog.at_level("WARNING", logger="farna.launcher.win_lock"):
        mutex.release()

    assert "release_from_non_owning_thread" in caplog.text
    assert name in win_lock._OWNED
    assert fake.closed


def test_is_free_probes_and_releases_the_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)

    assert win_lock.is_free(_lock_path(tmp_path)) is True
    assert len(fake.release_calls) == 1
    assert fake.closed


def test_is_free_reports_a_held_mutex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)
    fake.wait_results[win_lock.mutex_name(path)] = win_lock._WAIT_TIMEOUT

    assert win_lock.is_free(path) is False
    assert not fake.release_calls


def test_is_free_is_false_while_this_process_owns_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_win_kernel32(monkeypatch)
    path = _lock_path(tmp_path)
    mutex = win_lock.acquire(path)
    try:
        assert win_lock.is_free(path) is False
    finally:
        mutex.release()


def test_is_free_is_false_when_the_mutex_cannot_be_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.create_fails = True

    assert win_lock.is_free(_lock_path(tmp_path)) is False


def test_kernel32_is_unavailable_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(ctypes, "WinDLL", raising=False)

    with pytest.raises(win_lock.WindowsMutexError, match="only available on Windows"):
        win_lock._kernel32()


class _Win32Function:
    """A callable that also accepts ctypes ``restype``/``argtypes`` assignment."""

    def __init__(self) -> None:
        self.restype: object = None
        self.argtypes: object = None

    def __call__(self, *_args: object) -> int:
        return 0


def test_kernel32_binds_every_win32_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REAL binding body runs on Linux: every function gets restype/argtypes.

    A missing ``restype`` truncates a 64-bit HANDLE on x64, so this pins the
    binding that cannot be exercised by the fake-kernel32 seam.
    """
    names = ("CreateMutexW", "WaitForSingleObject", "ReleaseMutex", "CloseHandle", "OpenProcess", "GetProcessTimes")
    module = types.SimpleNamespace(**{name: _Win32Function() for name in names})
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name, use_last_error: module, raising=False)

    assert win_lock._kernel32() is module
    for name in names:
        function = getattr(module, name)
        assert function.restype is not None
        assert function.argtypes is not None


def test_last_error_reads_the_thread_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 183, raising=False)

    assert win_lock._last_error() == 183


def test_last_error_is_zero_without_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(ctypes, "get_last_error", raising=False)

    assert win_lock._last_error() == 0


def test_process_starttime_preserves_the_full_64_bit_filetime(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    token = 0x01D9_1234_5678_9ABC
    fake.process_times[4242] = token

    # The two-word split/combine must round-trip a value that does not fit in
    # 32 bits, or a recycled-PID check would compare truncated tokens.
    assert win_lock.process_starttime(4242) == token


def test_process_starttime_is_none_when_the_process_cannot_be_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.open_process_fails = True

    assert win_lock.process_starttime(4242) is None


def test_process_starttime_is_none_when_the_times_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.process_times[4242] = 123
    fake.get_process_times_fails = True

    assert win_lock.process_starttime(4242) is None


def test_process_starttime_rejects_a_non_positive_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_win_kernel32(monkeypatch)

    assert win_lock.process_starttime(0) is None


# ---------------------------------------------------------------------------
# Real Win32 calls — Windows only, skip cleanly on every other host.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not is_windows(), reason="Windows named mutexes require a Windows host")
def test_real_named_mutex_is_exclusive_and_released(tmp_path: Path) -> None:
    path = _lock_path(tmp_path)

    mutex = win_lock.acquire(path)
    try:
        assert win_lock.is_free(path) is False
        with pytest.raises(win_lock.WindowsMutexHeldError) as raised:
            win_lock.acquire(path)
        assert raised.value.same_process is True
    finally:
        mutex.release()

    assert win_lock.is_free(path) is True


@pytest.mark.skipif(not is_windows(), reason="GetProcessTimes requires a Windows host")
def test_real_process_starttime_is_stable_for_this_process() -> None:
    first = win_lock.process_starttime(os.getpid())

    assert first is not None
    assert win_lock.process_starttime(os.getpid()) == first
