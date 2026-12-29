"""Unit tests for the general egress mediator (FAR-3369, EGRESS-02 / EGRESS-04)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Callable
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, Self

import pytest

from farna.core import egress_mediator
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_GENERAL,
    EGRESS_AUDIENCE_MODEL,
    EGRESS_BROKER_URL_DOCKER_ENV,
    EGRESS_BROKER_URL_ENV,
    ERROR_CODE_BROKER_UNAVAILABLE,
    ERROR_CODE_TOKEN_DENIED,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressTokenBroker,
    SealedEgressPolicy,
)
from farna.core.egress_mediator import (
    ERROR_CODE_BAD_REQUEST,
    ERROR_CODE_DESTINATION_DENIED,
    ERROR_CODE_DESTINATION_UNREACHABLE,
    ERROR_CODE_OVERLOADED,
    ERROR_CODE_PROXY_AUTH_REQUIRED,
    LISTEN_PORT,
    REASON_NOT_APPROVED,
    REASON_NOT_PUBLIC,
    EgressMediator,
    MediatorLimits,
    MediatorRefusal,
    _connect_destination,
    _copy,
    _http_destination,
    _origin_key,
    _parse_head,
    _proxy_credentials,
    _Request,
    _response,
    is_public_address,
    run_mediator,
)

_RUN_ID = "22222222-2222-2222-2222-222222222222"
_ORG_ID = "11111111-1111-1111-1111-111111111111"
_SIGNING_KEY = "mediator-unit-test-key"
_BROKER_ORIGIN = "http://broker.internal:8000"


def _broker(signing_key: str = _SIGNING_KEY) -> EgressTokenBroker:
    return EgressTokenBroker(signing_key=signing_key)


def _mint(
    broker: EgressTokenBroker,
    *,
    audience: str = EGRESS_AUDIENCE_GENERAL,
    policy: SealedEgressPolicy | None = None,
    run_id: str = _RUN_ID,
) -> str:
    return broker.mint_token(
        run_id=run_id,
        audience=audience,
        org_id=_ORG_ID,
        ttl_seconds=600,
        node_id="node-7",
        egress_policy=policy,
    ).token


def _selected(*allowlist: str) -> SealedEgressPolicy:
    return SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=tuple(allowlist))


def _basic_header(run_id: str, token: str) -> str:
    encoded = base64.b64encode(f"{run_id}:{token}".encode()).decode("ascii")
    return f"Basic {encoded}"


def _request(headers: tuple[tuple[str, str], ...] = (), *, method: str = "GET", target: str = "/") -> _Request:
    return _Request(method=method, target=target, headers=headers)


def _decode_response(raw: bytes) -> tuple[HTTPStatus, dict[str, str], dict[str, Any]]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status_code = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return HTTPStatus(status_code), headers, json.loads(body)


async def _start_mediator(
    broker: EgressTokenBroker,
    *,
    broker_origin: str = _BROKER_ORIGIN,
    limits: MediatorLimits | None = None,
) -> tuple[EgressMediator, asyncio.Server, int]:
    mediator = EgressMediator(broker=broker, broker_origin=broker_origin, limits=limits)
    server = await mediator.serve("127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return mediator, server, port


async def _stop_server(server: asyncio.Server) -> None:
    server.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(server.wait_closed(), timeout=5)


async def _exchange(port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=5)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def _start_upstream(handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Any]) -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


class _FakeWriter:
    def __init__(self, *, can_write_eof: bool = True) -> None:
        self.data = bytearray()
        self.closed = False
        self.eof_written = False
        self._can_write_eof = can_write_eof

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def can_write_eof(self) -> bool:
        return self._can_write_eof

    def write_eof(self) -> None:
        self.eof_written = True

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class _BlockingReader:
    def __init__(self) -> None:
        self._event = asyncio.Event()

    async def read(self, _size: int = -1) -> bytes:
        await self._event.wait()
        return b""


class _EmptyReader:
    async def read(self, _size: int = -1) -> bytes:
        return b""


class _FailingReader:
    async def read(self, _size: int = -1) -> bytes:
        raise OSError("client reset")


class _CancellingReader:
    async def read(self, _size: int = -1) -> bytes:
        raise asyncio.CancelledError


# ---------------------------------------------------------------------------
# Address, origin, destination and request parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("::ffff:93.184.216.34", True),
        ("10.0.0.1", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("224.0.0.1", False),
        ("240.0.0.1", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("64:ff9b::5db8:d822", False),
        ("2002:5db8:d822::1", False),
        ("2001:0000:4136:e378:8000:63bf:3fff:fdd2", False),
        ("not-an-ip", False),
        ("example.com", False),
    ],
    ids=[
        "public-ipv4",
        "public-ipv6",
        "ipv4-mapped-public",
        "private-ipv4",
        "loopback-ipv4",
        "link-local",
        "multicast",
        "reserved",
        "loopback-ipv6",
        "ipv4-mapped-loopback",
        "nat64-private",
        "6to4-private",
        "teredo-embedded",
        "malformed",
        "hostname-not-ip",
    ],
)
def test_is_public_address_refuses_private_embedded_and_malformed(address: str, expected: bool) -> None:
    assert is_public_address(address) is expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://broker.internal:8000", "broker.internal:8000"),
        ("https://broker.example.com", None),
        ("http://broker.example.com/", "broker.example.com:80"),
        ("https://broker.example.com:8443/path", None),
        ("ftp://broker.example.com:21", None),
        ("http:///no-host", None),
        ("http://broker.example.com:notaport", None),
        ("http://[broken", None),
        ("", None),
    ],
    ids=[
        "http-default-port",
        "https-rejected",
        "http-explicit-root",
        "https-custom-port-rejected",
        "ftp-scheme",
        "missing-host",
        "invalid-port",
        "malformed-bracket",
        "empty",
    ],
)
def test_origin_key_parses_http_origins_and_rejects_unusable(url: str, expected: str | None) -> None:
    assert _origin_key(url) == expected


def test_parse_head_accepts_valid_request_and_strips_header_values() -> None:
    request = _parse_head(b"GET http://example.com:80/p HTTP/1.1\r\nHost: example.com\r\nX-Keep:  value  \r\n\r\n")
    assert request.method == "GET"
    assert request.target == "http://example.com:80/p"
    assert request.headers == (("Host", "example.com"), ("X-Keep", "value"))
    assert request.header("x-keep") == "value"
    assert not request.header("missing")


@pytest.mark.parametrize(
    "raw",
    [
        b"GET\r\n\r\n",
        b"G3T / HTTP/1.1\r\n\r\n",
        b"GET / HTTP/2.0\r\n\r\n",
        b"GET / HTTPS/1.1\r\n\r\n",
        b"\r\n\r\n",
    ],
    ids=["too-few-parts", "non-alpha-method", "bad-version", "bad-protocol", "empty-line"],
)
def test_parse_head_refuses_bad_request_lines(raw: bytes) -> None:
    with pytest.raises(MediatorRefusal) as exc_info:
        _parse_head(raw)
    assert exc_info.value.status == HTTPStatus.BAD_REQUEST
    assert exc_info.value.code == ERROR_CODE_BAD_REQUEST


@pytest.mark.parametrize(
    "raw",
    [
        b"GET / HTTP/1.1\r\nNoColon\r\n\r\n",
        b"GET / HTTP/1.1\r\n: empty-name\r\n\r\n",
        b"GET / HTTP/1.1\r\n Leading: value\r\n\r\n",
        b"GET / HTTP/1.1\r\nTrailing : value\r\n\r\n",
        b"GET / HTTP/1.1\r\nName: va\rlue\r\n\r\n",
        b"GET / HTTP/1.1\r\nName: va\nlue\r\n\r\n",
    ],
    ids=["no-colon", "empty-name", "leading-space", "trailing-space", "embedded-cr", "embedded-lf"],
)
def test_parse_head_refuses_malformed_headers(raw: bytes) -> None:
    with pytest.raises(MediatorRefusal) as exc_info:
        _parse_head(raw)
    assert exc_info.value.code == ERROR_CODE_BAD_REQUEST


def test_connect_destination_parses_host_and_ipv6() -> None:
    host = _connect_destination("example.com:443")
    assert host.host == "example.com"
    assert host.port == 443
    assert host.key == "example.com:443"
    v6 = _connect_destination("[2001:0db8::1]:8443")
    assert v6.host == "2001:0db8::1"
    assert v6.port == 8443
    assert v6.key == "[2001:db8::1]:8443"


@pytest.mark.parametrize(
    "target",
    [
        "example.com",
        "user@example.com:443",
        "example.com/443",
        "example.com:99999",
        ":443",
        "[broken:443",
    ],
    ids=["no-port", "userinfo", "path", "port-out-of-range", "no-host", "bad-ipv6"],
)
def test_connect_destination_refuses_malformed_targets(target: str) -> None:
    with pytest.raises(MediatorRefusal) as exc_info:
        _connect_destination(target)
    assert exc_info.value.code == ERROR_CODE_BAD_REQUEST


def test_http_destination_rewrites_absolute_form_request_and_drops_hop_headers() -> None:
    request = _request(
        headers=(
            ("Host", "example.com"),
            ("Proxy-Authorization", "Basic secret"),
            ("Connection", "keep-alive, X-Hop"),
            ("X-Hop", "drop-me"),
            ("X-Keep", "kept"),
            ("Keep-Alive", "timeout=5"),
        ),
        target="http://example.com/path?q=1&x=2",
    )
    destination = _http_destination(request)
    assert destination.host == "example.com"
    assert destination.port == 80
    head = destination.head.decode("latin-1")
    lines = head.split("\r\n")
    assert lines[0] == "GET /path?q=1&x=2 HTTP/1.1"
    assert "Host: example.com" in lines
    assert "X-Keep: kept" in lines
    assert "Connection: close" in lines
    assert not any(line.lower().startswith("proxy-authorization") for line in lines)
    assert not any(line.lower().startswith("x-hop") for line in lines)
    assert not any(line.lower().startswith("keep-alive") for line in lines)


def test_http_destination_uses_explicit_port_and_root_path() -> None:
    destination = _http_destination(_request(target="http://example.com:8080"))
    assert destination.port == 8080
    assert destination.head.startswith(b"GET / HTTP/1.1\r\n")


@pytest.mark.parametrize(
    "target",
    [
        "/relative/path",
        "https://example.com/path",
        "http://user@example.com/path",
        "http://example.com:notaport/path",
        "http://[broken/path",
    ],
    ids=["relative", "https", "userinfo", "bad-port", "bad-ipv6"],
)
def test_http_destination_refuses_non_plain_http_absolute_form(target: str) -> None:
    with pytest.raises(MediatorRefusal) as exc_info:
        _http_destination(_request(target=target))
    assert exc_info.value.code == ERROR_CODE_BAD_REQUEST


def test_proxy_credentials_decodes_basic_run_and_token() -> None:
    encoded = base64.b64encode(b"run%2Did:tok%3Den").decode("ascii")
    run_id, token = _proxy_credentials(_request(headers=(("Proxy-Authorization", f"Basic {encoded}"),)))
    assert run_id == "run-id"
    assert token == "tok=en"


@pytest.mark.parametrize(
    "header",
    [
        "",
        "Bearer something",
        "Basic !!!not-base64",
        "Basic " + base64.b64encode(b"runtoken").decode(),
        "Basic " + base64.b64encode(b":token").decode(),
        "Basic " + base64.b64encode(b"\xff\xfe:\x00").decode(),
    ],
    ids=["missing", "wrong-scheme", "bad-base64", "no-colon", "empty-run-id", "bad-utf8"],
)
def test_proxy_credentials_refuses_missing_or_malformed_credentials(header: str) -> None:
    headers: tuple[tuple[str, str], ...] = (("Proxy-Authorization", header),) if header else ()
    with pytest.raises(MediatorRefusal) as exc_info:
        _proxy_credentials(_request(headers=headers))
    assert exc_info.value.status == HTTPStatus.PROXY_AUTHENTICATION_REQUIRED
    assert exc_info.value.code == ERROR_CODE_PROXY_AUTH_REQUIRED


def test_response_sets_proxy_authenticate_and_error_code_headers_selectively() -> None:
    auth_required = _response(HTTPStatus.PROXY_AUTHENTICATION_REQUIRED, {"error_code": ERROR_CODE_PROXY_AUTH_REQUIRED, "message": "auth"})
    head, _, body = auth_required.partition(b"\r\n\r\n")
    assert b"Proxy-Authenticate: Basic" in head
    assert b"X-Farna-Error-Code: egress.mediator_auth_required" in head
    assert json.loads(body)["error_code"] == ERROR_CODE_PROXY_AUTH_REQUIRED

    ok = _response(HTTPStatus.OK, {"service": "farna-egress-mediator", "status": "ok"})
    ok_head = ok.partition(b"\r\n\r\n")[0]
    assert b"Proxy-Authenticate" not in ok_head
    assert b"X-Farna-Error-Code" not in ok_head


# ---------------------------------------------------------------------------
# Health and authentication
# ---------------------------------------------------------------------------


def test_health_reports_ok_when_signing_key_and_broker_origin_configured() -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    assert mediator.health() == (HTTPStatus.OK, {"service": "farna-egress-mediator", "status": "ok"})


def test_health_reports_unhealthy_without_signing_key() -> None:
    mediator = EgressMediator(broker=_broker(signing_key=""), broker_origin=_BROKER_ORIGIN)
    status_code, body = mediator.health()
    assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert body == {"service": "farna-egress-mediator", "status": "unhealthy"}


def test_health_reports_unhealthy_without_broker_origin() -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin="")
    status_code, body = mediator.health()
    assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert body == {"service": "farna-egress-mediator", "status": "unhealthy"}


def test_constructor_defaults_to_process_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(egress_mediator, "default_egress_broker", lambda: broker)
    mediator = EgressMediator(broker_origin=_BROKER_ORIGIN)
    assert mediator.health()[0] == HTTPStatus.OK


def test_authenticate_rejects_token_without_destination_policy() -> None:
    broker = _broker()
    token = _mint(broker, policy=None)
    mediator = EgressMediator(broker=broker, broker_origin=_BROKER_ORIGIN)
    request = _request(headers=(("Proxy-Authorization", _basic_header(_RUN_ID, token)),), method="CONNECT", target="example.com:443")
    with pytest.raises(MediatorRefusal) as exc_info:
        mediator._authenticate(request)
    assert exc_info.value.status == HTTPStatus.FORBIDDEN
    assert exc_info.value.code == ERROR_CODE_TOKEN_DENIED
    assert "no destination policy" in exc_info.value.message


# ---------------------------------------------------------------------------
# Real socket behaviour: health, malformed requests, limits, refusals
# ---------------------------------------------------------------------------


async def test_socket_health_endpoint_answers_without_auth() -> None:
    broker = _broker()
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(port, b"GET /health HTTP/1.1\r\nHost: mediator\r\n\r\n")
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.OK
        assert headers["content-type"] == "application/json"
        assert body == {"service": "farna-egress-mediator", "status": "ok"}
    finally:
        await _stop_server(server)


async def test_socket_health_endpoint_reports_unhealthy_service() -> None:
    _mediator, server, port = await _start_mediator(_broker(signing_key=""), broker_origin=_BROKER_ORIGIN)
    try:
        raw = await _exchange(port, b"GET /health HTTP/1.1\r\nHost: mediator\r\n\r\n")
        status_code, _headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert body["status"] == "unhealthy"
    finally:
        await _stop_server(server)


async def test_socket_health_still_answers_when_connection_cap_exhausted() -> None:
    limits = MediatorLimits(connections=0)
    _mediator, server, port = await _start_mediator(_broker(), limits=limits)
    try:
        raw = await _exchange(port, b"GET /health HTTP/1.1\r\nHost: mediator\r\n\r\n")
        assert _decode_response(raw)[0] == HTTPStatus.OK
        overloaded = await _exchange(port, b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n\r\n")
        status_code, headers, body = _decode_response(overloaded)
        assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert headers["x-farna-error-code"] == ERROR_CODE_OVERLOADED
        assert body["error_code"] == ERROR_CODE_OVERLOADED
    finally:
        await _stop_server(server)


async def test_socket_connection_cap_bounds_headerless_connections() -> None:
    limits = MediatorLimits(connections=1, overflow_connections=1, head_seconds=5.0, overflow_head_seconds=5.0)
    mediator, server, port = await _start_mediator(_broker(), limits=limits)
    holders: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    try:
        for _ in range(2):
            holders.append(await asyncio.open_connection("127.0.0.1", port))
            for _ in range(100):
                if mediator._active == len(holders):
                    break
                await asyncio.sleep(0)
        assert mediator._active == 2

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        holders.append((reader, writer))
        raw = await asyncio.wait_for(reader.read(), timeout=2)
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert headers["x-farna-error-code"] == ERROR_CODE_OVERLOADED
        assert body["error_code"] == ERROR_CODE_OVERLOADED
    finally:
        for _reader, writer in holders:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        await _stop_server(server)


async def test_socket_malformed_request_gets_named_bad_request_code() -> None:
    _mediator, server, port = await _start_mediator(_broker())
    try:
        raw = await _exchange(port, b"BROKEN\r\n\r\n")
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.BAD_REQUEST
        assert headers["x-farna-error-code"] == ERROR_CODE_BAD_REQUEST
        assert body["error_code"] == ERROR_CODE_BAD_REQUEST
    finally:
        await _stop_server(server)


async def test_socket_oversized_request_head_is_refused() -> None:
    limits = MediatorLimits(head_bytes=64)
    _mediator, server, port = await _start_mediator(_broker(), limits=limits)
    try:
        raw = await _exchange(port, b"GET / HTTP/1.1\r\nX-Long: " + b"a" * 200 + b"\r\n\r\n")
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE
        assert headers["x-farna-error-code"] == ERROR_CODE_BAD_REQUEST
        assert "too large" in body["message"]
    finally:
        await _stop_server(server)


async def test_socket_header_timeout_is_refused() -> None:
    limits = MediatorLimits(head_seconds=0.01)
    _mediator, server, port = await _start_mediator(_broker(), limits=limits)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            raw = await asyncio.wait_for(reader.read(), timeout=5)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        status_code, _headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.REQUEST_TIMEOUT
        assert body["error_code"] == ERROR_CODE_BAD_REQUEST
    finally:
        await _stop_server(server)


async def test_handle_ignores_client_disconnect_without_responding(caplog: pytest.LogCaptureFixture) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    reader = asyncio.StreamReader()
    reader.feed_eof()
    writer = _FakeWriter()
    with caplog.at_level(logging.INFO, logger="farna.core.egress_mediator"):
        await mediator.handle(reader, writer)  # type: ignore[arg-type]
    assert writer.closed is True
    assert not writer.data
    assert mediator._active == 0
    assert "egress_mediator.client_disconnected" in caplog.text


async def test_socket_missing_proxy_credentials_gets_407() -> None:
    _mediator, server, port = await _start_mediator(_broker())
    try:
        raw = await _exchange(port, b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.PROXY_AUTHENTICATION_REQUIRED
        assert "proxy-authenticate" in headers
        assert headers["x-farna-error-code"] == ERROR_CODE_PROXY_AUTH_REQUIRED
        assert body["error_code"] == ERROR_CODE_PROXY_AUTH_REQUIRED
    finally:
        await _stop_server(server)


async def test_socket_denied_token_gets_403_with_broker_token_code() -> None:
    broker = _broker()
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT example.com:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, 'fecb1_forged')}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.FORBIDDEN
        assert headers["x-farna-error-code"] == ERROR_CODE_TOKEN_DENIED
        assert body["error_code"] == ERROR_CODE_TOKEN_DENIED
    finally:
        await _stop_server(server)


async def test_socket_model_audience_token_is_denied_at_general_proxy() -> None:
    broker = _broker()
    model_token = _mint(broker, audience=EGRESS_AUDIENCE_MODEL, policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND))
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT example.com:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, model_token)}\r\n\r\n".encode(),
        )
        status_code, body_code = _decode_response(raw)[:2]
        assert status_code == HTTPStatus.FORBIDDEN
        assert body_code["x-farna-error-code"] == ERROR_CODE_TOKEN_DENIED
    finally:
        await _stop_server(server)


async def test_socket_broker_without_signing_key_returns_503() -> None:
    broker = _broker(signing_key="")
    token = "fecb1_token"
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT example.com:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, _body = _decode_response(raw)
        assert status_code == HTTPStatus.SERVICE_UNAVAILABLE
        assert headers["x-farna-error-code"] == ERROR_CODE_BROKER_UNAVAILABLE
    finally:
        await _stop_server(server)


async def test_socket_disallowed_destination_is_denied_without_resolving() -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT denied.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.FORBIDDEN
        assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_DENIED
        assert body["error_code"] == ERROR_CODE_DESTINATION_DENIED
    finally:
        await _stop_server(server)


async def test_socket_private_destination_is_denied_with_destination_denied_code(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("private.test:443"))

    async def _resolve(_url: str) -> SimpleNamespace:
        return SimpleNamespace(ips=("10.0.0.1",))

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT private.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.FORBIDDEN
        assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_DENIED
        assert body["error_code"] == ERROR_CODE_DESTINATION_DENIED
    finally:
        await _stop_server(server)


async def test_socket_unresolvable_destination_returns_502_destination_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("missing.test:443"))

    async def _resolve(_url: str) -> SimpleNamespace:
        raise ValueError("DNS resolution failed for missing.test. Cannot verify the target is not internal.")

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT missing.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.BAD_GATEWAY
        assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_UNREACHABLE
        assert body["error_code"] == ERROR_CODE_DESTINATION_UNREACHABLE
    finally:
        await _stop_server(server)


async def test_socket_destination_resolved_to_no_addresses_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("empty.test:443"))

    async def _resolve(_url: str) -> SimpleNamespace:
        return SimpleNamespace(ips=())

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT empty.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.BAD_GATEWAY
        assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_UNREACHABLE
        assert body["error_code"] == ERROR_CODE_DESTINATION_UNREACHABLE
    finally:
        await _stop_server(server)


async def test_socket_non_dns_resolution_error_is_denied_not_public(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("internal.test:443"))

    async def _resolve(_url: str) -> SimpleNamespace:
        raise ValueError("URL targets a private/internal network address: 10.0.0.1.")

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    _mediator, server, port = await _start_mediator(broker)
    try:
        raw = await _exchange(
            port,
            b"CONNECT internal.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode(),
        )
        status_code, headers, body = _decode_response(raw)
        assert status_code == HTTPStatus.FORBIDDEN
        assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_DENIED
        assert body["error_code"] == ERROR_CODE_DESTINATION_DENIED
    finally:
        await _stop_server(server)


# ---------------------------------------------------------------------------
# Relay happy paths
# ---------------------------------------------------------------------------


def _connect_instance_to_loopback(mediator: EgressMediator, monkeypatch: pytest.MonkeyPatch, upstream_port: int) -> list[tuple[tuple[str, ...], int]]:
    calls: list[tuple[tuple[str, ...], int]] = []

    async def _fake_connect(addresses: tuple[str, ...], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        calls.append((tuple(addresses), port))
        return await asyncio.open_connection("127.0.0.1", upstream_port)

    monkeypatch.setattr(mediator, "_connect", _fake_connect)
    return calls


async def test_connect_tunnel_relays_to_pinned_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    resolved_urls: list[str] = []

    async def _resolve(url: str) -> SimpleNamespace:
        resolved_urls.append(url)
        return SimpleNamespace(ips=("93.184.216.34", "93.184.216.35"))

    async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(1024):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    upstream, upstream_port = await _start_upstream(_echo)
    mediator, server, port = await _start_mediator(broker)
    connect_calls = _connect_instance_to_loopback(mediator, monkeypatch, upstream_port)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"CONNECT allowed.test:443 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n\r\n".encode())
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            assert head == b"HTTP/1.1 200 Connection established\r\n\r\n"
            writer.write(b"ping-through-tunnel")
            await writer.drain()
            echoed = await asyncio.wait_for(reader.readexactly(len(b"ping-through-tunnel")), timeout=5)
            assert echoed == b"ping-through-tunnel"
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        assert resolved_urls == ["https://allowed.test:443"]
        assert connect_calls == [(("93.184.216.34", "93.184.216.35"), 443)]
    finally:
        await _stop_server(server)
        await _stop_server(upstream)


async def test_plain_http_proxy_request_is_rewritten_and_relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND))
    received: list[bytes] = []

    async def _upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            received.append(request)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _resolve(url: str) -> SimpleNamespace:
        assert url == "https://public.test:80"
        return SimpleNamespace(ips=("93.184.216.34",))

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    upstream, upstream_port = await _start_upstream(_upstream_handler)
    mediator, server, port = await _start_mediator(broker)
    connect_calls = _connect_instance_to_loopback(mediator, monkeypatch, upstream_port)
    try:
        raw = await _exchange(
            port,
            b"GET http://public.test/data?x=1 HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\n".encode() + b"X-Custom: kept\r\nConnection: keep-alive\r\n\r\n",
        )
        assert raw.endswith(b"\r\n\r\nok")
        assert len(received) == 1
        forwarded = received[0].decode("latin-1")
        assert forwarded.startswith("GET /data?x=1 HTTP/1.1\r\n")
        assert "Host: public.test" in forwarded
        assert "X-Custom: kept" in forwarded
        assert "Proxy-Authorization" not in forwarded
        assert connect_calls == [(("93.184.216.34",), 80)]
    finally:
        await _stop_server(server)
        await _stop_server(upstream)


async def test_broker_origin_allows_only_the_broker_proxy_post_path(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    resolved: list[str] = []
    seen: list[bytes] = []

    async def _resolve(url: str) -> SimpleNamespace:
        resolved.append(url)
        return SimpleNamespace(ips=("93.184.216.34",))

    async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_head = await reader.readuntil(b"\r\n\r\n")
            seen.append(request_head)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    upstream, upstream_port = await _start_upstream(_answer)
    mediator, server, port = await _start_mediator(broker)
    connect_calls = _connect_instance_to_loopback(mediator, monkeypatch, upstream_port)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            request = f"POST http://broker.internal:8000/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1/chat HTTP/1.1\r\n".encode() + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            writer.write(request)
            await writer.drain()
            raw = await asyncio.wait_for(reader.read(), timeout=5)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        assert raw.endswith(b"ok")
        assert not resolved
        assert connect_calls == [(("broker.internal",), 8000)]
        assert len(seen) == 1
        assert seen[0].startswith(f"POST /api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1/chat HTTP/1.1\r\n".encode())
    finally:
        await _stop_server(server)
        await _stop_server(upstream)


async def test_broker_origin_allows_the_pinned_agent_bundle_get(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    resolved: list[str] = []

    async def _resolve(url: str) -> SimpleNamespace:
        resolved.append(url)
        return SimpleNamespace(ips=("93.184.216.34",))

    async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    upstream, upstream_port = await _start_upstream(_answer)
    mediator, server, port = await _start_mediator(broker)
    connect_calls = _connect_instance_to_loopback(mediator, monkeypatch, upstream_port)
    try:
        raw = await _exchange(
            port,
            b"GET http://broker.internal:8000/api/v1/agent-versions/11111111-1111-1111-1111-111111111111/bundle HTTP/1.1\r\n" + f"Proxy-Authorization: {_basic_header(_RUN_ID, token)}\r\nHost: broker.internal:8000\r\n\r\n".encode(),
        )
        assert raw.endswith(b"ok")
        assert not resolved
        assert connect_calls == [(("broker.internal",), 8000)]
    finally:
        await _stop_server(server)
        await _stop_server(upstream)


def test_broker_origin_exemption_is_false_for_another_destination() -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)

    assert mediator._is_broker_origin_exempt(_connect_destination("example.com:443"), SimpleNamespace(run_id=_RUN_ID)) is False


def test_module_entrypoint_runs_main(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import runpy

    from farna.core import logging_config

    calls: list[str] = []
    monkeypatch.setattr(logging_config, "configure_logging", lambda: calls.append("configure"))

    def _run(coroutine: Any) -> None:
        coroutine.close()
        calls.append("run")

    monkeypatch.setattr(asyncio, "run", _run)

    runpy.run_path(egress_mediator.__file__, run_name="__main__")

    assert calls == ["configure", "run"]


async def test_broker_origin_denies_tunnel_and_non_broker_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    connect_calls: list[tuple[tuple[str, ...], int]] = []

    async def _connect(addresses: tuple[str, ...], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        connect_calls.append((addresses, port))
        raise AssertionError("broker exemption must not open an upstream for a disallowed request")

    mediator, server, port = await _start_mediator(broker)
    monkeypatch.setattr(mediator, "_connect", _connect)
    auth = _basic_header(_RUN_ID, token)
    requests = [
        b"CONNECT broker.internal:8000 HTTP/1.1\r\n" + f"Proxy-Authorization: {auth}\r\n\r\n".encode(),
        b"POST http://broker.internal:8000/api/v1/admin/other HTTP/1.1\r\n" + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\n\r\n".encode(),
        f"GET http://broker.internal:8000/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1/models HTTP/1.1\r\n".encode() + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\n\r\n".encode(),
        f"POST http://broker.internal:8000/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1/../../admin HTTP/1.1\r\n".encode() + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\n\r\n".encode(),
        f"POST http://broker.internal:8000/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/%2e%2e/%2e%2e/admin HTTP/1.1\r\n".encode() + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\n\r\n".encode(),
        f"POST http://broker.internal:8000/api/v1/egress/broker/{_RUN_ID}/proxy/OPENCODE_API_KEY/v1//chat HTTP/1.1\r\n".encode() + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\n\r\n".encode(),
        b"POST http://broker.internal:8000/api/v1/egress/broker/99999999-9999-9999-9999-999999999999/proxy/OPENCODE_API_KEY/v1/chat HTTP/1.1\r\n" + f"Proxy-Authorization: {auth}\r\nHost: broker.internal:8000\r\nContent-Length: 0\r\n\r\n".encode(),
    ]
    try:
        for request in requests:
            raw = await _exchange(port, request)
            status_code, headers, body = _decode_response(raw)
            assert status_code == HTTPStatus.FORBIDDEN
            assert headers["x-farna-error-code"] == ERROR_CODE_DESTINATION_DENIED
            assert body["error_code"] == ERROR_CODE_DESTINATION_DENIED
        assert not connect_calls
    finally:
        await _stop_server(server)


async def test_connect_fails_over_between_addresses_and_refuses_when_all_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    attempts: list[tuple[str, int]] = []
    sentinel_reader = SimpleNamespace()
    sentinel_writer = SimpleNamespace()

    async def _open(host: str, port: int) -> tuple[Any, Any]:
        attempts.append((host, port))
        if host == "93.184.216.34":
            raise OSError("first address refused")
        return sentinel_reader, sentinel_writer

    monkeypatch.setattr(egress_mediator.asyncio, "open_connection", _open)
    result = await mediator._connect(("93.184.216.34", "93.184.216.35"), 443)
    assert result == (sentinel_reader, sentinel_writer)
    assert attempts == [("93.184.216.34", 443), ("93.184.216.35", 443)]

    async def _always_fail(_host: str, _port: int) -> tuple[Any, Any]:
        raise OSError("refused")

    monkeypatch.setattr(egress_mediator.asyncio, "open_connection", _always_fail)
    with pytest.raises(MediatorRefusal) as exc_info:
        await mediator._connect(("93.184.216.34",), 443)
    assert exc_info.value.status == HTTPStatus.BAD_GATEWAY
    assert exc_info.value.code == ERROR_CODE_DESTINATION_UNREACHABLE


async def test_approved_addresses_denies_unapproved_without_policy_entry() -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("allowed.test:443"))
    claims = broker.verify_token(token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)
    with pytest.raises(MediatorRefusal) as exc_info:
        await EgressMediator._approved_addresses(_connect_destination("denied.test:443"), claims)
    assert exc_info.value.reason == REASON_NOT_APPROVED


async def test_approved_addresses_denies_private_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("private.test:443"))
    claims = broker.verify_token(token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)

    async def _resolve(_url: str) -> SimpleNamespace:
        return SimpleNamespace(ips=("93.184.216.34", "10.0.0.5"))

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    with pytest.raises(MediatorRefusal) as exc_info:
        await EgressMediator._approved_addresses(_connect_destination("private.test:443"), claims)
    assert exc_info.value.reason == REASON_NOT_PUBLIC


async def test_approved_addresses_reports_empty_resolution_as_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    token = _mint(broker, policy=_selected("empty.test:443"))
    claims = broker.verify_token(token, run_id=_RUN_ID, audience=EGRESS_AUDIENCE_GENERAL)

    async def _resolve(_url: str) -> SimpleNamespace:
        return SimpleNamespace(ips=())

    monkeypatch.setattr(egress_mediator, "resolve_pinned_ip", _resolve)
    with pytest.raises(MediatorRefusal) as exc_info:
        await EgressMediator._approved_addresses(_connect_destination("empty.test:443"), claims)
    assert exc_info.value.status == HTTPStatus.BAD_GATEWAY
    assert exc_info.value.code == ERROR_CODE_DESTINATION_UNREACHABLE


async def test_relay_closes_idle_tunnel_pair(caplog: pytest.LogCaptureFixture) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN, limits=MediatorLimits(idle_seconds=0.01))
    client = (_BlockingReader(), _FakeWriter())
    upstream = (_BlockingReader(), _FakeWriter())
    with caplog.at_level(logging.INFO, logger="farna.core.egress_mediator"):
        await asyncio.wait_for(mediator._relay(client, upstream), timeout=5)  # type: ignore[arg-type]
    assert "egress_mediator.idle_closed" in caplog.text


async def test_relay_exits_when_idle_budget_already_spent(caplog: pytest.LogCaptureFixture) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN, limits=MediatorLimits(idle_seconds=-1.0))
    client = (_BlockingReader(), _FakeWriter())
    upstream = (_BlockingReader(), _FakeWriter())
    with caplog.at_level(logging.INFO, logger="farna.core.egress_mediator"):
        await asyncio.wait_for(mediator._relay(client, upstream), timeout=1)  # type: ignore[arg-type]
    assert "egress_mediator.idle_closed" in caplog.text


async def test_relay_finishes_when_both_directions_are_cancelled() -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    client_writer = _FakeWriter()
    upstream_writer = _FakeWriter()
    client = (_CancellingReader(), client_writer)
    upstream = (_CancellingReader(), upstream_writer)
    await asyncio.wait_for(mediator._relay(client, upstream), timeout=1)  # type: ignore[arg-type]
    assert not client_writer.data
    assert not upstream_writer.data
    assert client_writer.eof_written is False
    assert upstream_writer.eof_written is False


async def test_relay_logs_both_directions_when_both_fail(caplog: pytest.LogCaptureFixture) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    client = (_FailingReader(), _FakeWriter())
    upstream = (_FailingReader(), _FakeWriter())
    with caplog.at_level(logging.WARNING, logger="farna.core.egress_mediator"):
        await asyncio.wait_for(mediator._relay(client, upstream), timeout=1)  # type: ignore[arg-type]
    records = [record for record in caplog.records if record.message == "egress_mediator.relay_failed"]
    assert {record.direction for record in records} == {"upload", "download"}


async def test_copy_skips_write_eof_when_transport_cannot() -> None:
    writer = _FakeWriter(can_write_eof=False)
    await _copy(_EmptyReader(), writer, lambda: None)  # type: ignore[arg-type]
    assert writer.eof_written is False


async def test_relay_tears_down_and_logs_when_upload_fails(caplog: pytest.LogCaptureFixture) -> None:
    mediator = EgressMediator(broker=_broker(), broker_origin=_BROKER_ORIGIN)
    client = (_FailingReader(), _FakeWriter())
    upstream = (_BlockingReader(), _FakeWriter())
    with caplog.at_level(logging.WARNING, logger="farna.core.egress_mediator"):
        await asyncio.wait_for(mediator._relay(client, upstream), timeout=1)  # type: ignore[arg-type]
    records = [record for record in caplog.records if record.message == "egress_mediator.relay_failed"]
    assert len(records) == 1
    assert records[0].direction == "upload"
    assert records[0].error == "OSError"


# ---------------------------------------------------------------------------
# Process entry points
# ---------------------------------------------------------------------------


async def test_run_mediator_serves_configured_host_and_port(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv(EGRESS_BROKER_URL_ENV, _BROKER_ORIGIN)
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST", "127.0.0.1")
    captured: dict[str, Any] = {}

    class _FakeServer:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def serve_forever(self) -> None:
            raise asyncio.CancelledError

    class _FakeMediator:
        def __init__(self, *, broker_origin: str = "") -> None:
            captured["broker_origin"] = broker_origin
            self._health_reason = "startup check detail"

        async def serve(self, host: str, port: int) -> _FakeServer:
            captured["host"] = host
            captured["port"] = port
            return _FakeServer()

        def health(self) -> tuple[HTTPStatus, dict[str, str]]:
            return HTTPStatus.OK, {"status": "ok"}

    monkeypatch.setattr(egress_mediator, "EgressMediator", _FakeMediator)
    with caplog.at_level(logging.INFO, logger="farna.core.egress_mediator"), pytest.raises(asyncio.CancelledError):
        await run_mediator()
    assert captured == {"broker_origin": _BROKER_ORIGIN, "host": "127.0.0.1", "port": LISTEN_PORT}
    started_records = [record for record in caplog.records if record.message == "egress_mediator.started"]
    assert len(started_records) == 1
    assert started_records[0].reason == "startup check detail"

    resolved_providers: list[str] = []

    def _resolve(provider: str) -> str:
        resolved_providers.append(provider)
        return "http://resolved-broker:8000"

    monkeypatch.delenv(EGRESS_BROKER_URL_ENV, raising=False)
    monkeypatch.delenv(EGRESS_BROKER_URL_DOCKER_ENV, raising=False)
    monkeypatch.setattr(egress_mediator, "resolve_egress_broker_base_url", _resolve)
    with pytest.raises(asyncio.CancelledError):
        await run_mediator()
    assert captured["broker_origin"] == "http://resolved-broker:8000"
    assert resolved_providers == ["docker"]

    monkeypatch.setenv(EGRESS_BROKER_URL_DOCKER_ENV, "http://docker-broker:8080")
    with pytest.raises(asyncio.CancelledError):
        await run_mediator()
    assert captured["broker_origin"] == "http://docker-broker:8080"


def test_main_configures_logging_and_suppresses_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _fake_run() -> None:
        calls.append("run")

    monkeypatch.setattr(egress_mediator, "run_mediator", _fake_run)
    monkeypatch.setattr("farna.core.logging_config.configure_logging", lambda: calls.append("logging"))
    egress_mediator.main()
    assert calls == ["logging", "run"]


def test_main_exits_cleanly_on_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(egress_mediator, "run_mediator", _interrupted)
    monkeypatch.setattr("farna.core.logging_config.configure_logging", lambda: None)
    egress_mediator.main()
