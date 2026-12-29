"""Unit tests for the SSRF-pinned httpx2 transport (ADR 066 D16)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import httpcore2
import pytest

from farna.core import egress_metrics, ssrf
from farna.core.ssrf_httpx2 import build_pinned_httpx2_transport_async

_PUBLIC_IP = "93.184.216.34"
_PUBLIC_IP_2 = "93.184.216.35"


class TestRejectedTargets:
    @pytest.mark.parametrize(
        "base_url",
        [
            "https://169.254.169.254/latest/meta-data",
            "https://127.0.0.1",
            "https://10.0.0.5",
            "http://93.184.216.34",
            "ftp://93.184.216.34",
        ],
        ids=["metadata", "loopback", "private", "insecure-http", "bad-scheme"],
    )
    async def test_blocked_or_non_https_targets_raise_value_error_and_record_rejection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        base_url: str,
    ) -> None:
        rejected: list[tuple[str, str, str]] = []
        pinned: list[tuple[str, str]] = []
        monkeypatch.setattr(
            egress_metrics,
            "record_rejected",
            lambda connector_type, host, reason: rejected.append((connector_type, host, reason)),
        )
        monkeypatch.setattr(
            egress_metrics,
            "record_pinned",
            lambda connector_type, host: pinned.append((connector_type, host)),
        )

        with pytest.raises(ValueError, match=r"URL|https"):
            await build_pinned_httpx2_transport_async(base_url)

        assert len(rejected) == 1
        assert rejected[0][0] == egress_metrics.TYPED_JUDGE_CONNECTOR_TYPE
        assert not pinned


class TestTransportBuild:
    async def test_literal_public_ip_builds_a_pinned_transport_and_records_the_pinned_metric(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pinned: list[tuple[str, str]] = []
        rejected: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            egress_metrics,
            "record_pinned",
            lambda connector_type, host: pinned.append((connector_type, host)),
        )
        monkeypatch.setattr(
            egress_metrics,
            "record_rejected",
            lambda connector_type, host, reason: rejected.append((connector_type, host, reason)),
        )

        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")

        assert transport is not None
        assert transport._pin_backend is transport._pool._network_backend
        assert transport._pin_backend._pinned_hosts == {_PUBLIC_IP: (_PUBLIC_IP,)}
        assert pinned == [(egress_metrics.TYPED_JUDGE_CONNECTOR_TYPE, _PUBLIC_IP)]
        assert not rejected

    async def test_transport_is_closeable_by_an_httpx2_client_context(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import httpx2

        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")

        async with httpx2.AsyncClient(transport=transport) as client:
            assert client is not None

        await transport.aclose()

    async def test_pin_map_contains_the_full_validated_ip_set(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)

        async def _fake_resolve(url: str, **kwargs: Any) -> ssrf.PinnedTarget:
            return ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            )

        monkeypatch.setattr(ssrf, "resolve_pinned_ip", _fake_resolve)

        transport = await build_pinned_httpx2_transport_async("https://api.example.test")

        assert transport._pin_backend._pinned_hosts == {
            "api.example.test": (_PUBLIC_IP, _PUBLIC_IP_2),
        }


class TestPinnedBackend:
    async def test_unpinned_host_is_refused_and_recorded_without_network(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        rejected: list[tuple[str, str, str]] = []
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            egress_metrics,
            "record_rejected",
            lambda connector_type, host, reason: rejected.append((connector_type, host, reason)),
        )
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        backend = transport._pin_backend

        with pytest.raises(ssrf.UnpinnedHostError):
            await backend.connect_tcp("evil.example.test", 443)

        assert rejected == [
            (
                egress_metrics.TYPED_JUDGE_CONNECTOR_TYPE,
                "evil.example.test",
                egress_metrics.REASON_UNPINNED,
            )
        ]
        assert backend.connect_calls == 0

    @pytest.mark.parametrize(
        "error_factory",
        [
            lambda: httpcore2.ConnectError("refused"),
            lambda: httpcore2.ConnectTimeout("timed out"),
        ],
        ids=["network-error", "timeout"],
    )
    async def test_failover_tries_the_next_pinned_ip_and_normalises_the_host(
        self,
        monkeypatch: pytest.MonkeyPatch,
        error_factory: Any,
    ) -> None:
        rejected: list[tuple[str, str, str]] = []
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            egress_metrics,
            "record_rejected",
            lambda connector_type, host, reason: rejected.append((connector_type, host, reason)),
        )

        async def _fake_resolve(url: str, **kwargs: Any) -> ssrf.PinnedTarget:
            return ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            )

        monkeypatch.setattr(ssrf, "resolve_pinned_ip", _fake_resolve)
        transport = await build_pinned_httpx2_transport_async("https://api.example.test")
        backend = transport._pin_backend
        attempts: list[tuple[str, int]] = []
        stream = object()

        async def _fake_connect(
            ip: str,
            port: int,
            *,
            timeout: float | None = None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            attempts.append((ip, port))
            if ip == _PUBLIC_IP:
                raise error_factory()
            return stream

        backend._connect_to_ip = _fake_connect

        result = await backend.connect_tcp("API.EXAMPLE.TEST.", 443)

        assert result is stream
        assert attempts == [(_PUBLIC_IP, 443), (_PUBLIC_IP_2, 443)]
        assert backend.connect_calls == 1
        assert not rejected

    async def test_connect_to_ip_delegates_to_the_httpcore_backend(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        backend = transport._pin_backend
        seen: list[tuple[Any, ...]] = []
        stream = object()

        async def _fake_anyio_connect(
            self: Any,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            seen.append((host, port, timeout, local_address, socket_options))
            return stream

        monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", _fake_anyio_connect)

        result = await backend._connect_to_ip(
            _PUBLIC_IP,
            443,
            timeout=1.5,
            local_address="127.0.0.1",
            socket_options=[(1, 2, 3)],
        )

        assert result is stream
        assert seen == [(_PUBLIC_IP, 443, 1.5, "127.0.0.1", [(1, 2, 3)])]

    async def test_empty_pin_set_fails_closed_without_connecting(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        backend_class = type(transport._pin_backend)
        backend = backend_class({"api.example.test": ()})

        with pytest.raises(RuntimeError, match="failover exhausted"):
            await backend.connect_tcp("api.example.test", 443)

    async def test_failover_raises_the_last_connect_error_when_every_ip_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)

        async def _fake_resolve(url: str, **kwargs: Any) -> ssrf.PinnedTarget:
            return ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            )

        monkeypatch.setattr(ssrf, "resolve_pinned_ip", _fake_resolve)
        transport = await build_pinned_httpx2_transport_async("https://api.example.test")
        backend = transport._pin_backend

        async def _always_fail(
            ip: str,
            port: int,
            *,
            timeout: float | None = None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            raise httpcore2.ConnectError(f"refused {ip}")

        backend._connect_to_ip = _always_fail

        with pytest.raises(httpcore2.ConnectError) as exc_info:
            await backend.connect_tcp("api.example.test", 443)

        assert str(exc_info.value) == f"refused {_PUBLIC_IP_2}"
        assert backend.connect_calls == 0


class TestAsyncResolver:
    async def test_async_builder_uses_the_async_resolver_and_never_the_sync_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[str] = []

        async def _fake_resolve(url: str, **kwargs: Any) -> ssrf.PinnedTarget:
            seen.append(url)
            return ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP,),
            )

        def _sync_must_not_be_called(url: str, **kwargs: Any) -> ssrf.PinnedTarget:
            raise AssertionError("the async builder must not call the sync DNS resolver")

        monkeypatch.setattr(ssrf, "resolve_pinned_ip", _fake_resolve)
        monkeypatch.setattr(ssrf, "_resolve_pinned_ip_sync", _sync_must_not_be_called)
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)

        transport = await build_pinned_httpx2_transport_async("https://api.example.test")

        assert seen == ["https://api.example.test"]
        assert transport._pin_backend._pinned_hosts == {"api.example.test": (_PUBLIC_IP,)}


class TestLoudnessGuard:
    async def test_completed_request_whose_pin_was_never_consulted_raises_and_logs_critical(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import httpx2

        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        request = httpx2.Request("GET", f"https://{_PUBLIC_IP}/")

        async def _fake_parent(self: Any, request: Any) -> Any:
            return httpx2.Response(200, request=request)

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _fake_parent)

        with caplog.at_level(logging.CRITICAL, logger="farna.core.ssrf_httpx2"), pytest.raises(ssrf.PinDroppedError):
            await transport.handle_async_request(request)

        assert any(record.message == "ssrf.pin_dropped" and record.levelno == logging.CRITICAL for record in caplog.records)

    async def test_completed_request_with_pin_consulted_passes_without_raising(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import httpx2

        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        request = httpx2.Request("GET", f"https://{_PUBLIC_IP}/")

        async def _fake_parent(self: Any, request: Any) -> Any:
            self._pin_backend.connect_calls += 1
            return httpx2.Response(200, request=request)

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _fake_parent)

        response = await transport.handle_async_request(request)

        assert response.status_code == 200
        assert transport._pin_proven is True

    async def test_connect_error_propagates_unmasked_and_does_not_fire_the_guard(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import httpx2

        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        transport = await build_pinned_httpx2_transport_async(f"https://{_PUBLIC_IP}")
        request = httpx2.Request("GET", f"https://{_PUBLIC_IP}/")

        async def _fake_parent(self: Any, request: Any) -> Any:
            raise httpcore2.ConnectError("connection refused")

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _fake_parent)

        with pytest.raises(httpcore2.ConnectError, match="connection refused"):
            await transport.handle_async_request(request)

        assert transport._pin_proven is False


class TestJevAwaitsAsyncTransportSeam:
    async def test_probe_awaits_the_async_transport_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.check_engine.typed_judge_jev as jev_module

        sentinel = object()
        seen: list[str] = []

        async def _fake_builder(base_url: str) -> Any:
            seen.append(base_url)
            return sentinel

        monkeypatch.setattr(jev_module, "build_pinned_httpx2_transport", _fake_builder)
        captured: dict[str, Any] = {}

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                captured["transport"] = kwargs.get("transport")
                self.models = self

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

            async def list(self) -> dict[str, Any]:
                return {"models": []}

        sdk = SimpleNamespace(AsyncTypeSafeClient=_Client, RetryPolicy=lambda **kwargs: kwargs)
        monkeypatch.setattr(jev_module, "_load_sdk", lambda: sdk)

        result = await jev_module.probe_jev_backend("sk-test", base_url="https://jev.example.test")

        assert result.ok is True
        assert captured["transport"] is sentinel
        assert seen == ["https://jev.example.test"]

    async def test_judge_awaits_the_async_transport_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.check_engine.typed_judge_jev as jev_module
        from farna.core.check_engine.typed_judge import JudgeIdentity

        sentinel = object()
        seen: list[str] = []

        async def _fake_builder(base_url: str) -> Any:
            seen.append(base_url)
            return sentinel

        monkeypatch.setattr(jev_module, "build_pinned_httpx2_transport", _fake_builder)
        captured: dict[str, Any] = {}

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                captured["transport"] = kwargs.get("transport")

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

            async def system_one(self, state: Any, questions: Any, *, model: Any = None) -> dict[str, Any]:
                return {"model": "jev-test", "answers": {"q1": {"type": "noul", "noul": 0.9}}}

        class _Noul:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        sdk = SimpleNamespace(
            AsyncTypeSafeClient=_Client,
            RetryPolicy=lambda **kwargs: kwargs,
            Noul=_Noul,
        )
        monkeypatch.setattr(jev_module, "_load_sdk", lambda: sdk)

        verdict = await jev_module.judge_questions_with_jev(
            api_key="sk-test",
            questions=[{"id": "q1", "type": "noul", "instructions": "Is it good?", "weight": 1.0, "required": False, "min_pass_confidence": 0.5}],
            content="agent output",
            pass_rule={"kind": "weighted_score_at_least", "threshold": 0.5},
            identity=JudgeIdentity(mechanism="decision_model", vendor="jev"),
            base_url="https://jev.example.test",
        )

        assert captured["transport"] is sentinel
        assert seen == ["https://jev.example.test"]
        assert verdict.outcome.value == "pass"
