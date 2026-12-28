"""SCIM OAuth 2.0 token endpoint: ``POST /scim/oauth/token``.

Client credentials grant only (RFC 6749 section 4.4). It lives under ``/scim/``
so every shipped front door already routes it, the SCIM rate limiter and
failed-auth lockout cover it, and it exists only while SCIM is enabled. Errors
use the RFC 6749 section 5.2 shape, not the SCIM one.

Pre-auth by design: the client credential IS the authentication. It is exempt
from CSRF because it never reads a cookie.
"""

import logging
from datetime import UTC, datetime
from typing import Final
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import raise_session_contract_error
from farna.api.dependencies import get_db_session
from farna.auth.scim_auth import ScimPrincipal, configured_scim_org_id, get_scim_plan_context
from farna.auth.scim_oauth import (
    ACCESS_TOKEN_SCOPE,
    ACCESS_TOKEN_TTL_SECONDS,
    TokenRequestError,
    client_secret_matches,
    hash_client_secret,
    mint_access_token,
    resolve_client_credentials,
    unique_form_fields,
)
from farna.core.audit_logger import append_audit_event
from farna.db.crud.scim_oauth import get_scim_client_by_client_id
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/scim/oauth", tags=["scim"])

_FORM_MEDIA_TYPE: Final = "application/x-www-form-urlencoded"
_MAX_BODY_BYTES: Final = 8192
_MAX_FORM_FIELDS: Final = 20
_NO_STORE: Final = {"Cache-Control": "no-store", "Pragma": "no-cache"}
#: Compared against when the client id is unknown, so the unknown-client and
#: wrong-secret paths do the same work.
_ABSENT_CLIENT_HASH: Final = hash_client_secret("")

_OPENAPI_BODY: Final = {
    "requestBody": {
        "required": True,
        "content": {
            _FORM_MEDIA_TYPE: {
                "schema": {
                    "type": "object",
                    "required": ["grant_type"],
                    "properties": {
                        "grant_type": {"type": "string", "enum": ["client_credentials"]},
                        "client_id": {"type": "string"},
                        "client_secret": {"type": "string", "format": "password"},
                        "scope": {"type": "string"},
                    },
                }
            }
        },
    }
}


def _error_response(exc: TokenRequestError) -> JSONResponse:
    headers = dict(_NO_STORE)
    if exc.status_code == 401:
        headers["WWW-Authenticate"] = 'Basic realm="scim"'
    return JSONResponse(status_code=exc.status_code, content={"error": exc.error, "error_description": exc.description}, headers=headers)


async def _read_form(request: Request) -> dict[str, str]:
    """The form fields of a bounded ``application/x-www-form-urlencoded`` body."""
    media_type = request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if media_type != _FORM_MEDIA_TYPE:
        raise TokenRequestError("invalid_request", f"The request body must be {_FORM_MEDIA_TYPE}")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_BODY_BYTES:
            raise TokenRequestError("invalid_request", "The request body is too large", 413)
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=_MAX_FORM_FIELDS, errors="strict")
    except ValueError:
        raise TokenRequestError("invalid_request", "The request body is not a valid form") from None
    return unique_form_fields(pairs)


async def _parse_request(request: Request) -> tuple[str, str]:
    # RFC 6749 section 2.3.1: credentials MUST NOT be in the request URI.
    if {"client_id", "client_secret"} & set(request.query_params):
        raise TokenRequestError("invalid_request", "Client credentials must not be sent in the URL")
    fields = await _read_form(request)
    client_id, client_secret = resolve_client_credentials(request.headers.get("Authorization"), fields)
    grant_type = fields.get("grant_type")
    if not grant_type:
        raise TokenRequestError("invalid_request", "grant_type is required")
    if grant_type != "client_credentials":
        raise TokenRequestError("unsupported_grant_type", "Only the client_credentials grant is supported")
    return client_id, client_secret


async def _authenticate_and_mint(session: AsyncSession, settings: Settings, client_id: str, client_secret: str) -> str | None:
    """Verify the credential and mint a token, or audit the refusal and return ``None``."""
    org_id = configured_scim_org_id(settings)
    async with session.begin():
        await set_rls_org(session, org_id)
        client = await get_scim_client_by_client_id(session, org_id, client_id)
        secret_ok = client_secret_matches(client_secret, _ABSENT_CLIENT_HASH if client is None else client.client_secret_hash)
        if client is None:
            reason = "unknown_client"
        elif not secret_ok:
            reason = "wrong_secret"
        elif client.revoked_at is not None:
            reason = "client_revoked"
        else:
            client.last_token_issued_at = datetime.now(UTC)
            return mint_access_token(secret_key=settings.secret_key, client_id=client.client_id, organisation_id=org_id, generation=client.generation)
        await append_audit_event(
            session,
            org_id=org_id,
            event_type="scim_oauth_token_refused",
            resource_type="scim_oauth_client",
            resource_id=None if client is None else client.id,
            payload_json={"outcome": "error", "reason": reason, "client_id": client_id[:64], "channel": "scim"},
        )
    _log.warning("scim_oauth.token_refused", extra={"reason": reason})
    return None


async def _issue_token(request: Request, session: AsyncSession, settings: Settings) -> JSONResponse:
    client_id, client_secret = await _parse_request(request)
    token = await _authenticate_and_mint(session, settings, client_id, client_secret)
    if token is None:
        raise TokenRequestError("invalid_client", "Client authentication failed", 401)
    # The entitlement is checked only after the client proved itself, so an
    # anonymous caller learns nothing about the organisation's plan.
    principal = ScimPrincipal(organisation_id=configured_scim_org_id(settings))
    plan = await get_scim_plan_context(principal, settings, session)
    if not plan.feature_enabled("scim"):
        raise TokenRequestError("unauthorized_client", "scim is not available on your plan")
    return JSONResponse(
        content={"access_token": token, "token_type": "Bearer", "expires_in": ACCESS_TOKEN_TTL_SECONDS, "scope": ACCESS_TOKEN_SCOPE},
        headers=dict(_NO_STORE),
    )


@router.post("/token", openapi_extra=_OPENAPI_BODY)
async def issue_scim_access_token(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    scope: str | None = Query(None, description="Accepted and ignored: Okta appends custom scopes to the token URL"),
) -> JSONResponse:
    try:
        return await _issue_token(request, session, settings)
    except TokenRequestError as exc:
        return _error_response(exc)
    except HTTPException as exc:
        return _error_response(TokenRequestError("server_error", str(exc.detail), exc.status_code))
    except ProgrammingError:
        _log.warning("scim_oauth.token_failed_missing_table", exc_info=True)
        return _error_response(TokenRequestError("server_error", "Run database migrations to enable SCIM OAuth", 501))
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim_oauth.token")
        _log.exception("scim_oauth.token_failed")
        return _error_response(TokenRequestError("temporarily_unavailable", "Temporarily unavailable due to a database error", 503))
