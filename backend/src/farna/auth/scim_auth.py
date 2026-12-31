"""SCIM 2.0 auth — static bearer token or OAuth 2.0 access token.

Separate from the JWT-based auth used by the main API. ``/scim/v2`` accepts two
bearer credentials and nothing else: the static token below, and a short-lived
access token minted by ``POST /scim/oauth/token`` for an OAuth client
credentials client (``farna.auth.scim_oauth``, FAR-3657). The static token is a
shared secret configured via environment variable and overridable at runtime
through the authenticated runtime-configuration surface. A rotation is encrypted
and persisted in the deployment-wide ``system_config`` store (see
``farna.core.runtime_config.store.RuntimeConfigStore``): the SCIM request path
refreshes that durable override into the in-memory store before any token
comparison, so the effective token is resolved per request (runtime override wins
over the boot-time Settings value), a rotation takes effect immediately without
a restart across processes and survives a restart, and the old token is refused
immediately. The boot-time value still clears the minimum strength bar in the
boot guard
(``farna.settings.validate_scim_boot_config``, called from the
``farna.api.main`` lifespan before the application serves requests), and a
runtime override is held to the same strength check by the admin runtime-config
route, so an enabled surface never serves a weak token.
Both credentials operate on the organisation named explicitly by
FARNA_CONTROL_SCIM_DEFAULT_ORG_ID and on no other: when SCIM is enabled without
that setting the request fails closed rather than guessing (FAR-2956). The whole
surface is off unless FARNA_CONTROL_SCIM_ENABLED is set, in which case its
router is mounted.
"""

import hmac
import logging
import uuid
from typing import Final

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import raise_session_contract_error
from farna.api.dependencies import get_db_session
from farna.api.models.problem import ProblemException, ProblemType
from farna.auth.scim_oauth import (
    CLIENT_STATE_ATTRIBUTE,
    InvalidScimTokenError,
    ScimTokenClaims,
    decode_access_token,
    is_scim_access_token,
    refusal_audit_throttle,
)
from farna.core.audit_logger import append_audit_event
from farna.core.feature_flags import CommunityTier, PlanContext, resolve_plan_context
from farna.core.runtime_config.key_bridge import override_or
from farna.db.crud.organisation import get_organisation
from farna.db.crud.scim_oauth import get_scim_client_by_client_id, has_minting_authority
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

_WWW_AUTHENTICATE: Final[str] = "WWW-Authenticate"
_ACCESS_TOKEN_REJECTED_EVENT: Final[str] = "scim_oauth.access_token_rejected"

_scim_bearer = HTTPBearer(auto_error=False)

_MSG_INVALID_ACCESS_TOKEN = "Invalid or expired SCIM access token"

#: The one configuration error an operator sees when SCIM is switched on but no
#: target organisation is named. Read this exact string in tests and the docs.
SCIM_TARGET_ORG_NOT_CONFIGURED = "SCIM is enabled but no target organisation is configured — set FARNA_CONTROL_SCIM_DEFAULT_ORG_ID to the organisation SCIM should provision into"


class ScimPrincipal:
    """SCIM-authenticated identity carrying the target org ID."""

    def __init__(self, organisation_id: uuid.UUID) -> None:
        self.organisation_id = organisation_id


def configured_scim_org_id(settings: Settings) -> uuid.UUID:
    """The one organisation SCIM serves, or fail closed.

    FAR-2956: the target organisation is explicit. There is deliberately no
    "first org in the database" fallback — whichever organisation happened to be
    created first was never a choice the operator made, so silently provisioning
    into it is the foot-gun this replaces.
    """
    default_org_id = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    if not default_org_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=SCIM_TARGET_ORG_NOT_CONFIGURED,
        )
    try:
        return uuid.UUID(default_org_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="FARNA_CONTROL_SCIM_DEFAULT_ORG_ID is not a valid UUID",
        ) from None


def matches_static_token(presented: str, scim_token: str) -> bool:
    """Constant-time comparison against the static token (never true when unset).

    Compare as UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on str
    operands containing non-ASCII characters. The bearer credential is
    attacker-controlled (Starlette decodes the header as latin-1), so a
    non-ASCII token must produce a clean 401, never an uncaught 500.
    """
    return bool(scim_token) and hmac.compare_digest(presented.encode("utf-8"), scim_token.encode("utf-8"))


def _refused_access_token() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_MSG_INVALID_ACCESS_TOKEN,
        headers={_WWW_AUTHENTICATE: 'Bearer error="invalid_token"'},
    )


async def check_client(session: AsyncSession, claims: ScimTokenClaims, org_id: uuid.UUID) -> tuple[str | None, uuid.UUID | None]:
    """``(why the token's client no longer backs it, or None; the client's row id)``.

    Runs inside the caller's transaction: the client row is re-read on every
    request, which is what makes revoke and rotate take effect immediately.
    """
    await set_rls_org(session, org_id)
    client = await get_scim_client_by_client_id(session, org_id, claims.client_id)
    if client is None:
        reason = "unknown_client"
    elif client.revoked_at is not None:
        reason = "client_revoked"
    elif client.generation != claims.generation:
        reason = "secret_rotated"
    elif not await has_minting_authority(session, org_id, client.account_id):
        reason = "creator_not_authorised"
    else:
        reason = None
    return reason, None if client is None else client.id


async def _client_refusal_reason(session: AsyncSession, claims: ScimTokenClaims, org_id: uuid.UUID) -> str | None:
    """:func:`check_client`, auditing a refusal."""
    reason, client_row_id = await check_client(session, claims, org_id)
    if reason is None:
        return None
    if not refusal_audit_throttle.allow(f"access:{reason}", claims.client_id):
        return reason
    await append_audit_event(
        session,
        org_id=org_id,
        event_type="scim_oauth_access_refused",
        resource_type="scim_oauth_client",
        resource_id=client_row_id,
        payload_json={"outcome": "error", "reason": reason, "client_id": claims.client_id[:64], "channel": "scim"},
    )
    return reason


async def get_scim_oauth_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_scim_bearer),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> ScimPrincipal | None:
    """Resolve an OAuth access token; ``None`` when the bearer is not one."""
    if credentials is None or not is_scim_access_token(credentials.credentials):
        return None
    if matches_static_token(credentials.credentials, override_or("FARNA_CONTROL_SCIM_TOKEN", settings.scim_token)):
        return None
    try:
        claims = decode_access_token(credentials.credentials, settings.secret_key)
    except InvalidScimTokenError as exc:
        _log.warning(_ACCESS_TOKEN_REJECTED_EVENT, extra={"reason": str(exc)})
        raise _refused_access_token() from None
    org_id = configured_scim_org_id(settings)
    if claims.organisation_id != org_id:
        _log.warning(_ACCESS_TOKEN_REJECTED_EVENT, extra={"reason": "organisation_is_not_the_scim_target"})
        raise _refused_access_token()
    try:
        async with session.begin():
            reason = await _client_refusal_reason(session, claims, org_id)
    except ProgrammingError:
        _log.warning("scim_oauth.client_check_failed_missing_table", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This feature is not available. Run database migrations to enable it.",
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "scim_oauth.client_check")
        _log.exception("scim_oauth.client_check_failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SCIM authentication is temporarily unavailable due to a database error",
        ) from None
    if reason is not None:
        _log.warning(_ACCESS_TOKEN_REJECTED_EVENT, extra={"reason": reason})
        raise _refused_access_token()
    setattr(request.state, CLIENT_STATE_ATTRIBUTE, claims.client_id)
    return ScimPrincipal(organisation_id=org_id)


def get_scim_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_scim_bearer),
    settings: Settings = Depends(get_settings),
    oauth_principal: ScimPrincipal | None = Depends(get_scim_oauth_principal),
) -> ScimPrincipal:
    """Authenticate a ``/scim/v2`` bearer and resolve the target org.

    ``oauth_principal`` is the already-verified OAuth case; otherwise the bearer
    must be the static ``FARNA_CONTROL_SCIM_TOKEN``. The type check (rather than
    ``is not None``) keeps a direct two-argument call on the static path.
    """
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing SCIM token",
            headers={_WWW_AUTHENTICATE: "Bearer"},
        )

    if isinstance(oauth_principal, ScimPrincipal):
        return oauth_principal

    # The token is resolved per request so a runtime-config rotation takes
    # effect immediately without a restart. The
    # boot-time Settings value is the fallback; the runtime override wins.
    scim_token = override_or("FARNA_CONTROL_SCIM_TOKEN", settings.scim_token)
    if not scim_token:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            # No setting name: this is reachable without any credential.
            detail="SCIM is not configured",
        )

    if not matches_static_token(credentials.credentials, scim_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid SCIM token",
            headers={_WWW_AUTHENTICATE: "Bearer"},
        )

    return ScimPrincipal(organisation_id=configured_scim_org_id(settings))


async def get_scim_plan_context(
    principal: ScimPrincipal = Depends(get_scim_principal),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> PlanContext:
    """Resolve feature access for a SCIM principal without requiring a user JWT."""
    try:
        async with session.begin():
            org = await get_organisation(session, principal.organisation_id)
    except ProgrammingError:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This feature is not available. Run database migrations to enable it.",
        ) from None
    except (TypeError, AttributeError):
        return CommunityTier()

    try:
        return await resolve_plan_context(settings, session, org=org)
    except (TypeError, AttributeError):
        return CommunityTier()


async def require_scim_feature(  # NOSONAR S7503 - FastAPI dependency coroutine seam
    ctx: PlanContext = Depends(get_scim_plan_context),
) -> None:
    """Require the SCIM feature using the SCIM principal's organisation plan."""
    if not ctx.feature_enabled("scim"):
        raise ProblemException(
            ProblemType.FEATURE_REQUIRED,
            detail="scim is not available on your plan",
            instance="scim",
        )
