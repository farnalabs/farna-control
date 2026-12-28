"""Unit tests for the Windows selector event-loop policy install (FAR-2346).

Locks that the helper installs ``WindowsSelectorEventLoopPolicy`` only on
Windows (and only when the policy class exists), is a no-op off Windows, and
is invoked at the process entry points: the launcher foreground runner, the
SAQ worker module import, and the CLI group callback.
"""

from __future__ import annotations

import ast
import signal
import sys
from pathlib import Path

import pytest

import farna.cli.main as cli_main
import farna.core.event_loop_policy as event_loop_policy
import farna.core.saq_worker as saq_worker
import farna.launcher.entry as entry_module
from farna.launcher.entry import BootError


class _FakeSelectorPolicy:
    """Stand-in for ``asyncio.WindowsSelectorEventLoopPolicy`` on POSIX."""


def test_is_windows_matches_current_platform() -> None:
    assert event_loop_policy._is_windows() == (sys.platform == "win32")


def test_install_sets_windows_selector_policy_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_loop_policy, "_is_windows", lambda: True)
    monkeypatch.setattr(
        event_loop_policy.asyncio,
        "WindowsSelectorEventLoopPolicy",
        _FakeSelectorPolicy,
        raising=False,
    )
    installed: list[object] = []
    monkeypatch.setattr(event_loop_policy.asyncio, "set_event_loop_policy", installed.append)

    event_loop_policy.install_windows_selector_event_loop_policy()

    assert len(installed) == 1
    assert isinstance(installed[0], _FakeSelectorPolicy)


def test_install_is_idempotent_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_loop_policy, "_is_windows", lambda: True)
    monkeypatch.setattr(
        event_loop_policy.asyncio,
        "WindowsSelectorEventLoopPolicy",
        _FakeSelectorPolicy,
        raising=False,
    )
    installed: list[object] = []
    monkeypatch.setattr(event_loop_policy.asyncio, "set_event_loop_policy", installed.append)

    event_loop_policy.install_windows_selector_event_loop_policy()
    event_loop_policy.install_windows_selector_event_loop_policy()

    assert len(installed) == 2
    for policy in installed:
        assert isinstance(policy, _FakeSelectorPolicy)


def test_install_is_noop_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_loop_policy, "_is_windows", lambda: False)
    installed: list[object] = []
    monkeypatch.setattr(event_loop_policy.asyncio, "set_event_loop_policy", installed.append)

    event_loop_policy.install_windows_selector_event_loop_policy()

    assert not installed


def test_install_is_noop_when_selector_policy_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(event_loop_policy, "_is_windows", lambda: True)
    monkeypatch.delattr(event_loop_policy.asyncio, "WindowsSelectorEventLoopPolicy", raising=False)
    installed: list[object] = []
    monkeypatch.setattr(event_loop_policy.asyncio, "set_event_loop_policy", installed.append)

    event_loop_policy.install_windows_selector_event_loop_policy()

    assert not installed


def test_saq_worker_init_once_installs_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        saq_worker,
        "install_windows_selector_event_loop_policy",
        lambda: calls.append("called"),
    )

    saq_worker._init_once_install_windows_event_loop_policy()

    assert calls == ["called"]


def test_saq_worker_installs_policy_at_module_import() -> None:
    tree = ast.parse(Path(saq_worker.__file__).read_text(encoding="utf-8"))
    top_level_calls = [node.value.func.id for node in tree.body if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)]
    assert "_init_once_install_windows_event_loop_policy" in top_level_calls


def test_cli_group_callback_installs_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        event_loop_policy,
        "install_windows_selector_event_loop_policy",
        lambda: calls.append("called"),
    )

    assert callable(cli_main.cli.callback)
    cli_main.cli.callback()

    assert calls == ["called"]


def test_run_foreground_installs_policy_before_boot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from farna.launcher import supervisor as supervisor_mod

    class FailLock:
        def __init__(self, data_dir: object, mode: str = "serve") -> None:
            pass

        def acquire(self) -> None:
            raise BootError("lock refused")

        def release(self) -> None:
            pass

    calls: list[str] = []
    monkeypatch.setattr(
        event_loop_policy,
        "install_windows_selector_event_loop_policy",
        lambda: calls.append("called"),
    )
    monkeypatch.setattr(supervisor_mod, "DataDirLock", FailLock)
    original_sigint = signal.getsignal(signal.SIGINT)
    original_sigterm = signal.getsignal(signal.SIGTERM)

    try:
        with pytest.raises(BootError, match="lock refused"):
            entry_module._run_foreground(tmp_path / "data", bin_dir=tmp_path, serve=None)
    finally:
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)

    assert calls == ["called"]
