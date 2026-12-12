"""Platform-seam tests for the supervisor's process-identity backends (FAR-2185).

The launcher used to be Linux-only because the child-death watchdog read
``/proc/<pid>/stat`` field 22 (STARTTIME). macOS has no ``/proc``; libproc's
``proc_pidinfo(PROC_PIDTBSDINFO)`` carries the same fact
(``pbi_start_tvsec`` / ``pbi_start_tvusec``). This module locks the seam:

* the libproc struct layout and start-time token encoding,
* every "unknown" path (the answer must be None/[] — never a guess),
* the single-place platform dispatch,
* the Linux unreadable-STARTTIME sentinel, unchanged,
* the macOS child-shim wrapping decision.

Everything here except the two ``@macos_only`` tests runs on LINUX too: the
darwin backend is driven through an injected fake libproc, so its logic is
covered in ordinary CI. The ``@macos_only`` tests exercise the REAL libproc
calls and the FAR-678 orphan-reap fault end-to-end; they SKIP on Linux with
the reason below and MUST be run on a Mac before a darwin build is trusted.
"""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import signal
import sys
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from subprocess import Popen
from typing import Any

import pytest

import farna.launcher.supervisor as supervisor_module
import farna.launcher.win_lock as win_lock
from farna.launcher.supervisor import (
    SHIM_POLL_SECONDS,
    ChildSpec,
    ProcessIdentity,
    Supervisor,
    SupervisorKnobs,
    _child_shim_env,
    _children_of,
    _DarwinProcessBackend,
    _descendant_identities,
    _identity_is_current,
    _is_postgres_process,
    _LinuxProcessBackend,
    _parent_of,
    _pid_alive,
    _pid_starttime_epoch,
    _ProcBsdInfo,
    _process_backend,
    child_shim_argv,
    child_shim_main,
    read_proc_starttime,
)
from tests.unit.launcher.test_launcher_shared import install_fake_win_kernel32

macos_only = pytest.mark.skipif(
    sys.platform != "darwin",
    reason=("FAR-2185 macOS-only fault test: exercises the REAL libproc start-time seam and the darwin child-death binding with live processes. It cannot execute on Linux — run it on a Mac with `uv run pytest tests/unit/launcher/test_supervisor_platform.py`."),
)


# ---------------------------------------------------------------------------
# Fake libproc: the darwin backend without a darwin kernel
# ---------------------------------------------------------------------------


class FakeLibproc:
    """Minimal libproc stand-in for the three functions the backend calls.

    ``start=None`` / ``path=None`` model the kernel's failure answer (0), so
    the "unknown identity" paths are exercised as real call paths, not as
    monkeypatched returns.
    """

    def __init__(
        self,
        *,
        start: tuple[int, int] | None = (1_700_000_000, 123_456),
        path: bytes | None = b"/opt/modulo/bin/postgres",
        children: tuple[int, ...] = (),
        child_count_override: int | None = None,
        status: int = 0,
        ppid: int = 0,
        failure_errno: int | None = None,
    ) -> None:
        self.start = start
        self.path = path
        self.children = children
        self.child_count_override = child_count_override
        self.status = status
        self.ppid = ppid
        self.failure_errno = failure_errno
        self.calls: list[tuple[str, int]] = []

    def proc_pidinfo(self, pid: int, _flavor: int, _arg: int, buffer: Any, _size: int) -> int:
        self.calls.append(("proc_pidinfo", pid))
        if self.start is None:
            # Model the kernel's failure answer (0) and the errno libproc
            # leaves behind, so the ESRCH-vs-EPERM branch is real call flow.
            if self.failure_errno is not None:
                ctypes.set_errno(self.failure_errno)
            return 0
        info = ctypes.cast(buffer, ctypes.POINTER(_ProcBsdInfo)).contents
        info.pbi_pid = pid
        info.pbi_ppid = self.ppid
        info.pbi_status = self.status
        info.pbi_start_tvsec = self.start[0]
        info.pbi_start_tvusec = self.start[1]
        return ctypes.sizeof(_ProcBsdInfo)

    def proc_pidpath(self, pid: int, buffer: Any, _size: int) -> int:
        self.calls.append(("proc_pidpath", pid))
        if self.path is None:
            return 0
        ctypes.memmove(buffer, self.path + b"\x00", len(self.path) + 1)
        return len(self.path)

    def proc_listchildpids(self, ppid: int, buffer: Any, size: int) -> int:
        self.calls.append(("proc_listchildpids", ppid))
        capacity = size // ctypes.sizeof(ctypes.c_int)
        count = len(self.children) if self.child_count_override is None else self.child_count_override
        written = min(count, capacity)
        for index in range(min(len(self.children), written)):
            buffer[index] = self.children[index]
        return count


@pytest.fixture
def fake_libproc(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeLibproc]:
    """Install a fake libproc and return the factory that builds it."""

    def install(**kwargs: Any) -> FakeLibproc:
        fake = FakeLibproc(**kwargs)
        monkeypatch.setattr(supervisor_module, "_load_libproc", lambda: fake)
        return fake

    return install


class StubBackend:
    """A complete process-identity backend with recorded calls."""

    def __init__(self, *, shim_starttime: int | None = 4242) -> None:
        self.calls: list[tuple[str, int]] = []
        self._shim_starttime = shim_starttime

    def starttime(self, pid: int) -> int | None:
        self.calls.append(("starttime", pid))
        return 4242

    def shim_starttime(self, pid: int) -> int | None:
        self.calls.append(("shim_starttime", pid))
        return self._shim_starttime

    def start_epoch(self, pid: int) -> float | None:
        self.calls.append(("start_epoch", pid))
        return 1_700_000_000.0

    def children(self, pid: int) -> list[int]:
        self.calls.append(("children", pid))
        return [7, 8]

    def is_postgres(self, pid: int) -> bool | None:
        self.calls.append(("is_postgres", pid))
        return True

    def parent(self, pid: int) -> int | None:
        self.calls.append(("parent", pid))
        return 4321


# ---------------------------------------------------------------------------
# libproc struct layout (the ABI the kernel fills)
# ---------------------------------------------------------------------------


def test_proc_bsdinfo_layout_matches_the_darwin_abi() -> None:
    """The start-time tail is read straight from kernel memory — pin the ABI."""
    assert ctypes.sizeof(_ProcBsdInfo) == 136
    assert _ProcBsdInfo.pbi_start_tvsec.offset == 120
    assert _ProcBsdInfo.pbi_start_tvusec.offset == 128


# ---------------------------------------------------------------------------
# Darwin backend: start-time identity (the STARTTIME replacement)
# ---------------------------------------------------------------------------


def test_darwin_starttime_encodes_sec_and_usec(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake = fake_libproc(start=(1_700_000_123, 456_789))
    token = _DarwinProcessBackend().starttime(os.getpid())
    assert token == 1_700_000_123 * 1_000_000 + 456_789
    assert fake.calls == [("proc_pidinfo", os.getpid())]


def test_darwin_starttime_changes_when_the_pid_is_recycled(fake_libproc: Callable[..., FakeLibproc]) -> None:
    """The recycle-detection semantic: same PID, different process → new token."""
    fake = fake_libproc(start=(1_700_000_000, 10))
    backend = _DarwinProcessBackend()
    before = backend.starttime(os.getpid())
    fake.start = (1_700_000_000, 11)  # the kernel handed the PID to a new process
    after = backend.starttime(os.getpid())
    assert before != after


def test_darwin_starttime_is_none_when_pidinfo_fails(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(start=None)
    assert _DarwinProcessBackend().starttime(os.getpid()) is None


def test_darwin_starttime_is_none_without_libproc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "_load_libproc", lambda: None)
    assert _DarwinProcessBackend().starttime(os.getpid()) is None


def test_darwin_start_epoch_is_the_absolute_process_start(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(start=(1_700_000_000, 250_000))
    assert _DarwinProcessBackend().start_epoch(os.getpid()) == pytest.approx(1_700_000_000.25)


def test_darwin_shim_starttime_never_becomes_the_linux_sentinel(
    fake_libproc: Callable[..., FakeLibproc],
) -> None:
    """An unreadable darwin identity must be None (do not wrap), never -1.

    ``-1`` is the Linux sentinel that makes the shim abandon immediately; on
    darwin a wrapped shim would then kill the service it just spawned.
    """
    fake_libproc(start=None)
    assert _DarwinProcessBackend().shim_starttime(os.getpid()) is None


# ---------------------------------------------------------------------------
# Darwin backend: children + executable identity
# ---------------------------------------------------------------------------


def test_darwin_children_lists_direct_children(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake = fake_libproc(children=(11, 22, 33))
    assert _DarwinProcessBackend().children(1234) == [11, 22, 33]
    assert fake.calls == [("proc_listchildpids", 1234)]


def test_darwin_children_clamps_to_the_buffer_and_drops_zero_slots(
    fake_libproc: Callable[..., FakeLibproc],
) -> None:
    fake_libproc(children=(11, 22), child_count_override=9999)
    assert _DarwinProcessBackend().children(1234) == [11, 22]


def test_darwin_children_empty_when_the_call_reports_failure(
    fake_libproc: Callable[..., FakeLibproc],
) -> None:
    fake_libproc(children=(11,), child_count_override=-1)
    assert not _DarwinProcessBackend().children(1234)


def test_darwin_children_empty_without_libproc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "_load_libproc", lambda: None)
    assert not _DarwinProcessBackend().children(1234)


def test_darwin_is_postgres_matches_the_executable_basename(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(path=b"/opt/modulo/bin/postgres")
    assert _DarwinProcessBackend().is_postgres(1234) is True


def test_darwin_is_postgres_rejects_a_foreign_executable(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(path=b"/usr/local/bin/redis-server")
    assert _DarwinProcessBackend().is_postgres(1234) is False


def test_darwin_is_postgres_is_unknowable_when_the_path_fails(
    fake_libproc: Callable[..., FakeLibproc],
) -> None:
    fake_libproc(path=None)
    assert _DarwinProcessBackend().is_postgres(1234) is None


def test_darwin_is_postgres_is_unknowable_without_libproc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "_load_libproc", lambda: None)
    assert _DarwinProcessBackend().is_postgres(1234) is None


# ---------------------------------------------------------------------------
# Darwin backend: zombie state + parent link (FAR-3069)
#
# ``is_zombie`` answers "has this process exited but not been reaped?", which
# is how a stop stops counting a dead child as a listener. Two real kernel
# answers must both mean True: the SZOMB status in the struct, and libproc's
# ESRCH refusal (it treats a zombie as gone). ``parent`` is the ownership
# check the stop snapshot relies on.
# ---------------------------------------------------------------------------


def test_darwin_is_zombie_true_for_the_zombie_status(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(status=supervisor_module._PROC_STATUS_ZOMBIE)
    assert _DarwinProcessBackend().is_zombie(1234) is True


def test_darwin_is_zombie_false_for_a_running_process(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(status=1)  # SIDL/SRUN-style state, not SZOMB
    assert _DarwinProcessBackend().is_zombie(1234) is False


def test_darwin_is_zombie_true_when_libproc_reports_esrch(fake_libproc: Callable[..., FakeLibproc]) -> None:
    """A zombie is refused with ESRCH: from libproc it no longer exists."""
    fake_libproc(start=None, failure_errno=errno.ESRCH)
    assert _DarwinProcessBackend().is_zombie(1234) is True


def test_darwin_is_zombie_false_on_a_non_esrch_failure(fake_libproc: Callable[..., FakeLibproc]) -> None:
    """Any other errno is a genuinely unreadable process, never "exited"."""
    fake_libproc(start=None, failure_errno=errno.EPERM)
    assert _DarwinProcessBackend().is_zombie(1234) is False


def test_darwin_is_zombie_is_unknowable_without_libproc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module, "_load_libproc", lambda: None)
    assert _DarwinProcessBackend().is_zombie(1234) is None


def test_darwin_is_zombie_is_none_when_pidinfo_raises(
    fake_libproc: Callable[..., FakeLibproc],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = fake_libproc()
    monkeypatch.setattr(fake, "proc_pidinfo", _raise_oserror)
    assert _DarwinProcessBackend().is_zombie(1234) is None


def test_darwin_parent_returns_the_ppid(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(ppid=4321)
    assert _DarwinProcessBackend().parent(1234) == 4321


def test_darwin_parent_is_none_when_pidinfo_fails(fake_libproc: Callable[..., FakeLibproc]) -> None:
    fake_libproc(start=None)
    assert _DarwinProcessBackend().parent(1234) is None


# ---------------------------------------------------------------------------
# The seam itself: ONE platform switch
# ---------------------------------------------------------------------------


def test_process_backend_is_selected_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert isinstance(_process_backend(), _LinuxProcessBackend)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert isinstance(_process_backend(), _DarwinProcessBackend)
    monkeypatch.setattr(sys, "platform", "win32")
    assert _process_backend() is None
    monkeypatch.setattr(sys, "platform", "freebsd14")
    assert _process_backend() is None


def test_module_helpers_delegate_to_the_selected_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubBackend()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(supervisor_module._PROCESS_BACKENDS, "darwin", stub)
    assert read_proc_starttime(99) == 4242
    assert _children_of(99) == [7, 8]
    assert _pid_starttime_epoch(99) == 1_700_000_000.0
    assert _is_postgres_process(99) is True
    assert stub.calls == [
        ("starttime", 99),
        ("children", 99),
        ("start_epoch", 99),
        ("is_postgres", 99),
    ]


def test_helpers_keep_the_unknown_contract_without_a_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    # A platform with no identity backend at all (not Windows: Windows now has
    # a creation-time identity, see the read_proc_starttime tests below).
    monkeypatch.setattr(sys, "platform", "sunos5")
    assert read_proc_starttime(os.getpid()) is None
    assert not _children_of(os.getpid())
    assert _pid_starttime_epoch(os.getpid()) is None
    assert _is_postgres_process(os.getpid()) is None
    assert _parent_of(os.getpid()) is None


def test_parent_of_delegates_to_the_selected_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubBackend()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(supervisor_module._PROCESS_BACKENDS, "darwin", stub)
    assert _parent_of(99) == 4321
    assert stub.calls == [("parent", 99)]


# ---------------------------------------------------------------------------
# Descendant walk + identity checks (the teardown reaping primitives)
# ---------------------------------------------------------------------------


def test_descendant_identities_skips_an_already_seen_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child that lists its own pid (or a cycle) must not be walked twice."""
    monkeypatch.setattr(supervisor_module, "_children_of", lambda pid: [pid])
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 1)

    assert not _descendant_identities(4321)


def test_descendant_identities_walks_the_full_bounded_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chain as deep as the bound is walked to exhaustion, not cut short."""
    tree = {1: [2], 2: [3], 3: [4], 4: []}
    monkeypatch.setattr(supervisor_module, "_children_of", lambda pid: tree.get(pid, []))
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: None)

    assert [identity.pid for identity in _descendant_identities(1)] == [2, 3, 4]


def test_identity_is_current_true_when_the_recorded_starttime_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable identity degrades to liveness, never to 'gone'."""
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)

    assert _identity_is_current(ProcessIdentity(pid=4321, starttime=None)) is True


def test_identity_is_current_true_when_the_current_starttime_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live PID whose start time cannot be re-read is trusted as the same one."""
    monkeypatch.setattr(supervisor_module, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: None)

    assert _identity_is_current(ProcessIdentity(pid=4321, starttime=1_700_000_000)) is True


def test_pid_alive_is_true_when_the_platform_has_no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """No backend means the zombie probe is unknowable — keep the live answer."""
    monkeypatch.setattr(supervisor_module, "_process_backend", lambda: None)

    assert _pid_alive(os.getpid()) is True


# ---------------------------------------------------------------------------
# Linux path: unchanged
# ---------------------------------------------------------------------------


def test_linux_shim_starttime_preserves_the_unreadable_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux keeps wrapping with -1 when STARTTIME is unreadable (unchanged)."""
    backend = _LinuxProcessBackend()
    monkeypatch.setattr(backend, "starttime", lambda _pid: None)
    assert backend.shim_starttime(1234) == -1


def test_child_shim_env_restores_relocated_bundle_import_paths_without_caller_paths() -> None:
    env = _child_shim_env({"PATH": "/usr/bin", "PYTHONPATH": "/untrusted"})
    pythonpath = env["PYTHONPATH"]
    assert pythonpath.split(os.pathsep)[0] == str(Path(supervisor_module.__file__).resolve().parents[2])
    assert "/untrusted" not in pythonpath
    assert env["PATH"] == "/usr/bin"


@pytest.fixture(autouse=True)
def _restore_shim_signal_handlers() -> Iterator[None]:
    """child_shim_main installs SIGTERM/SIGINT handlers in-process; undo them.

    The handlers are never uninstalled by production (the shim is a process
    entry point that exits with them in place). A test that calls
    ``child_shim_main`` directly therefore leaves them installed for the REST
    of the pytest process. When a later SIGTERM arrives, the leaked handler
    dereferences this test's ``_CompletedChild`` fake (no ``.pid``) and raises
    ``AttributeError`` out of the signal handler into whichever test is then
    running (FAR-2662). Mirrors the same fixture in test_supervisor.py.
    """
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def test_child_shim_main_preserves_pythonpath_for_python_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _CompletedChild:
        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: list[str], **kwargs: Any) -> _CompletedChild:
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return _CompletedChild()

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 1)
    monkeypatch.setenv("PYTHONPATH", "/untrusted/caller")

    result = child_shim_main(
        [
            "modulo-child-shim",
            "--parent-pid",
            str(os.getpid()),
            "--parent-starttime",
            "1",
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )

    assert result == 0
    assert captured["env"]["PYTHONPATH"] == "/untrusted/caller"


def test_child_shim_main_removes_pythonpath_for_non_python_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _CompletedChild:
        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(argv: list[str], **kwargs: Any) -> _CompletedChild:
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return _CompletedChild()

    monkeypatch.setattr(supervisor_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(supervisor_module, "read_proc_starttime", lambda _pid: 1)
    monkeypatch.setenv("PYTHONPATH", "/untrusted/caller")

    result = child_shim_main(
        [
            "modulo-child-shim",
            "--parent-pid",
            str(os.getpid()),
            "--parent-starttime",
            "1",
            "--",
            "redis-server",
        ]
    )

    assert result == 0
    assert "PYTHONPATH" not in captured["env"]


def test_linux_child_shim_argv_is_byte_identical_to_the_historical_shape() -> None:
    if sys.platform != "linux":
        pytest.skip("pins the Linux argv shape")
    parent = os.getpid()
    expected_starttime = _LinuxProcessBackend().starttime(parent)
    argv = child_shim_argv(["redis-server", "--port", "1"], parent_pid=parent)
    assert argv == [
        sys.executable,
        "-B",
        "-m",
        "farna.launcher.supervisor",
        "child-shim",
        "--parent-pid",
        str(parent),
        "--parent-starttime",
        str(expected_starttime),
        "--",
        "redis-server",
        "--port",
        "1",
    ]


# ---------------------------------------------------------------------------
# Child shim: the darwin wrapping decision
# ---------------------------------------------------------------------------


def test_child_shim_argv_wraps_when_darwin_identity_is_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubBackend()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(supervisor_module._PROCESS_BACKENDS, "darwin", stub)
    argv = child_shim_argv(["redis-server", "--port", "1"], parent_pid=4242)
    assert argv == [
        sys.executable,
        "-B",
        "-m",
        "farna.launcher.supervisor",
        "child-shim",
        "--parent-pid",
        "4242",
        "--parent-starttime",
        "4242",
        "--",
        "redis-server",
        "--port",
        "1",
    ]


def test_child_shim_argv_passes_through_when_darwin_identity_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unwrapped + a loud warning beats a shim that kills its own service."""
    stub = StubBackend(shim_starttime=None)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(supervisor_module._PROCESS_BACKENDS, "darwin", stub)
    with caplog.at_level(logging.WARNING, logger="farna.launcher.supervisor"):
        argv = child_shim_argv(["redis-server"], parent_pid=4242)
    assert argv == ["redis-server"]
    assert "supervisor.shim_identity_unreadable" in caplog.text


# ---------------------------------------------------------------------------
# Linux backend: malformed / unreadable /proc edges
# ---------------------------------------------------------------------------


class _FakeProcPath:
    """Stand-in for ``Path`` behind the Linux /proc readers."""

    def __init__(
        self,
        *,
        text: str | None = None,
        data: bytes | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._text = text
        self._data = data
        self._error = error

    def read_text(self, encoding: str | None = None) -> str:
        if self._error is not None:
            raise self._error
        assert self._text is not None
        return self._text

    def read_bytes(self) -> bytes:
        if self._error is not None:
            raise self._error
        assert self._data is not None
        return self._data


def _install_linux_proc(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    monkeypatch.setattr(supervisor_module, "Path", lambda _path: _FakeProcPath(**kwargs))


def test_linux_starttime_is_none_when_stat_has_too_few_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres) S 1 2 3")
    assert _LinuxProcessBackend().starttime(1234) is None


def test_linux_starttime_is_none_when_starttime_is_not_an_int(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = ["S", *(str(index) for index in range(1, 19)), "not-a-number"]
    _install_linux_proc(monkeypatch, text=f"1234 (postgres) {' '.join(tokens)}")
    assert _LinuxProcessBackend().starttime(1234) is None


def test_linux_start_epoch_is_none_when_uptime_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _LinuxProcessBackend()
    monkeypatch.setattr(backend, "starttime", lambda _pid: 100)
    _install_linux_proc(monkeypatch, error=OSError("no /proc"))
    assert backend.start_epoch(1234) is None


@pytest.mark.skipif(os.name == "nt", reason="os.sysconf is unavailable on Windows")
def test_linux_start_epoch_is_none_when_clock_tick_rate_is_not_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _LinuxProcessBackend()
    monkeypatch.setattr(backend, "starttime", lambda _pid: 100)
    _install_linux_proc(monkeypatch, text="10.00 20.00")
    # raising=False: os.sysconf is POSIX-only, and the guard under test is the
    # non-positive tick rate, not the attribute's existence. Installing it keeps
    # the test exercising the real branch on a Windows developer host too.
    monkeypatch.setattr(supervisor_module.os, "sysconf", lambda _name: 0, raising=False)
    assert backend.start_epoch(1234) is None


def test_linux_children_is_empty_when_a_token_is_not_an_int(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_linux_proc(monkeypatch, text="11 not-a-pid 33")
    assert not _LinuxProcessBackend().children(1234)


def test_linux_is_postgres_is_unknowable_on_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_linux_proc(monkeypatch, error=PermissionError("denied"))
    assert _LinuxProcessBackend().is_postgres(1234) is None


# ---------------------------------------------------------------------------
# Linux backend: zombie state + parent link (FAR-3069)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["Z", "X"])
def test_linux_is_zombie_true_for_an_exited_state(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    _install_linux_proc(monkeypatch, text=f"1234 (postgres) {state} 1 2 3")
    assert _LinuxProcessBackend().is_zombie(1234) is True


def test_linux_is_zombie_false_for_a_running_process(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres) S 1 2 3")
    assert _LinuxProcessBackend().is_zombie(1234) is False


def test_linux_is_zombie_is_none_when_stat_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, error=OSError("no /proc"))
    assert _LinuxProcessBackend().is_zombie(1234) is None


def test_linux_is_zombie_is_none_when_the_state_field_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres)")
    assert _LinuxProcessBackend().is_zombie(1234) is None


def test_linux_parent_returns_the_ppid(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres) S 4321 5678")
    assert _LinuxProcessBackend().parent(1234) == 4321


def test_linux_parent_is_none_when_stat_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, error=OSError("no /proc"))
    assert _LinuxProcessBackend().parent(1234) is None


def test_linux_parent_is_none_when_the_ppid_field_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres) S")
    assert _LinuxProcessBackend().parent(1234) is None


def test_linux_parent_is_none_when_the_ppid_is_not_an_int(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_linux_proc(monkeypatch, text="1234 (postgres) S not-a-pid")
    assert _LinuxProcessBackend().parent(1234) is None


# ---------------------------------------------------------------------------
# libproc loader: bind the symbols, fall back, answer None when unavailable
# ---------------------------------------------------------------------------


class _FakeLibprocLibrary:
    """A CDLL stand-in exposing the three libproc symbols."""

    def __init__(self) -> None:
        self.proc_pidinfo = types.SimpleNamespace()
        self.proc_pidpath = types.SimpleNamespace()
        self.proc_listchildpids = types.SimpleNamespace()


@pytest.fixture
def clean_libproc_cache() -> Any:
    """The loader is lru_cached — never let a fake leak into another test."""
    supervisor_module._load_libproc.cache_clear()
    yield
    supervisor_module._load_libproc.cache_clear()


def test_load_libproc_binds_the_three_symbols(
    monkeypatch: pytest.MonkeyPatch,
    clean_libproc_cache: None,
) -> None:
    lib = _FakeLibprocLibrary()
    monkeypatch.setattr(ctypes.util, "find_library", lambda _name: "/usr/lib/libproc.dylib")
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: lib)
    assert supervisor_module._load_libproc() is lib
    assert lib.proc_pidinfo.restype is ctypes.c_int
    assert lib.proc_pidpath.restype is ctypes.c_int
    assert lib.proc_listchildpids.restype is ctypes.c_int


def test_load_libproc_falls_through_to_the_bare_dylib(
    monkeypatch: pytest.MonkeyPatch,
    clean_libproc_cache: None,
) -> None:
    lib = _FakeLibprocLibrary()
    attempted: list[str] = []

    def fake_cdll(name: str, **_kwargs: Any) -> Any:
        attempted.append(name)
        if name == "libproc.dylib":
            return lib
        raise OSError("not found")

    monkeypatch.setattr(ctypes.util, "find_library", lambda _name: "candidate-a")
    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)
    assert supervisor_module._load_libproc() is lib
    assert attempted == ["candidate-a", "libproc.dylib"]


def test_load_libproc_is_none_when_every_candidate_fails_to_load(
    monkeypatch: pytest.MonkeyPatch,
    clean_libproc_cache: None,
) -> None:
    monkeypatch.setattr(ctypes.util, "find_library", lambda _name: None)

    def fake_cdll(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("not found")

    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)
    assert supervisor_module._load_libproc() is None


def test_load_libproc_is_none_when_a_symbol_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    clean_libproc_cache: None,
) -> None:
    monkeypatch.setattr(ctypes.util, "find_library", lambda _name: None)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: object())
    assert supervisor_module._load_libproc() is None


# ---------------------------------------------------------------------------
# Darwin backend: real-call failures (0-byte answers and raised OSErrors)
# ---------------------------------------------------------------------------


def _raise_oserror(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("libproc call failed")


def test_darwin_start_epoch_is_none_when_pidinfo_fails(
    fake_libproc: Callable[..., FakeLibproc],
) -> None:
    fake_libproc(start=None)
    assert _DarwinProcessBackend().start_epoch(os.getpid()) is None


def test_darwin_starttime_is_none_when_pidinfo_raises(
    fake_libproc: Callable[..., FakeLibproc],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = fake_libproc()
    monkeypatch.setattr(fake, "proc_pidinfo", _raise_oserror)
    assert _DarwinProcessBackend().starttime(1234) is None


def test_darwin_children_is_empty_when_listchildpids_raises(
    fake_libproc: Callable[..., FakeLibproc],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = fake_libproc()
    monkeypatch.setattr(fake, "proc_listchildpids", _raise_oserror)
    assert not _DarwinProcessBackend().children(1234)


def test_darwin_is_postgres_is_unknowable_when_pidpath_raises(
    fake_libproc: Callable[..., FakeLibproc],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = fake_libproc()
    monkeypatch.setattr(fake, "proc_pidpath", _raise_oserror)
    assert _DarwinProcessBackend().is_postgres(1234) is None


# ---------------------------------------------------------------------------
# macOS-only: real libproc + the FAR-678 orphan-reap fault test
# ---------------------------------------------------------------------------


def _wait_for_child_pids(parent_pid: int, *, attempts: int = 600) -> list[int]:
    """Poll for a freshly spawned child's PIDs (bounded; 0.05s ticks)."""
    for _ in range(attempts):
        pids = _children_of(parent_pid)
        if pids:
            return pids
        time.sleep(0.05)
    return []


@macos_only
def test_darwin_read_proc_starttime_for_self_is_stable() -> None:
    """The real libproc seam: one process, one stable identity token."""
    first = read_proc_starttime(os.getpid())
    second = read_proc_starttime(os.getpid())
    assert first is not None
    assert isinstance(first, int)
    assert first > 0
    assert second == first


@macos_only
def test_darwin_children_of_self_lists_a_live_child() -> None:
    """The real proc_listchildpids seam."""
    # Popen (not run+timeout): the child must stay ALIVE for the probe.
    # subprocess.Popen takes no construction-time timeout keyword, so the
    # finally below bounds it with kill + wait(timeout=10).
    child = Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pids = _wait_for_child_pids(os.getpid())
        assert child.pid in pids
    finally:
        child.kill()
        child.wait(timeout=10)


@macos_only
def test_orphan_is_reaped_when_its_launcher_dies() -> None:
    """FAR-678 fault test: the supervisor dies → the child is reaped.

    A dedicated "launcher" process stands in for the supervisor so its death
    is explicit. The shim watches THAT pid (its start-time identity) and must
    kill the service and exit 2 when it disappears. A shim that never notices
    makes ``shim.wait`` time out — the failure signal — rather than passing
    vacuously.
    """
    # Popen: the launcher must stay ALIVE until this test kills it, and the
    # finally bounds every path with kill + wait(timeout=10).
    launcher = Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    recorded = read_proc_starttime(launcher.pid)
    assert recorded is not None
    # Bounded in the finally: kill + wait(timeout=10). The in-test wait is
    # ALSO the assertion (a shim that never notices times out and fails).
    shim = Popen(  # noqa: S603 — argv built by child_shim_argv, test driver
        child_shim_argv([sys.executable, "-c", "import time; time.sleep(120)"], parent_pid=launcher.pid),
        start_new_session=True,
    )
    try:
        service_pids = _wait_for_child_pids(shim.pid)
        assert service_pids
        launcher.kill()
        launcher.wait(timeout=10)
        # The shim polls at most every SHIM_POLL_SECONDS; allow generous slack
        # for a loaded machine, but the wait itself is the assertion.
        assert shim.wait(timeout=SHIM_POLL_SECONDS + 30) == 2
        assert not any(_pid_alive(pid) for pid in service_pids)
    finally:
        if shim.poll() is None:
            shim.kill()
            shim.wait(timeout=10)
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait(timeout=10)


@macos_only
def test_darwin_supervisor_teardown_leaves_no_orphans() -> None:
    """The supervisor's own spawn/teardown path on darwin (shim + killpg)."""
    supervisor = Supervisor(SupervisorKnobs(shutdown_grace_seconds=2.0, pg_fast_shutdown_timeout=2.0))
    sleep_argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    supervisor.add(ChildSpec(name="sleeper", argv_builder=lambda: sleep_argv))
    supervisor.start(start_monitor=False)
    child = supervisor._children["sleeper"]
    shim = child.process
    assert shim is not None
    service_pids = _wait_for_child_pids(shim.pid)
    assert service_pids
    supervisor.shutdown()
    assert shim.poll() is not None
    for pid in service_pids:
        assert not _pid_alive(pid)


# ---------------------------------------------------------------------------
# File-locking / process-group seams (FAR-2229)
#
# The data-dir lock and child teardown dispatch on the platform seam. Every
# test here patches the SEAM (never the host) so both arms - the POSIX flock /
# killpg path and the Windows refusal / terminate path - execute on Linux CI
# and on a Windows developer host alike. ``fcntl`` is injected into
# ``sys.modules`` for the POSIX arm, which is exactly how ``import fcntl``
# resolves inside the functions: the module does not exist on Windows.
# ---------------------------------------------------------------------------


class FakeFcntl(types.ModuleType):
    """Recording stand-in for the POSIX ``fcntl`` module."""

    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def __init__(self, *, lock_error: OSError | None = None) -> None:
        super().__init__("fcntl")
        self.lock_error = lock_error
        self.flock_calls: list[tuple[int, int]] = []

    def flock(self, fd: int, operation: int) -> None:
        self.flock_calls.append((fd, operation))
        if self.lock_error is not None and operation == self.LOCK_EX | self.LOCK_NB:
            raise self.lock_error


def _install_fake_fcntl(monkeypatch: pytest.MonkeyPatch, fake: FakeFcntl) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", fake)


@pytest.fixture
def fake_fcntl(monkeypatch: pytest.MonkeyPatch) -> FakeFcntl:
    """A recording ``fcntl`` with the POSIX-arm seam reporting support."""
    fake = FakeFcntl()
    _install_fake_fcntl(monkeypatch, fake)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)
    return fake


def test_data_dir_lock_acquire_uses_the_file_locking_seam(fake_fcntl: FakeFcntl, tmp_path: Path) -> None:
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")

    lock.acquire()
    try:
        assert fake_fcntl.flock_calls[0][1] == FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB
        holder = lock.holder
        assert holder is not None
        assert holder.pid == os.getpid()
        assert holder.mode == "serve"
    finally:
        lock.release()


def test_data_dir_lock_windows_acquire_writes_the_holder_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2346: the Windows arm takes the named mutex AND writes the record."""
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")

    lock.acquire()
    try:
        holder = lock.holder
        assert holder is not None
        assert holder.pid == os.getpid()
        assert holder.mode == "serve"
        assert lock.path.exists()
        assert fake.created == [win_lock.mutex_name(lock.path)]
    finally:
        lock.release()


def test_data_dir_lock_windows_same_process_reentry_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A recursive Windows mutex must not let one process start twice."""
    install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    first = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    first.acquire()
    try:
        with pytest.raises(supervisor_module.DataDirLockError, match="same-process re-entry"):
            supervisor_module.DataDirLock(tmp_path / "data", mode="serve").acquire()
    finally:
        first.release()


def test_data_dir_lock_windows_refuses_a_concurrent_holder_naming_pid_and_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    lock.path.parent.mkdir(parents=True, exist_ok=True)
    lock.path.write_text(json.dumps({"pid": 4321, "mode": "restore", "acquired_at": 1.0, "starttime": 99}), encoding="utf-8")
    fake.wait_results[win_lock.mutex_name(lock.path)] = win_lock._WAIT_TIMEOUT

    with pytest.raises(supervisor_module.DataDirLockError, match=r"holder PID 4321, mode 'restore'"):
        lock.acquire()

    assert lock._mutex is None
    assert fake.closed  # the losing handle was closed


def test_data_dir_lock_windows_refuses_a_concurrent_holder_without_a_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    fake.wait_results[win_lock.mutex_name(lock.path)] = win_lock._WAIT_TIMEOUT

    with pytest.raises(supervisor_module.DataDirLockError, match="locked by another process"):
        lock.acquire()


def test_data_dir_lock_windows_recovers_an_abandoned_mutex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A crashed holder leaves an ABANDONED mutex: the next start takes it."""
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    fake.wait_results[win_lock.mutex_name(lock.path)] = win_lock._WAIT_ABANDONED

    lock.acquire()
    try:
        holder = lock.holder
        assert holder is not None
        assert holder.pid == os.getpid()
    finally:
        lock.release()


def test_data_dir_lock_windows_create_failure_is_a_lock_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    fake.create_fails = True
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)

    with pytest.raises(supervisor_module.DataDirLockError, match="could not take the Windows data-dir mutex"):
        supervisor_module.DataDirLock(tmp_path / "data", mode="serve").acquire()


def test_data_dir_lock_windows_release_truncates_the_record_and_frees_the_mutex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    lock.acquire()

    lock.release()

    assert lock.holder is None  # the stale identity cannot outlive the lock
    assert lock.path.exists()  # the file itself is never unlinked
    assert not win_lock._OWNED
    assert supervisor_module._lock_is_free(lock.path) is True


def test_data_dir_lock_windows_release_is_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    lock.acquire()

    lock.release()
    lock.release()  # a second release is a no-op, never an error

    assert lock._mutex is None


def test_data_dir_lock_windows_holder_write_failure_releases_the_mutex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)

    def _boom(_self: object, _holder: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(supervisor_module.DataDirLock, "_write_holder_record", _boom)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")

    with pytest.raises(OSError, match="disk full"):
        lock.acquire()

    assert lock._mutex is None  # the mutex was released on the failure path
    assert not win_lock._OWNED
    assert fake.closed


def test_data_dir_lock_release_unlocks_through_the_seam(fake_fcntl: FakeFcntl, tmp_path: Path) -> None:
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    lock.acquire()

    lock.release()

    assert fake_fcntl.flock_calls[-1][1] == FakeFcntl.LOCK_UN
    assert lock._fd is None


def test_data_dir_lock_release_without_file_locking_closes_without_flock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The Windows arm must never reach for ``fcntl`` - it still closes the fd."""
    fake = FakeFcntl()
    _install_fake_fcntl(monkeypatch, fake)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock = supervisor_module.DataDirLock(tmp_path / "data", mode="serve")
    fd = os.open(str(tmp_path / "held.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    lock._fd = fd

    lock.release()

    assert not fake.flock_calls
    assert lock._fd is None
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.close(fd)  # release already closed it


def test_lock_is_free_windows_probes_the_named_mutex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = install_fake_win_kernel32(monkeypatch)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)
    lock_path = tmp_path / "data.lock"

    assert supervisor_module._lock_is_free(lock_path) is True
    fake.wait_results[win_lock.mutex_name(lock_path)] = win_lock._WAIT_TIMEOUT
    assert supervisor_module._lock_is_free(lock_path) is False
    assert not lock_path.exists()  # the Windows probe never opens the record file


def test_lock_is_free_windows_fails_closed_when_the_probe_cannot_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: False)

    def _unavailable(_path: Path) -> bool:
        raise win_lock.WindowsMutexError("kernel32 unavailable")

    monkeypatch.setattr(win_lock, "is_free", _unavailable)

    assert supervisor_module._lock_is_free(tmp_path / "data.lock") is False


def test_read_proc_starttime_uses_the_windows_identity_on_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")
    monkeypatch.setattr(win_lock, "process_starttime", lambda pid: 777)

    assert supervisor_module.read_proc_starttime(1234) == 777


def test_read_proc_starttime_degrades_to_unknown_when_the_identity_seam_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A best-effort identity read must degrade to None, never crash the boot."""
    monkeypatch.setattr(supervisor_module.sys, "platform", "win32")

    def _unavailable(_pid: int) -> int | None:
        raise win_lock.WindowsMutexError("kernel32 unavailable")

    monkeypatch.setattr(win_lock, "process_starttime", _unavailable)

    assert supervisor_module.read_proc_starttime(1234) is None


def test_read_proc_starttime_is_unknown_without_a_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_module.sys, "platform", "sunos5")

    assert supervisor_module.read_proc_starttime(1234) is None


def test_lock_is_free_probes_through_the_file_locking_seam(fake_fcntl: FakeFcntl, tmp_path: Path) -> None:
    lock_path = tmp_path / "data.lock"
    lock_path.write_text("", encoding="utf-8")

    assert supervisor_module._lock_is_free(lock_path) is True
    assert fake_fcntl.flock_calls[0][1] == FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB
    assert fake_fcntl.flock_calls[-1][1] == FakeFcntl.LOCK_UN


def test_lock_is_free_reports_a_held_probe_as_locked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = FakeFcntl(lock_error=OSError("held by another process"))
    _install_fake_fcntl(monkeypatch, fake)
    monkeypatch.setattr(supervisor_module, "supports_posix_file_locking", lambda: True)
    lock_path = tmp_path / "data.lock"
    lock_path.write_text("", encoding="utf-8")

    assert supervisor_module._lock_is_free(lock_path) is False


class RecordingProcess:
    """The teardown surface ``_signal_group`` uses: a pid and terminate()."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.terminate_calls = 0

    def terminate(self) -> None:
        self.terminate_calls += 1


def test_signal_group_terminates_when_posix_process_groups_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor_module, "supports_posix_process_groups", lambda: False)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: sent.append((pid, signum)), raising=False)
    process = RecordingProcess(4242)

    Supervisor._signal_group(process, signal.SIGTERM)

    assert process.terminate_calls == 1
    # The fallback must never pretend to own a Job Object: no PID signal is sent.
    assert not sent


def test_signal_group_signals_the_pid_when_the_group_cannot_be_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor_module, "supports_posix_process_groups", lambda: True)

    def _no_group(_pid: int) -> int:
        raise OSError("no such process group")

    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor_module.os, "getpgid", _no_group, raising=False)
    monkeypatch.setattr(supervisor_module.os, "kill", lambda pid, signum: sent.append((pid, signum)), raising=False)
    process = RecordingProcess(4243)

    Supervisor._signal_group(process, signal.SIGTERM)

    assert process.terminate_calls == 1
    assert sent == [(4243, signal.SIGTERM)]
