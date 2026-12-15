"""Control-plane egress broker consumer: mediated model-egress proxy.

URL: ``POST /api/v1/egress/broker/{run_id}/proxy/{upstream_path:path}``

Auth: the ``Authorization: Bearer <token>`` header carries the opaque,
short-lived, per-run broker token minted by :mod:`farna.core.egress_broker`
(EGRESS-01). The token is verified against the run id in the path and the
``model-egress`` audience, and against expiry; a token replayed from another
run, presented for the wrong audience or expired is denied and recorded
(EGRESS-05). On success the handler resolves the host-side provider credential
sealed inside the token and injects it on the outbound request to the provider
endpoint — the provider key never enters the job container. The upstream call
is made through the SSRF-pinned client so the destination is validated and
pinned.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from farna.core.audit_coverage import audited_system, bind_audit_actor_source, bind_audit_org
from farna.core.egress_broker import (
    DENIAL_WRONG_AUDIENCE,
    DENIAL_WRONG_RUN,
    EGRESS_AUDIENCE_MODEL,
    EgressBrokerError,
    EgressBrokerUnavailableError,
    EgressTokenClaims,
    EgressTokenDeniedError,
    default_egress_broker,
    select_provider_credential,
)
from farna.core.ssrf import pinned_async_client

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/egress/broker", tags=["egress-broker"])

_UPSTREAM_TIMEOUT_SECONDS = 120.0
_SAFE_UPSTREAM_PATH = re.compile(r"^[A-Za-z0-9._~/-]+$")

#: Default direct-provider endpoints keyed by the bound credential env name.
#: Endpoint profile bindings (direct provider vs external gateway) are the
#: separate EGRESS-03 deliverable; this default keeps the mediated path usable
#: without one.
_PROVIDER_UPSTREAM_URLS: dict[str, str] = {
    "OPENCODE_API_KEY": "https://opencode.ai/zen/go/v1",
    "FARNA_CONTROL_OPENCODE_API_KEY": "https://opencode.ai/zen/go/v1",
    "OPENAI_API_KEY": "https://api.openai.com/v1",
    "ANTHROPIC_API_KEY": "https://api.anthropic.com/v1",
    "GEMINI_API_KEY": "https://generativelanguage.googleapis.com/v1beta",
    "GOOGLE_API_KEY": "https://generativelanguage.googleapis.com/v1beta",
    "OPENROUTER_API_KEY": "https://openrouter.ai/api/v1",
    "DEEPSEEK_API_KEY": "https://api.deepseek.com/v1",
    "GROQ_API_KEY": "https://api.groq.com/openai/v1",
    "MISTRAL_API_KEY": "https://api.mistral.ai/v1",
    "TOGETHER_API_KEY": "https://api.together.xyz/v1",
    "FIREWORKS_API_KEY": "https://api.fireworks.ai/inference/v1",
    "XAI_API_KEY": "https://api.x.ai/v1",
    "GROK_API_KEY": "https://api.x.ai/v1",
    "PERPLEXITY_API_KEY": "https://api.perplexity.ai",
}
_DEFAULT_UPSTREAM_URL = "https://opencode.ai/zen/go/v1"


def _extract_bearer_token(authorization: str | None) -> str:
    """Extract the bearer token, returning "" so an empty token is denied + recorded."""
    if not authorization:
        return ""
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return credentials.strip()


def _verify_broker_token(
    authorization: str | None,
    *,
    run_id: str,
) -> tuple[str, EgressTokenClaims, dict[str, str]]:
    """Verify the presented broker token and resolve host-side credentials."""
    token = _extract_bearer_token(authorization)
    broker = default_egress_broker()
    try:
        claims = broker.verify_token(token, run_id=run_id, audience=EGRESS_AUDIENCE_MODEL)
        credentials = broker.resolve_host_credentials(token, run_id=run_id, audience=EGRESS_AUDIENCE_MODEL)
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


def _upstream_url_for(credential_name: str, upstream_path: str) -> str:
    base = _PROVIDER_UPSTREAM_URLS.get(credential_name, _DEFAULT_UPSTREAM_URL).rstrip("/")
    path = _validated_upstream_path(upstream_path)
    if base.endswith("/v1"):
        if path == "v1":
            path = ""
        elif path.startswith("v1/"):
            path = path[len("v1/") :]
    return f"{base}/{path}" if path else base


def _inject_provider_credential(
    incoming_headers: Mapping[str, str],
    credential_name: str,
    credential_value: str,
) -> dict[str, str]:
    """Copy forwardable request headers and inject the host-side credential."""
    forwarded = {key: value for key, value in incoming_headers.items() if key.lower() not in {"host", "content-length", "connection", "authorization", "x-farna-egress-token"}}
    if credential_name == "ANTHROPIC_API_KEY":
        forwarded["x-api-key"] = credential_value
        forwarded.setdefault("anthropic-version", "2023-06-01")
    else:
        forwarded["Authorization"] = f"Bearer {credential_value}"
    return forwarded


async def _send_upstream_request(
    *,
    method: str,
    upstream_url: str,
    headers: Mapping[str, str],
    body: bytes,
) -> tuple[Any, Any]:
    client = await pinned_async_client(upstream_url, timeout=_UPSTREAM_TIMEOUT_SECONDS)
    try:
        upstream_request = client.build_request(method, upstream_url, content=body, headers=dict(headers))
        upstream_response = await client.send(upstream_request, stream=True)
    except Exception:
        await client.aclose()
        raise
    return client, upstream_response


@router.post(
    "/{run_id}/proxy/{upstream_path:path}",
    include_in_schema=False,
    dependencies=[Depends(audited_system("egress_broker_model_call_proxied", "run", actor_source="unauthenticated"))],
)
async def proxy_model_egress(
    run_id: str,
    upstream_path: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> StreamingResponse:
    """Mediate one model call: verify the run token and inject the host credential."""
    _token, claims, credentials = _verify_broker_token(authorization, run_id=run_id)
    bind_audit_org(request, claims.org_id)
    bind_audit_actor_source(request, "egress_broker_token")
    selected = select_provider_credential(credentials)
    if selected is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="egress.broker_unavailable: no host-side provider credential bound to token",
        )
    credential_name, credential_value = selected
    upstream_url = _upstream_url_for(credential_name, upstream_path)
    headers = _inject_provider_credential(request.headers, credential_name, credential_value)
    body = await request.body()
    try:
        client, upstream_response = await _send_upstream_request(
            method=request.method,
            upstream_url=upstream_url,
            headers=headers,
            body=body,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _log.warning("egress_broker.upstream_failed", extra={"run_id": run_id, "upstream": upstream_url})
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="egress.broker_upstream_unavailable") from exc

    media_type = upstream_response.headers.get("content-type")

    async def _stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream_response.aiter_raw():
                yield chunk
        finally:
            await upstream_response.aclose()
            await client.aclose()

    return StreamingResponse(_stream(), status_code=upstream_response.status_code, media_type=media_type)
