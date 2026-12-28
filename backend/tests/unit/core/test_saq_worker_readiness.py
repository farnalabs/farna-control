"""Unit tests for the FAR-3492 worker readiness endpoint.

The chart probes ``GET /healthz/worker`` on the saq-runner and saq-system
pods. The endpoint must report ready only when this worker's own SAQ heartbeat
entry is live in Redis (the same ``saq:{queue}:stats`` entry the API readiness
gate reads), must fail closed when the check cannot run, and must be a no-op
when ``FARNA_CONTROL_WORKER_READY_PORT`` is unset.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import Any

import aiohttp
import pytest

import farna.core.saq_worker as sw


class _FakeQueue:
    name = "runs"

    def __init__(self, workers: dict[str, Any] | None = None, *, raises: Exception | None = None) -> None:
        self.workers = workers or {}
        self.raises = raises
        self.info_calls = 0

    async def info(self) -> dict[str, Any]:
        self.info_calls += 1
        if self.raises is not None:
            raise self.raises
        return {"workers": self.workers}


class _FakeWorker:
    def __init__(self, *, queue: _FakeQueue | None = None, started: bool = True, shutting_down: bool = False) -> None:
        self.id = "worker-1"
        self.queue = queue or _FakeQueue()
        self.event: asyncio.Event | None = asyncio.Event() if started else None
        if self.event is not None and shutting_down:
            self.event.set()
        self.heartbeat_calls = 0

    async def worker_info(self, ttl: int = 60) -> None:
        self.heartbeat_calls += 1
        _ = ttl


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestWorkerReadyPort:
    def test_unset_or_empty_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(sw._WORKER_READY_PORT_ENV, raising=False)
        assert sw._worker_ready_port() is None
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, "   ")
        assert sw._worker_ready_port() is None

    def test_valid_port_parsed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, "8082")
        assert sw._worker_ready_port() == 8082

    @pytest.mark.parametrize("value", ["not-a-port", "0", "70000"])
    def test_invalid_port_fails_hard(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, value)
        with pytest.raises(RuntimeError, match=sw._WORKER_READY_PORT_ENV):
            sw._worker_ready_port()


class TestWorkerHeartbeatRegistered:
    async def test_registered_heartbeat_is_ready(self) -> None:
        worker = _FakeWorker(queue=_FakeQueue({"worker-1": {"metadata": {}}}))
        ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is True
        assert "registered" in detail

    async def test_missing_worker_entry_is_not_ready(self) -> None:
        worker = _FakeWorker(queue=_FakeQueue({"someone-else": {}}))
        ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is False
        assert "not registered" in detail

    async def test_unstarted_worker_is_not_ready(self) -> None:
        worker = _FakeWorker(started=False)
        ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is False
        assert "has not started" in detail

    async def test_shutting_down_worker_is_not_ready(self) -> None:
        worker = _FakeWorker(shutting_down=True)
        ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is False
        assert "shutting down" in detail

    async def test_heartbeat_check_failure_fails_closed(self, caplog: pytest.LogCaptureFixture) -> None:
        worker = _FakeWorker(queue=_FakeQueue(raises=RuntimeError("redis down")))
        with caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"):
            ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is False
        assert "heartbeat check failed" in detail
        assert "readiness_heartbeat_check_failed" in caplog.text

    async def test_non_dict_info_is_not_ready(self) -> None:
        worker = _FakeWorker()

        async def _info() -> Any:
            return "unexpected"

        worker.queue.info = _info  # type: ignore[method-assign]
        ok, detail = await sw._worker_heartbeat_registered(worker)  # type: ignore[arg-type]
        assert ok is False
        assert "not registered" in detail


class TestHeartbeatRefresher:
    async def test_refreshes_until_cancelled_and_logs_failures(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setattr(sw, "_WORKER_HEARTBEAT_REFRESH_SECONDS", 0.0)
        worker = _FakeWorker()
        calls = 0

        async def _worker_info(ttl: int = 60) -> None:
            nonlocal calls
            calls += 1
            worker.heartbeat_calls += 1
            if calls == 1:
                raise RuntimeError("redis blip")
            if calls == 2:
                raise asyncio.CancelledError

        worker.worker_info = _worker_info  # type: ignore[method-assign]
        with (
            caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"),
            pytest.raises(asyncio.CancelledError),
        ):
            await sw._refresh_worker_heartbeat(worker)  # type: ignore[arg-type]
        assert calls == 2
        assert "heartbeat_refresh_failed" in caplog.text

    async def test_success_then_cancel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "_WORKER_HEARTBEAT_REFRESH_SECONDS", 0.0)
        worker = _FakeWorker()
        calls = 0

        async def _worker_info(ttl: int = 60) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError

        worker.worker_info = _worker_info  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await sw._refresh_worker_heartbeat(worker)  # type: ignore[arg-type]
        assert calls == 2


class TestConsumeTaskResult:
    async def test_normal_task_is_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        async def _ok() -> None:
            return None

        task = asyncio.create_task(_ok())
        await task
        with caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"):
            sw._consume_task_result(task)
        assert "readiness_task_failed" not in caplog.text

    async def test_cancelled_task_is_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        async def _sleep() -> None:
            await asyncio.sleep(60)

        task = asyncio.create_task(_sleep())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"):
            sw._consume_task_result(task)
        assert "readiness_task_failed" not in caplog.text

    async def test_failed_task_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        async def _boom() -> None:
            raise RuntimeError("task broke")

        task = asyncio.create_task(_boom())
        with pytest.raises(RuntimeError):
            await task
        with caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"):
            sw._consume_task_result(task)
        assert "readiness_task_failed" in caplog.text


class TestHeartbeatStartupHook:
    async def test_returns_without_worker(self) -> None:
        ctx: dict[str, Any] = {}
        await sw._startup_worker_heartbeat_hook(ctx)
        assert ctx == {}

    async def test_starts_heartbeat_task_with_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "_WORKER_HEARTBEAT_REFRESH_SECONDS", 3600.0)
        worker = _FakeWorker()
        ctx: dict[str, Any] = {"worker": worker}
        await sw._startup_worker_heartbeat_hook(ctx)
        try:
            task = ctx[sw._WORKER_READY_CTX_HEARTBEAT]
            assert task is not None
            assert not task.done()
        finally:
            await sw._stop_worker_readiness(ctx)


class TestReadinessServer:
    async def test_startup_hook_is_noop_when_port_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(sw._WORKER_READY_PORT_ENV, raising=False)
        ctx: dict[str, Any] = {}
        await sw._startup_worker_readiness_hook(ctx)
        assert ctx == {}

    async def test_startup_hook_returns_without_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, str(_free_port()))
        ctx: dict[str, Any] = {}
        await sw._startup_worker_readiness_hook(ctx)
        assert ctx == {}

    async def test_endpoint_reports_ready_then_not_ready(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sw, "_WORKER_HEARTBEAT_REFRESH_SECONDS", 3600.0)
        port = _free_port()
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, str(port))
        worker = _FakeWorker(queue=_FakeQueue({"worker-1": {"metadata": {}}}))
        ctx: dict[str, Any] = {"worker": worker}
        await sw._startup_worker_heartbeat_hook(ctx)
        await sw._startup_worker_readiness_hook(ctx)
        try:
            assert sw._WORKER_READY_CTX_RUNNER in ctx
            assert sw._WORKER_READY_CTX_HEARTBEAT in ctx
            url = f"http://127.0.0.1:{port}{sw._WORKER_READY_PATH}"
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    assert response.status == 200
                    payload = json.loads(await response.text())
                assert payload["status"] == "ready"
                assert payload["queue"] == "runs"
                assert worker.event is not None
                worker.event.set()
                async with session.get(url) as response:
                    assert response.status == 503
                    payload = json.loads(await response.text())
                assert payload["status"] == "not-ready"
        finally:
            await sw._stop_worker_readiness(ctx)
        assert sw._WORKER_READY_CTX_RUNNER not in ctx
        assert sw._WORKER_READY_CTX_HEARTBEAT not in ctx

    async def test_startup_hook_cleans_up_when_bind_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        port = _free_port()
        monkeypatch.setenv(sw._WORKER_READY_PORT_ENV, str(port))
        worker = _FakeWorker()
        ctx: dict[str, Any] = {"worker": worker}

        from aiohttp import web

        cleanup_called = False

        class _FailingSite:
            def __init__(self, runner: Any, host: str, port: int) -> None:
                self.runner = runner

            async def start(self) -> None:
                raise OSError("address already in use")

        async def _cleanup(self: Any) -> None:
            nonlocal cleanup_called
            cleanup_called = True

        monkeypatch.setattr(web, "TCPSite", _FailingSite)
        monkeypatch.setattr(web.AppRunner, "cleanup", _cleanup)
        with pytest.raises(OSError, match="address already in use"):
            await sw._startup_worker_readiness_hook(ctx)
        assert cleanup_called is True
        assert sw._WORKER_READY_CTX_RUNNER not in ctx

    async def test_stop_without_resources_is_noop(self) -> None:
        ctx: dict[str, Any] = {}
        await sw._stop_worker_readiness(ctx)
        assert ctx == {}

    async def test_stop_cancels_heartbeat_and_logs_cleanup_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        started = asyncio.Event()

        async def _forever() -> None:
            started.set()
            await asyncio.sleep(3600)

        class _FailingRunner:
            async def cleanup(self) -> None:
                raise RuntimeError("cleanup exploded")

        heartbeat = asyncio.create_task(_forever())
        await started.wait()
        ctx: dict[str, Any] = {
            sw._WORKER_READY_CTX_HEARTBEAT: heartbeat,
            sw._WORKER_READY_CTX_RUNNER: _FailingRunner(),
        }
        with caplog.at_level(logging.WARNING, logger="farna.core.saq_worker"):
            await sw._stop_worker_readiness(ctx)
        assert heartbeat.cancelled()
        assert sw._WORKER_READY_CTX_HEARTBEAT not in ctx
        assert sw._WORKER_READY_CTX_RUNNER not in ctx
        assert "readiness_server_cleanup_failed" in caplog.text

    async def test_stop_ignores_already_finished_heartbeat(self) -> None:
        async def _done() -> None:
            return None

        heartbeat = asyncio.create_task(_done())
        await heartbeat
        ctx: dict[str, Any] = {sw._WORKER_READY_CTX_HEARTBEAT: heartbeat}
        await sw._stop_worker_readiness(ctx)
        assert sw._WORKER_READY_CTX_HEARTBEAT not in ctx
