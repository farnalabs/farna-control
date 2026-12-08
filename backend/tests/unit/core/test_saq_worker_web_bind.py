"""FAR-3069: the system worker fails LOUDLY when its health port is held.

Reproduction: a start after an unclean stop found a leftover system worker
already on 127.0.0.1:8081. ``aiohttp`` raised ``OSError(EADDRINUSE)``, the
worker was retried like any crash five times, and the launcher tripped TERMINAL
degraded state (``degraded.json`` written, every component reported down, a
plain restart refusing). The port was held by one orphan, but the failure was
converted into a whole-install outage that needed ``start --clear-degraded``.

The runner must classify a bind collision distinctly: name the holder (PID where
it can be determined), and exit with
``policy.NON_TRANSIENT_CHILD_EXIT_CODE`` so the supervisor stops that child
instead of feeding the crash budget.
"""

from __future__ import annotations

import errno
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import farna.core.saq_worker as sw
from farna.launcher import policy
from farna.launcher.port_holder import PortHolder


def _settings() -> SimpleNamespace:
    return SimpleNamespace(saq_auth_password="secret", saq_auth_username="admin")


def _bind_oserror() -> OSError:
    return OSError(errno.EADDRINUSE, "Address already in use")


class NoopLoop:
    """A loop stand-in that consumes (closes) any coroutine it is given.

    ``run_system_web`` creates its real loop and schedules tasks on it; the
    serving call is faked here, so a real loop would leak its self-pipe socket
    and leave the startup coroutine "never awaited". Closing the coroutine keeps
    the suite's ResourceWarning/RuntimeWarning-as-error policy satisfied.
    """

    def create_task(self, awaitable: Any) -> MagicMock:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        return MagicMock()


class FakeWeb:
    """Minimal stand-in for ``aiohttp.web`` whose ``run_app`` raises *error*."""

    def __init__(self, error: Exception) -> None:
        self.run_app = MagicMock(side_effect=error)


def test_bind_conflict_raises_the_classified_error_naming_the_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held port raises SystemWorkerBindError with the port and the PID."""
    monkeypatch.setattr(sw, "find_port_holder", lambda _port: PortHolder(pid=4242, command="orphan-worker"))
    web = FakeWeb(_bind_oserror())

    with pytest.raises(sw.SystemWorkerBindError) as excinfo:
        sw._serve_web_until_startup_outcome(web, MagicMock(), MagicMock(), [])

    message = str(excinfo.value)
    assert "127.0.0.1:8081" in message
    assert "PID 4242 (orphan-worker)" in message
    assert "kill 4242" in message
    assert excinfo.value.port == 8081


def test_bind_conflict_without_an_identifiable_holder_names_the_lookup_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown holder: say so honestly and give the command that finds it."""
    monkeypatch.setattr(sw, "find_port_holder", lambda _port: None)

    message = sw.system_web_bind_conflict_message(8081, _bind_oserror())

    assert "could not be identified" in message
    assert "lsof -nP -iTCP:8081" in message
    assert "ss -ltnp" in message
    assert "PID" not in message


def test_a_non_bind_oserror_is_not_classified_as_a_hold() -> None:
    """Only EADDRINUSE is a held port; any other OSError is a real failure."""
    web = FakeWeb(OSError(errno.ENOTSOCK, "Socket operation on non-socket"))

    with pytest.raises(OSError, match="non-socket") as excinfo:
        sw._serve_web_until_startup_outcome(web, MagicMock(), MagicMock(), [])

    assert not isinstance(excinfo.value, sw.SystemWorkerBindError)
    assert excinfo.value.errno == errno.ENOTSOCK


def _wire_run_system_web(monkeypatch: pytest.MonkeyPatch, *, run_app_error: Exception) -> MagicMock:
    """Wire ``run_system_web`` to fakes so it reaches the serving call."""
    queue = MagicMock()
    queue.connect = AsyncMock()
    queue.disconnect = AsyncMock()
    worker = MagicMock()
    worker.queue = queue
    worker.cron_jobs = []
    worker.start = AsyncMock()
    worker.stop = AsyncMock()

    monkeypatch.setattr(sw, "_assert_system_auth_configured", MagicMock())
    monkeypatch.setattr(sw, "get_settings", MagicMock(return_value=_settings()))
    monkeypatch.setattr(sw, "_probe_database", MagicMock())
    monkeypatch.setattr(sw, "Worker", MagicMock(return_value=worker))
    monkeypatch.setattr(sw, "system_settings", MagicMock(return_value={"queue": queue}))
    monkeypatch.setattr(sw, "reconcile_cron_registrations", AsyncMock())
    monkeypatch.setattr(sw, "_make_session_factory", MagicMock())
    monkeypatch.setattr("farna.core.cost_controller.probe.set_duplicate_terminal_cooldown", AsyncMock())
    monkeypatch.setattr("saq.web.aiohttp.create_app", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("aiohttp.web.run_app", MagicMock(side_effect=run_app_error))
    # No real event loop is needed: the serving call is the fake above. Avoiding
    # a real loop also keeps the test from leaking its self-pipe socket (the
    # suite treats ResourceWarning as an error).
    monkeypatch.setattr(sw.asyncio, "new_event_loop", lambda: NoopLoop())
    monkeypatch.setattr(sw, "_set_duplicate_terminal_cooldown", MagicMock(return_value=None))
    return worker


def test_run_system_web_exits_with_the_non_transient_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A held port exits 76 (terminal for the child), naming the holder."""
    monkeypatch.setattr(sw, "find_port_holder", lambda _port: PortHolder(pid=4242, command="orphan-worker"))
    _wire_run_system_web(monkeypatch, run_app_error=_bind_oserror())

    with pytest.raises(SystemExit) as excinfo:
        sw.run_system_web()

    assert excinfo.value.code == policy.NON_TRANSIENT_CHILD_EXIT_CODE
    assert policy.NON_TRANSIENT_CHILD_EXIT_CODE != policy.DEGRADED_EXIT_CODE
    assert "PID 4242" in capsys.readouterr().err


def test_bind_conflict_message_reports_the_os_error_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The message keeps the platform's own wording (Errno 48/98)."""
    monkeypatch.setattr(sw, "find_port_holder", lambda _port: PortHolder(pid=9, command=None))

    message = sw.system_web_bind_conflict_message(8081, _bind_oserror())

    assert "Address already in use" in message
    assert "PID 9" in message


def test_bind_conflict_message_falls_back_when_strerror_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OSError with no strerror still renders its ``str()`` detail."""
    monkeypatch.setattr(sw, "find_port_holder", lambda _port: None)
    error = OSError(errno.EADDRINUSE, "")

    message = sw.system_web_bind_conflict_message(8081, error)

    assert str(error) in message


def test_system_worker_bind_error_carries_its_port() -> None:
    """The error type exposes the port so a caller can report it precisely."""
    error: Any = sw.SystemWorkerBindError("held", port=8081)

    assert error.port == 8081
    assert isinstance(error, RuntimeError)
