"""SSRF-pinned ``httpx2`` async transport for optional SDKs (ADR 066 D16).

The optional vendor SDK ships on ``httpx2`` (and ``httpcore2``) rather than the
``httpx`` stack the rest of the backend pins. It accepts a ``transport=``
object, so this module builds one pinned to the validated address set in the
same shape as :mod:`farna.core.ssrf`:

* the URL is validated and resolved through the shared SSRF helpers, so
  private, link-local, cloud-metadata and non-https targets fail closed;
* every built transport records the shared egress metric with the
  ``typed_judge`` connector label;
* the pinned network backend only connects to addresses that were validated
  up front and refuses any other host (for example a redirect hop) with
  :class:`farna.core.ssrf.UnpinnedHostError`;
* the full validated IP set is pinned and tried round-robin, failing over on
  connection errors while keeping the origin hostname for TLS SNI and
  certificate verification;
* after every completed request the transport proves the pin backend was
  consulted, raising :class:`farna.core.ssrf.PinDroppedError` and logging
  ``ssrf.pin_dropped`` if a future ``httpx2`` upgrade stops routing the
  private ``_pool._network_backend`` seam (the versions are constrained in
  ``backend/pyproject.toml``);
* the async builder awaits the shared async SSRF resolver, so DNS resolution
  never blocks the caller's event loop.

``httpx2`` / ``httpcore2`` are imported lazily inside the builder so this
module is import-safe on a default install without the optional extra.
"""

from __future__ import annotations

import importlib
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from farna.core import egress_metrics, ssrf

_log = logging.getLogger(__name__)

_UNPINNED_HOST_MESSAGE = "SSRF: refusing to connect to unpinned host {host!r}. The pinned transport only connects to addresses it validated up front; a redirect or secondary request must be re-validated before it can be reached."


def _load_httpx2_modules() -> tuple[Any, Any]:
    """Import the optional ``httpx2`` / ``httpcore2`` modules lazily."""
    return importlib.import_module("httpx2"), importlib.import_module("httpcore2")


def _validate_https_url(base_url: str) -> None:
    """Require the strict syntax floor plus an https scheme."""
    scheme, _host = ssrf.validate_outbound_url_syntax(base_url)
    if scheme != "https":
        raise ValueError("Judge backend base URL must use https://")


def _build_pinned_backend_class(httpcore2: Any, connector_type: str) -> type:
    """Build the httpcore2 async backend class pinned to validated addresses."""

    class PinnedHttpcore2NetworkBackend(httpcore2.AnyIOBackend):  # type: ignore[misc]
        def __init__(self, pinned_hosts: Mapping[str, Sequence[str]]) -> None:
            super().__init__()
            self._pinned_hosts: dict[str, tuple[str, ...]] = {ssrf._normalize_host(host): tuple(ips) for host, ips in pinned_hosts.items()}
            self._cursor: dict[str, int] = {}
            self._connector_type = connector_type
            self._resolved_at: dict[str, float] = {host: time.time() for host in self._pinned_hosts}
            self.connect_calls = 0

        async def _connect_to_ip(
            self,
            ip: str,
            port: int,
            *,
            timeout: float | None = None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None = None,
            socket_options: Iterable[Any] | None = None,
        ) -> Any:
            """Connect to one pinned address (the seam tests patch for failover)."""
            return await super().connect_tcp(
                ip,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        async def _try_set(
            self,
            host_key: str,
            ips: tuple[str, ...],
            port: int,
            *,
            timeout: float | None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None,
            socket_options: Iterable[Any] | None,
        ) -> Any:
            """Try every pinned address round-robin from the cursor."""
            last_exc: Exception | None = None
            start = self._cursor.get(host_key, 0)
            for offset in range(len(ips)):
                idx = (start + offset) % len(ips)
                try:
                    stream = await self._connect_to_ip(
                        ips[idx],
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except (httpcore2.NetworkError, httpcore2.TimeoutException) as exc:
                    last_exc = exc
                    self._cursor[host_key] = idx + 1
                    continue
                self._cursor[host_key] = idx + 1
                self._resolved_at[host_key] = time.time()
                self.connect_calls += 1
                return stream
            if last_exc is None:
                raise RuntimeError("ssrf_httpx2: round-robin failover exhausted with no recorded exception")
            raise last_exc

        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,  # noqa: ASYNC109 - httpcore2 async connect_tcp() contract
            local_address: str | None = None,
            socket_options: Iterable[Any] | None = None,
        ) -> Any:
            key = ssrf._normalize_host(host)
            ips = self._pinned_hosts.get(key)
            if ips is None:
                _log.warning(
                    "ssrf.reject_unpinned_host",
                    extra={"host": host, "connector_type": self._connector_type},
                )
                egress_metrics.record_rejected(self._connector_type, host, egress_metrics.REASON_UNPINNED)
                raise ssrf.UnpinnedHostError(_UNPINNED_HOST_MESSAGE.format(host=host))
            return await self._try_set(
                key,
                ips,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

    return PinnedHttpcore2NetworkBackend


def _build_pinned_transport_class(httpx2: Any) -> type:
    """Build the ``httpx2`` async transport that proves its pin stayed live.

    Mirrors ``ssrf.PinnedAsyncHTTPTransport``: the transport installs the pin
    backend on the pool's PRIVATE ``_network_backend`` seam, then checks after
    every completed request that the pinned backend's ``connect_tcp`` was
    actually consulted. A future ``httpx2``/``httpcore2`` release that stops
    routing that attribute would silently drop the DNS-rebinding pin; the
    loudness guard turns that into a ``PinDroppedError`` instead.
    """

    class PinnedHttpx2AsyncTransport(httpx2.AsyncHTTPTransport):  # type: ignore[misc]
        def __init__(self, pin_backend: Any) -> None:
            super().__init__(verify=True, trust_env=False, http2=False)
            self._pin_backend = pin_backend
            self._pin_proven = False
            self._pool._network_backend = pin_backend

        def _enforce_pin_live(self) -> None:
            """Raise if a completed request did not use the pinned backend."""
            if self._pin_proven:
                return
            if self._pin_backend.connect_calls == 0:
                self._pin_proven = True  # only honk once
                _log.critical(
                    "ssrf.pin_dropped",
                    extra={"hosts": ",".join(sorted(self._pin_backend._pinned_hosts))},
                )
                raise ssrf.PinDroppedError(
                    "SSRF: the pinned transport's network backend was never consulted for the "
                    "connection — httpx2 likely stopped routing the private `_pool._network_backend` "
                    "attribute, and the DNS-rebinding pin has been silently dropped. Constrain httpx2 "
                    "and httpcore2 to the known-good range documented in backend/pyproject.toml."
                )
            self._pin_proven = True

        async def handle_async_request(self, request: Any) -> Any:
            # Check only after a COMPLETED request, so a genuine connect/DNS
            # error propagates as itself and is never masked by the guard.
            response = await super().handle_async_request(request)
            self._enforce_pin_live()
            return response

    return PinnedHttpx2AsyncTransport


def _build_transport_from_target(target: Any, connector_type: str) -> Any:
    """Build the pinned transport from an already-resolved validated target."""
    httpx2, httpcore2 = _load_httpx2_modules()
    backend_class = _build_pinned_backend_class(httpcore2, connector_type)
    pin_backend = backend_class({target.host: target.ips})
    transport_class = _build_pinned_transport_class(httpx2)
    transport = transport_class(pin_backend)
    egress_metrics.record_pinned(connector_type, target.host)
    return transport


async def build_pinned_httpx2_transport_async(
    base_url: str,
    *,
    connector_type: str = egress_metrics.TYPED_JUDGE_CONNECTOR_TYPE,
) -> Any:
    """Build an ``httpx2`` async transport pinned to ``base_url``'s validated IPs.

    Awaits the shared async resolver so DNS never blocks the caller's event
    loop. Raises ``ValueError`` (fail-closed) for an https-only, syntax,
    private, link-local, cloud-metadata or resolution failure, recording the
    rejection through the shared egress metrics. A successful build records one
    pinned transport for the connector label.
    """
    try:
        _validate_https_url(base_url)
        target = await ssrf.resolve_pinned_ip(base_url)
    except ValueError as exc:
        egress_metrics.record_rejected(
            connector_type,
            ssrf._eh_label_host(base_url),
            ssrf._classify_reject_reason(exc, base_url),
        )
        raise
    return _build_transport_from_target(target, connector_type)


__all__ = ["build_pinned_httpx2_transport_async"]
