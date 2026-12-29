"""General egress mediator: the only way out of the internal job network.

Run as its own process from the backend image::

    python -m farna.core.egress_mediator

It is a small forward proxy: HTTPS (and any other TCP) through ``CONNECT``, and
plain HTTP through absolute-form requests. A job presents its per-run general
egress token as proxy credentials (user name = run id, password = token). The
approved destinations are sealed inside that token, so a job cannot widen them.

Every destination is resolved once, checked, and connected to at the checked
address. Private, loopback, link-local and metadata addresses are refused in
every mode, including when ``SSRF_ALLOW_PRIVATE_RANGES`` would allow them
elsewhere. The single exception is the exact configured origin of this
deployment's model-call broker.

The process needs the token signing key and the broker origin. It needs no
database, no Docker access and no provider credential.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from urllib.parse import unquote, urlsplit

from farna.core.egress_broker import (
    EGRESS_AUDIENCE_GENERAL,
    EGRESS_BROKER_URL_DOCKER_ENV,
    EGRESS_BROKER_URL_ENV,
    ERROR_CODE_TOKEN_DENIED,
    SEALED_EGRESS_OUTBOUND,
    EgressBrokerUnavailableError,
    EgressTokenBroker,
    EgressTokenClaims,
    EgressTokenDeniedError,
    default_egress_broker,
    resolve_egress_broker_base_url,
)
from farna.core.egress_mediation import MEDIATOR_HEALTH_PATH, MEDIATOR_SERVICE_NAME, destination_key
from farna.core.ssrf import resolve_pinned_ip

_log = logging.getLogger(__name__)
_LATIN1_ENCODING = "latin-1"

EGRESS_MEDIATOR_LISTEN_HOST_ENV = "FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST"
#: Optional host override for reaching the broker origin from the mediator
#: process (native launcher: the compose-internal broker name is mapped to
#: loopback; compose leaves this unset and resolves the service name normally).
EGRESS_BROKER_CONNECT_HOST_ENV = "FARNA_CONTROL_EGRESS_BROKER_CONNECT_HOST"
DEFAULT_LISTEN_HOST = "0.0.0.0"  # noqa: S104 # nosec B104 - reachable only on the networks the deployment attaches
LISTEN_PORT = 3128
#: Only the two job-facing control-plane routes may bypass the
#: public-destination and allowlist checks on the broker origin: the model
#: broker proxy POST and the pinned agent-bundle GET. CONNECT is deliberately
#: not exempt: an opaque tunnel to the control-plane API would let a job reach
#: any API route on the shared origin.
_BROKER_PROXY_PATH_RE = re.compile(r"^/api/v1/egress/broker/(?P<run_id>[0-9A-Za-z._-]+)/proxy/[A-Za-z0-9_.-]+/[A-Za-z0-9._~:/-]+$")
_AGENT_BUNDLE_PATH_RE = re.compile(r"^/api/v1/agent-versions/[0-9a-fA-F-]{36}/bundle$")

ERROR_CODE_DESTINATION_DENIED = "egress.destination_denied"
ERROR_CODE_DESTINATION_UNREACHABLE = "egress.destination_unreachable"
ERROR_CODE_PROXY_AUTH_REQUIRED = "egress.mediator_auth_required"
ERROR_CODE_BAD_REQUEST = "egress.mediator_bad_request"
ERROR_CODE_OVERLOADED = "egress.mediator_overloaded"

REASON_NOT_APPROVED = "not_approved"
REASON_NOT_PUBLIC = "not_public"

_NAT64_PREFIX = IPv6Network("64:ff9b::/96")
_DEFAULT_PORTS = {"http": 80, "https": 443}
#: Never forwarded upstream: proxy credentials and per-connection headers.
_DROPPED_REQUEST_HEADERS = frozenset({"proxy-authorization", "proxy-connection", "connection", "keep-alive", "host", "upgrade", "te"})
_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class MediatorLimits:
    """Bounds on one client connection and on the whole process."""

    head_bytes: int = 64 * 1024
    head_seconds: float = 15.0
    connect_seconds: float = 15.0
    idle_seconds: float = 900.0
    connections: int = 1024
    overflow_connections: int = 8
    overflow_head_seconds: float = 1.0


class MediatorRefusal(Exception):  # noqa: N818 - a refusal is an expected answer, not a fault
    """One named answer sent back to the job instead of a connection."""

    def __init__(self, status: HTTPStatus, code: str, message: str, *, reason: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason


@dataclass(frozen=True)
class _Request:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]

    def header(self, name: str) -> str:
        return next((value for key, value in self.headers if key.lower() == name), "")


@dataclass(frozen=True)
class _Destination:
    host: str
    port: int
    #: Rewritten request head for plain HTTP; empty for ``CONNECT``.
    head: bytes = field(default=b"", repr=False)
    method: str = ""
    path: str = ""

    @property
    def key(self) -> str:
        return destination_key(self.host, self.port)


def _embedded_addresses(address: IPv4Address | IPv6Address) -> list[IPv4Address | IPv6Address]:
    """Return the address plus any IPv4 address it carries inside it."""
    found: list[IPv4Address | IPv6Address] = [address]
    if isinstance(address, IPv6Address):
        found.extend(inner for inner in (address.ipv4_mapped, address.sixtofour) if inner is not None)
        if address.teredo is not None:
            found.extend(address.teredo)
        if address in _NAT64_PREFIX:
            found.append(IPv4Address(int(address) & 0xFFFFFFFF))
    return found


def is_public_address(value: str) -> bool:
    """Whether an address is public. No operator allowlist applies here."""
    try:
        address = ip_address(value)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not any(not (item.is_global and not (item.is_multicast or item.is_reserved or item.is_link_local)) for item in _embedded_addresses(address))


def _origin_key(url: str) -> str | None:
    """Return the ``host:port`` of an http(s) origin, or ``None`` when unusable."""
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme)
    except ValueError:
        return None
    if not parsed.hostname or port is None or parsed.scheme not in _DEFAULT_PORTS:
        return None
    return destination_key(parsed.hostname, port)


def _parse_head(raw: bytes) -> _Request:
    lines = raw.decode(_LATIN1_ENCODING).split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not (parts[0].isascii() and parts[0].isalpha()) or not parts[2].startswith("HTTP/1."):
        raise _bad_request("the request line is not valid")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator or not name or name != name.strip() or "\n" in line or "\r" in line:
            raise _bad_request("a request header is not valid")
        headers.append((name, value.strip()))
    return _Request(method=parts[0], target=parts[1], headers=tuple(headers))


def _bad_request(message: str) -> MediatorRefusal:
    return MediatorRefusal(HTTPStatus.BAD_REQUEST, ERROR_CODE_BAD_REQUEST, f"The egress mediator could not read this request because {message}.")


def _connect_destination(target: str) -> _Destination:
    try:
        parsed = urlsplit(f"//{target}")
        host, port = parsed.hostname, parsed.port
    except ValueError:
        host, port = None, None
    if not host or not port or "@" in target or "/" in target:
        raise _bad_request("the destination is not a host and port")
    return _Destination(host=host, port=port)


def _http_destination(request: _Request) -> _Destination:
    try:
        parsed = urlsplit(request.target)
        host, port = parsed.hostname, parsed.port or _DEFAULT_PORTS["http"]
    except ValueError:
        host, port = None, 0
    if not host or parsed.scheme != "http" or "@" in parsed.netloc:
        raise _bad_request("the destination is not a plain http address")
    path = parsed.path or "/"
    path_only = path
    if parsed.query:
        path = f"{path}?{parsed.query}"
    named_by_connection = {name.strip().lower() for name in request.header("connection").split(",")}
    kept = [(name, value) for name, value in request.headers if name.lower() not in _DROPPED_REQUEST_HEADERS | named_by_connection]
    lines = [f"{request.method} {path} HTTP/1.1", f"Host: {parsed.netloc}", *(f"{name}: {value}" for name, value in kept), "Connection: close", "", ""]
    return _Destination(
        host=host,
        port=port,
        head="\r\n".join(lines).encode(_LATIN1_ENCODING),
        method=request.method,
        path=path_only,
    )


def _proxy_credentials(request: _Request) -> tuple[str, str]:
    scheme, _, encoded = request.header("proxy-authorization").partition(" ")
    if scheme.lower() == "basic":
        with contextlib.suppress(binascii.Error, UnicodeDecodeError):
            run_id, separator, token = base64.b64decode(encoded.strip(), validate=True).decode("utf-8").partition(":")
            if separator and run_id.strip():
                return unquote(run_id), unquote(token)
    raise MediatorRefusal(HTTPStatus.PROXY_AUTHENTICATION_REQUIRED, ERROR_CODE_PROXY_AUTH_REQUIRED, "The egress mediator needs this run's egress token.")


def _denied(reason: str) -> MediatorRefusal:
    return MediatorRefusal(HTTPStatus.FORBIDDEN, ERROR_CODE_DESTINATION_DENIED, "This destination is not approved for this run.", reason=reason)


def _response(status: HTTPStatus, body: dict[str, str]) -> bytes:
    payload = json.dumps(body, sort_keys=True).encode("utf-8")
    extra = 'Proxy-Authenticate: Basic realm="farna-egress"\r\n' if status is HTTPStatus.PROXY_AUTHENTICATION_REQUIRED else ""
    code = f"X-Farna-Error-Code: {body['error_code']}\r\n" if "error_code" in body else ""
    head = f"HTTP/1.1 {status.value} {status.phrase}\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n{extra}{code}Connection: close\r\n\r\n"
    return head.encode(_LATIN1_ENCODING) + payload


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


class EgressMediator:
    """Authenticate, check and relay one job connection at a time."""

    def __init__(
        self,
        *,
        broker: EgressTokenBroker | None = None,
        broker_origin: str = "",
        limits: MediatorLimits | None = None,
    ) -> None:
        self._broker = broker or default_egress_broker()
        self._broker_origin = _origin_key(broker_origin)
        self._limits = limits or MediatorLimits()
        self._active = 0

    async def serve(self, host: str, port: int) -> asyncio.Server:
        """Start listening and return the server."""
        return await asyncio.start_server(self.handle, host, port, limit=self._limits.head_bytes)

    def health(self) -> tuple[HTTPStatus, dict[str, str]]:
        """Report healthy only when tokens can be checked and model calls routed."""
        reason = ""
        try:
            self._broker.assert_signing_key_available()
        except EgressBrokerUnavailableError:
            reason = "signing key is not configured"
        if not reason and self._broker_origin is None:
            reason = f"{EGRESS_BROKER_URL_ENV} is not configured"
        if reason:
            _log.warning("egress_mediator.unhealthy reason=%s", reason)
            return HTTPStatus.SERVICE_UNAVAILABLE, {"service": MEDIATOR_SERVICE_NAME, "status": "unhealthy"}
        return HTTPStatus.OK, {"service": MEDIATOR_SERVICE_NAME, "status": "ok"}

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve one client connection and always close it."""
        total_cap = self._limits.connections + self._limits.overflow_connections
        if self._active >= total_cap:
            writer.write(_response(HTTPStatus.SERVICE_UNAVAILABLE, {"error_code": ERROR_CODE_OVERLOADED, "message": "The egress mediator has too many open connections."}))
            with contextlib.suppress(OSError):
                await writer.drain()
            await _close(writer)
            return
        overflow = self._active >= self._limits.connections
        self._active += 1
        try:
            await self._serve_client(reader, writer, overflow=overflow)
        except (OSError, asyncio.IncompleteReadError):
            _log.info("egress_mediator.client_disconnected")
        finally:
            self._active -= 1
            await _close(writer)

    async def _serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, overflow: bool) -> None:
        try:
            timeout_seconds = self._limits.overflow_head_seconds if overflow else self._limits.head_seconds
            request = await self._read_request(reader, timeout_seconds=timeout_seconds)
            if request.method == "GET" and request.target == MEDIATOR_HEALTH_PATH:
                writer.write(_response(*self.health()))
                await writer.drain()
                return
            if overflow:
                raise MediatorRefusal(HTTPStatus.SERVICE_UNAVAILABLE, ERROR_CODE_OVERLOADED, "The egress mediator has too many open connections.")
            await self._mediate(request, reader, writer)
        except MediatorRefusal as refusal:
            body = {"error_code": refusal.code, "message": refusal.message}
            writer.write(_response(refusal.status, body))
            await writer.drain()

    async def _read_request(self, reader: asyncio.StreamReader, *, timeout_seconds: float) -> _Request:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout_seconds)
        except asyncio.LimitOverrunError:
            raise MediatorRefusal(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, ERROR_CODE_BAD_REQUEST, "The request headers are too large.") from None
        except TimeoutError:
            raise MediatorRefusal(HTTPStatus.REQUEST_TIMEOUT, ERROR_CODE_BAD_REQUEST, "The request headers did not arrive in time.") from None
        return _parse_head(raw)

    def _authenticate(self, request: _Request) -> EgressTokenClaims:
        run_id, token = _proxy_credentials(request)
        try:
            claims = self._broker.verify_token(token, run_id=run_id, audience=EGRESS_AUDIENCE_GENERAL)
        except EgressTokenDeniedError as exc:
            raise MediatorRefusal(HTTPStatus.FORBIDDEN, exc.error_code, "This run's egress token was denied.", reason=exc.reason) from None
        except EgressBrokerUnavailableError as exc:
            raise MediatorRefusal(HTTPStatus.SERVICE_UNAVAILABLE, exc.error_code, "The egress mediator cannot check egress tokens.") from None
        if claims.egress_policy is None:
            raise MediatorRefusal(HTTPStatus.FORBIDDEN, ERROR_CODE_TOKEN_DENIED, "This run's egress token carries no destination policy.")
        return claims

    async def _mediate(self, request: _Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        claims = self._authenticate(request)
        is_tunnel = request.method == "CONNECT"
        destination = _connect_destination(request.target) if is_tunnel else _http_destination(request)
        record = {"run_id": claims.run_id, "org_id": claims.org_id, "node_id": claims.node_id, "destination": destination.key}
        try:
            upstream_reader, upstream_writer = await self._open_upstream(destination, claims)
        except MediatorRefusal as refusal:
            _log.warning("egress_mediator.refused", extra={**record, "error_code": refusal.code, "reason": refusal.reason})
            raise
        _log.info("egress_mediator.connected", extra=record)
        try:
            if is_tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                upstream_writer.write(destination.head)
                await upstream_writer.drain()
            await self._relay((reader, writer), (upstream_reader, upstream_writer))
        finally:
            await _close(upstream_writer)

    def _is_broker_origin_exempt(self, destination: _Destination, claims: EgressTokenClaims) -> bool:
        """Whether a request may use the broker-origin private-address exemption."""
        if destination.key != self._broker_origin:
            return False
        if destination.method == "POST":
            path = destination.path
            if "//" in path or "%" in path or "\\" in path:
                return False
            if any(part in {"", ".", ".."} for part in path.removeprefix("/").split("/")):
                return False
            match = _BROKER_PROXY_PATH_RE.fullmatch(path)
            return match is not None and match.group("run_id") == claims.run_id
        if destination.method == "GET":
            return _AGENT_BUNDLE_PATH_RE.fullmatch(destination.path) is not None
        return False

    async def _open_upstream(self, destination: _Destination, claims: EgressTokenClaims) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if destination.key == self._broker_origin:
            if not self._is_broker_origin_exempt(destination, claims):
                raise _denied(REASON_NOT_APPROVED)
            connect_host = os.environ.get(EGRESS_BROKER_CONNECT_HOST_ENV, "").strip() or destination.host
            return await self._connect((connect_host,), destination.port)
        return await self._connect(await self._approved_addresses(destination, claims), destination.port)

    @staticmethod
    async def _approved_addresses(destination: _Destination, claims: EgressTokenClaims) -> tuple[str, ...]:
        policy = claims.egress_policy
        if policy is None or (policy.mode != SEALED_EGRESS_OUTBOUND and destination.key not in policy.allowlist):
            raise _denied(REASON_NOT_APPROVED)
        try:
            pinned = await resolve_pinned_ip(f"https://{destination.key}")
        except ValueError as exc:
            message = str(exc)
            if "DNS resolution" in message or "resolved to no addresses" in message:
                raise MediatorRefusal(HTTPStatus.BAD_GATEWAY, ERROR_CODE_DESTINATION_UNREACHABLE, "The destination name could not be resolved.") from None
            raise _denied(REASON_NOT_PUBLIC) from None
        if not pinned.ips:
            raise MediatorRefusal(HTTPStatus.BAD_GATEWAY, ERROR_CODE_DESTINATION_UNREACHABLE, "The destination name could not be resolved.")
        for address in pinned.ips:
            if not is_public_address(address):
                raise _denied(REASON_NOT_PUBLIC)
        return tuple(dict.fromkeys(pinned.ips))

    async def _connect(self, addresses: tuple[str, ...], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        for address in addresses:
            with contextlib.suppress(OSError):
                return await asyncio.wait_for(asyncio.open_connection(address, port), timeout=self._limits.connect_seconds)
        raise MediatorRefusal(HTTPStatus.BAD_GATEWAY, ERROR_CODE_DESTINATION_UNREACHABLE, "The destination did not accept the connection.")

    async def _relay(
        self,
        client: tuple[asyncio.StreamReader, asyncio.StreamWriter],
        upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    ) -> None:
        """Copy both directions until the destination finishes or the pair goes idle."""
        loop = asyncio.get_running_loop()
        last_activity = loop.time()

        def _touch() -> None:
            nonlocal last_activity
            last_activity = loop.time()

        upload = asyncio.create_task(_copy(client[0], upstream[1], _touch))
        download = asyncio.create_task(_copy(upstream[0], client[1], _touch))
        try:
            while not download.done():
                remaining = last_activity + self._limits.idle_seconds - loop.time()
                if remaining <= 0:
                    _log.info("egress_mediator.idle_closed")
                    return
                await asyncio.wait({download}, timeout=remaining)
        finally:
            upload.cancel()
            download.cancel()
            await asyncio.gather(upload, download, return_exceptions=True)


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, touch: Callable[[], None]) -> None:
    """Copy one direction, then pass the end of stream on."""
    while data := await reader.read(_CHUNK_BYTES):
        touch()
        writer.write(data)
        await writer.drain()
    writer.write_eof()


def _configured_broker_origin() -> str:
    """Return the job-facing broker origin, using the shared resolver fallback.

    ``FARNA_CONTROL_EGRESS_BROKER_URL`` wins when set. Otherwise resolve the
    same way the Docker job side does (public URL, loopback rewritten to the
    Docker host gateway) so the mediator exempts the origin jobs actually call.
    """
    explicit = os.environ.get(EGRESS_BROKER_URL_ENV, "").strip()
    if explicit:
        return explicit
    docker_explicit = os.environ.get(EGRESS_BROKER_URL_DOCKER_ENV, "").strip()
    if docker_explicit:
        return docker_explicit
    return resolve_egress_broker_base_url("docker")


async def run_mediator() -> None:
    """Serve until cancelled, using this process's environment."""
    mediator = EgressMediator(broker_origin=_configured_broker_origin())
    server = await mediator.serve(os.environ.get(EGRESS_MEDIATOR_LISTEN_HOST_ENV) or DEFAULT_LISTEN_HOST, LISTEN_PORT)
    status, body = mediator.health()
    _log.info("egress_mediator.started", extra={"health": status.value, "reason": body.get("reason", "")})
    async with server:
        await server.serve_forever()


def main() -> None:
    """Process entry point."""
    from farna.core.logging_config import configure_logging

    configure_logging()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_mediator())


if __name__ == "__main__":
    main()
