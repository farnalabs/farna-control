"""Unit tests for the SSRF-pinned httpx2 transport (ADR 066 D16)."""

from __future__ import annotations

from typing import Any

import httpcore2
import pytest

from farna.core import egress_metrics, ssrf
from farna.core.ssrf_httpx2 import build_pinned_httpx2_transport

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
    def test_blocked_or_non_https_targets_raise_value_error_and_record_rejection(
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
            build_pinned_httpx2_transport(base_url)

        assert len(rejected) == 1
        assert rejected[0][0] == egress_metrics.TYPED_JUDGE_CONNECTOR_TYPE
        assert not pinned


class TestTransportBuild:
    def test_literal_public_ip_builds_a_pinned_transport_and_records_the_pinned_metric(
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

        transport = build_pinned_httpx2_transport(f"https://{_PUBLIC_IP}")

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
        transport = build_pinned_httpx2_transport(f"https://{_PUBLIC_IP}")

        async with httpx2.AsyncClient(transport=transport) as client:
            assert client is not None

        await transport.aclose()

    def test_pin_map_contains_the_full_validated_ip_set(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            ssrf,
            "_resolve_pinned_ip_sync",
            lambda url, **kwargs: ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            ),
        )

        transport = build_pinned_httpx2_transport("https://api.example.test")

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
        transport = build_pinned_httpx2_transport(f"https://{_PUBLIC_IP}")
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
        monkeypatch.setattr(
            ssrf,
            "_resolve_pinned_ip_sync",
            lambda url, **kwargs: ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            ),
        )
        transport = build_pinned_httpx2_transport("https://api.example.test")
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
        transport = build_pinned_httpx2_transport(f"https://{_PUBLIC_IP}")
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
        transport = build_pinned_httpx2_transport(f"https://{_PUBLIC_IP}")
        backend_class = type(transport._pin_backend)
        backend = backend_class({"api.example.test": ()})

        with pytest.raises(RuntimeError, match="failover exhausted"):
            await backend.connect_tcp("api.example.test", 443)

    async def test_failover_raises_the_last_connect_error_when_every_ip_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(egress_metrics, "record_pinned", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            ssrf,
            "_resolve_pinned_ip_sync",
            lambda url, **kwargs: ssrf.PinnedTarget(
                scheme="https",
                host="api.example.test",
                port=None,
                ips=(_PUBLIC_IP, _PUBLIC_IP_2),
            ),
        )
        transport = build_pinned_httpx2_transport("https://api.example.test")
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
