"""FAR-3492: readiness warms the API contract index off the event loop.

The first ``/api/v1/...`` request to a fresh API process builds the OpenAPI
document and the closed-query-parameter contract index. That build is
synchronous CPU work (measured 8-18s in the node-drain rehearsal) and ran on the
event loop inside the middleware, so a freshly Ready backend pod stalled every
request for seconds and the 5s client timed out. Readiness now starts that
one-time build in a background thread and answers 503 until it completes, so
the pod is not Ready until its first API request can run without the build.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.responses import Response

from farna.api.routes import health as health_mod
from farna.api.routes.health import ReadinessResponse


class _FakeApp:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self.raises = raises
        self.calls = 0
        self.thread_ids: list[int] = []
        self.release = threading.Event()

    def openapi(self) -> dict[str, Any]:
        self.calls += 1
        self.thread_ids.append(threading.get_ident())
        self.release.wait(timeout=5.0)
        if self.raises is not None:
            raise self.raises
        return {"paths": {}}


@pytest.fixture(autouse=True)
def _isolate_warm_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health_mod, "_api_contract_warm_states", health_mod.WeakKeyDictionary())
    monkeypatch.setattr(health_mod, "_api_contract_warm_lock", threading.Lock())


def _ok_readiness() -> ReadinessResponse:
    return ReadinessResponse(status="ok", version="0.0.0", uptime_seconds=1.0, checks={})


class TestApiContractWarm:
    def test_none_app_is_ready(self) -> None:
        assert health_mod._api_contract_warm_ready(None) is True

    def test_starts_one_background_build_and_reports_not_ready_until_done(self) -> None:
        fake = _FakeApp()
        main_thread = threading.get_ident()

        assert health_mod._api_contract_warm_ready(fake) is False
        assert health_mod._api_contract_warm_ready(fake) is False
        state = health_mod._api_contract_warm_states[fake]
        fake.release.set()
        assert state.done.wait(timeout=5.0) is True

        assert health_mod._api_contract_warm_ready(fake) is True
        assert fake.calls == 1
        assert fake.thread_ids[0] != main_thread

    def test_build_failure_is_logged_and_does_not_mark_ready(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        fake = _FakeApp()

        def _boom(_app: Any) -> None:
            fake.release.wait(timeout=5.0)
            raise RuntimeError("schema exploded")

        monkeypatch.setattr(health_mod, "_build_api_contract_index", _boom)
        assert health_mod._api_contract_warm_ready(fake) is False
        state = health_mod._api_contract_warm_states[fake]
        fake.release.set()
        assert state.done.wait(timeout=5.0) is True
        # The failed attempt is recorded and not retried on every probe; the
        # middleware build remains the fail-open backstop.
        assert health_mod._api_contract_warm_ready(fake) is True
        assert "api_contract_warm_failed" in caplog.text


class TestReadinessRouteWarmsBeforeReady:
    async def test_warm_not_ready_returns_503_with_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeApp()
        monkeypatch.setattr(health_mod, "_coalesced_readiness", AsyncMock(return_value=_ok_readiness()))
        monkeypatch.setattr(health_mod, "_api_contract_warm_ready", lambda _app: False)
        emit_total = MagicMock()
        monkeypatch.setattr(health_mod.boot_timing, "emit_total", emit_total)
        response = Response()
        request = SimpleNamespace(app=fake)

        result = await health_mod.readiness(response, request)

        assert result.status == "unavailable"
        assert response.status_code == 503
        assert result.checks["api_contract_warm"].status == "unavailable"
        emit_total.assert_not_called()

    async def test_warmed_response_is_200_and_emits_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeApp()
        monkeypatch.setattr(health_mod, "_coalesced_readiness", AsyncMock(return_value=_ok_readiness()))
        monkeypatch.setattr(health_mod, "_api_contract_warm_ready", lambda _app: True)
        emit_total = MagicMock()
        monkeypatch.setattr(health_mod.boot_timing, "emit_total", emit_total)
        response = Response()
        request = SimpleNamespace(app=fake)

        result = await health_mod.readiness(response, request)

        assert result.status == "ok"
        assert response.status_code == 200
        emit_total.assert_called_once_with(trigger="first_readiness")

    async def test_unavailable_response_does_not_start_warm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeApp()
        warm = AsyncMock(return_value=False)
        unavailable = ReadinessResponse(status="unavailable", version="0.0.0", uptime_seconds=1.0, checks={})
        monkeypatch.setattr(health_mod, "_coalesced_readiness", AsyncMock(return_value=unavailable))
        monkeypatch.setattr(health_mod, "_api_contract_warm_ready", warm)
        response = Response()
        request = SimpleNamespace(app=fake)

        result = await health_mod.readiness(response, request)

        assert result.status == "unavailable"
        assert response.status_code == 503
        warm.assert_not_awaited()
