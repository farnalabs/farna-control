"""Control-plane egress broker consumer: mediated model-egress proxy.

URL: ``POST /api/v1/egress/broker/{run_id}/proxy/{credential_env}/{upstream_path:path}``

Auth: the opaque, short-lived, per-run broker token minted by
:mod:`farna.core.egress_broker` (EGRESS-01) is presented in the
``Authorization: Bearer <token>`` header, or in the ``x-api-key`` header for
providers whose SDK authenticates that way (Anthropic — OpenCode sends the
configured ``apiKey`` there). The token is verified against the run id in the
path and the ``model-egress`` audience, and against expiry; a token replayed
from another run, presented for the wrong audience or expired is denied and
recorded (EGRESS-05). On success the handler resolves the host-side provider
credential sealed inside the token and injects it on the outbound request to the provider
endpoint — the provider key never enters the job container. The upstream call
is made through the SSRF-pinned client so the destination is validated and
pinned.

Every call sent upstream leaves one ``model_call_metadata`` record (EGRESS-02):
the model and token counts the provider returned, and how the call ended. No
prompt, response or reasoning content is kept.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from farna.core.audit_coverage import audited_system, bind_audit_actor_source, bind_audit_org
from farna.core.egress_broker import (
    DENIAL_WRONG_AUDIENCE,
    DENIAL_WRONG_RUN,
    EGRESS_AUDIENCE_MODEL,
    PROVIDER_UPSTREAM_URLS,
    EgressBrokerError,
    EgressBrokerUnavailableError,
    EgressTokenClaims,
    EgressTokenDeniedError,
    default_egress_broker,
)
from farna.core.model_call_capture import ModelCallRecorder
from farna.core.ssrf import pinned_async_client
from farna.endpoint_profiles import EndpointProfileConfigurationError, permitted_networks_for_endpoint, resolve_upstream_base_url

if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/egress/broker", tags=["egress-broker"])

_X_API_KEY_HEADER = "x-api-key"
_UPSTREAM_TIMEOUT_SECONDS = 120.0
_SAFE_UPSTREAM_PATH = re.compile(r"^[A-Za-z0-9._~:/-]+$")
_SAFE_CREDENTIAL_SELECTOR = re.compile(r"^\w+$", re.ASCII)


def _extract_broker_token(authorization: str | None, x_api_key: str | None) -> str:
    """Extract the broker token from Authorization: Bearer or x-api-key.

    Anthropic SDK clients (including OpenCode's ``anthropic`` provider) send
    their configured API key in ``x-api-key``, while other providers send a
    bearer token in ``Authorization``. Both carry the same opaque broker token
    and are verified identically; the token falls back to ``x-api-key`` when
    ``Authorization`` carries no non-empty bearer token, and an absent or empty
    token returns "" so the verification path denies and records it.
    """
    if authorization:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer":
            token = credentials.strip()
            if token:
                return token
    if x_api_key:
        return x_api_key.strip()
    return ""


def _verify_broker_token(
    authorization: str | None,
    x_api_key: str | None,
    *,
    run_id: str,
) -> tuple[str, EgressTokenClaims, dict[str, str]]:
    """Verify the presented broker token and resolve host-side credentials."""
    token = _extract_broker_token(authorization, x_api_key)
    broker = default_egress_broker()
    try:
        claims = broker.verify_token(token, run_id=run_id, audience=EGRESS_AUDIENCE_MODEL)
        credentials = dict(claims.host_credentials) if claims.host_credentials_expected else {}
    except EgressTokenDeniedError as exc:
        status_code = status.HTTP_403_FORBIDDEN if exc.reason in {DENIAL_WRONG_RUN, DENIAL_WRONG_AUDIENCE} else status.HTTP_401_UNAUTHORIZED
        raise HTTPException(status_code=status_code, detail=f"{exc.error_code}: {exc.reason}") from exc
    except EgressBrokerUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{exc.error_code}: {exc}") from exc
    except EgressBrokerError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{exc.error_code}: {exc}") from exc
    return token, claims, credentials


def _validated_upstream_path(upstream_path: str) -> str:
    path = upstream_path.strip("/")
    if not path or any(part in {"", ".", ".."} for part in path.split("/")) or not _SAFE_UPSTREAM_PATH.match(path):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="egress.broker_invalid_upstream_path")
    return path


def _upstream_url_for(
    credential_name: str,
    upstream_path: str,
    query: str = "",
    *,
    endpoint_profile: Mapping[str, Any] | None = None,
) -> str:
    if not endpoint_profile and credential_name not in PROVIDER_UPSTREAM_URLS:
        raise KeyError(credential_name)
    try:
        base = resolve_upstream_base_url(credential_name, endpoint_profile, PROVIDER_UPSTREAM_URLS).rstrip("/")
    except EndpointProfileConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{exc.error_code}: {exc}") from exc
    path = _validated_upstream_path(upstream_path)
    if base.endswith("/v1"):
        if path == "v1":
            path = ""
        elif path.startswith("v1/"):
            path = path[len("v1/") :]
    url = f"{base}/{path}" if path else base
    if query:
        if "\r" in query or "\n" in query:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="egress.broker_invalid_upstream_path")
        url = f"{url}?{query}"
    return url


def _inject_provider_credential(
    incoming_headers: Mapping[str, str],
    credential_name: str,
    credential_value: str,
) -> dict[str, str]:
    """Copy forwardable request headers and inject the host-side credential."""
    forwarded = {key: value for key, value in incoming_headers.items() if key.lower() not in {"host", "content-length", "connection", "authorization", "x-farna-egress-token", "accept-encoding", _X_API_KEY_HEADER}}
    forwarded["accept-encoding"] = "identity"
    if credential_name == "ANTHROPIC_API_KEY":
        forwarded[_X_API_KEY_HEADER] = credential_value
        forwarded.setdefault("anthropic-version", "2023-06-01")
    else:
        forwarded["Authorization"] = f"Bearer {credential_value}"
    return forwarded


def _endpoint_profile_timeout(endpoint_profile: Mapping[str, Any] | None) -> float:
    """Return the timeout for the upstream call: the sealed profile's value when set."""
    if endpoint_profile and isinstance(endpoint_profile.get("timeout_seconds"), int | float):
        return float(endpoint_profile["timeout_seconds"])
    return _UPSTREAM_TIMEOUT_SECONDS


async def _send_upstream_request(
    *,
    method: str,
    upstream_url: str,
    headers: Mapping[str, str],
    body: bytes,
    request_timeout: float = _UPSTREAM_TIMEOUT_SECONDS,
    allow_networks: tuple[str, ...] | None = None,
) -> tuple[Any, Any]:
    # The pinned client applies the SSRF floor; allow_networks carries the same
    # loopback permit the endpoint-profile validator granted (None for the
    # public default provider table) so a validated self-hosted loopback
    # gateway is reachable at connect time instead of refused.
    client = await pinned_async_client(upstream_url, timeout=request_timeout, allow_networks=allow_networks)
    try:
        upstream_request = client.build_request(method, upstream_url, content=body, headers=dict(headers))
        upstream_response = await client.send(upstream_request, stream=True)
    except Exception:
        await client.aclose()
        raise
    return client, upstream_response


class _ObservedStreamingResponse(StreamingResponse):
    def __init__(self, *args: Any, on_close: Callable[[], Awaitable[None]], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._on_close()


@router.post(
    "/{run_id}/proxy/{credential_env}/{upstream_path:path}",
    include_in_schema=False,
    dependencies=[Depends(audited_system("egress_broker_model_call_proxied", "run", actor_source="unauthenticated"))],
)
async def proxy_model_egress(
    run_id: str,
    credential_env: str,
    upstream_path: str,
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias=_X_API_KEY_HEADER)] = None,
) -> StreamingResponse:
    """Mediate one model call: verify the run token and inject the selected host credential."""
    _token, claims, credentials = _verify_broker_token(authorization, x_api_key, run_id=run_id)
    bind_audit_org(request, claims.org_id)
    bind_audit_actor_source(request, "egress_broker_token")
    if not _SAFE_CREDENTIAL_SELECTOR.match(credential_env) or credential_env not in PROVIDER_UPSTREAM_URLS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="egress.broker_unsupported_credential_selector",
        )
    credential_value = credentials.get(credential_env, "")
    if not credential_value:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="egress.broker_unavailable: requested provider credential is not bound to this token",
        )
    credential_name = credential_env
    endpoint_profile = claims.endpoint_profile or None
    upstream_url = _upstream_url_for(credential_name, upstream_path, query=request.url.query, endpoint_profile=endpoint_profile)
    headers = _inject_provider_credential(request.headers, credential_name, credential_value)
    body = await request.body()
    endpoint_profile_name = str(endpoint_profile["profile"]) if endpoint_profile else None
    recorder = ModelCallRecorder(
        run_id=claims.run_id,
        org_id=claims.org_id,
        node_id=claims.node_id,
        endpoint_profile=endpoint_profile_name,
    )
    try:
        client, upstream_response = await _send_upstream_request(
            method=request.method,
            upstream_url=upstream_url,
            headers=headers,
            body=body,
            request_timeout=_endpoint_profile_timeout(endpoint_profile),
            allow_networks=permitted_networks_for_endpoint(upstream_url),
        )
    except (HTTPException, asyncio.CancelledError):
        recorder.finish(completed=False)
        raise
    except Exception as exc:
        recorder.finish(completed=False)
        _log.warning("egress_broker.upstream_failed", extra={"run_id": run_id, "upstream": upstream_url})
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="egress.broker_upstream_unavailable") from exc

    media_type = upstream_response.headers.get("content-type")
    recorder.response_started(upstream_response.status_code, media_type)
    response_headers: dict[str, str] = {}
    content_encoding = upstream_response.headers.get("content-encoding")
    if content_encoding:
        response_headers["content-encoding"] = content_encoding

    async def _stream() -> AsyncIterator[bytes]:
        async for chunk in upstream_response.aiter_raw():
            recorder.feed(chunk)
            yield chunk
        recorder.finish(completed=True)

    async def _on_close() -> None:
        recorder.finish(completed=False)
        try:
            await upstream_response.aclose()
        finally:
            await client.aclose()

    return _ObservedStreamingResponse(
        _stream(),
        status_code=upstream_response.status_code,
        media_type=media_type,
        headers=response_headers or None,
        on_close=_on_close,
    )
