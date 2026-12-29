"""SCIM 2.0 auth — Bearer token from FARNA_CONTROL_SCIM_TOKEN.

Separate from the JWT-based auth used by the main API. The SCIM token is a
shared secret configured via environment variable and overridable at runtime
through the authenticated runtime-configuration surface. A rotation is encrypted
and persisted in the deployment-wide ``system_config`` store (see
``farna.core.runtime_config.store.RuntimeConfigStore``): the SCIM request path
refreshes that durable override into the in-memory store before any token
comparison, so the effective token is resolved per request (runtime override wins
over the boot-time Settings value), a rotation takes effect immediately without
a restart across processes and survives a restart, and the old token is refused
immediately. The boot-time value still clears the minimum strength bar in the
boot guard (``farna.settings.validate_scim_boot_config``, called from the
``farna.api.main`` lifespan before the application serves requests), and a
runtime override is held to the same strength check by the admin runtime-config
route, so an enabled surface never serves a weak token.
SCIM operates on the organisation named explicitly by
FARNA_CONTROL_SCIM_DEFAULT_ORG_ID and on no other: when SCIM is enabled without
that setting the request fails closed rather than guessing (FAR-2956). The whole
surface is off unless FARNA_CONTROL_SCIM_ENABLED is set, in which case its
router is mounted.
"""

import hmac
import uuid

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.dependencies import get_db_session
from farna.api.models.problem import ProblemException, ProblemType
from farna.core.feature_flags import CommunityTier, PlanContext, resolve_plan_context
from farna.core.runtime_config.key_bridge import override_or
from farna.db.crud.organisation import get_organisation
from farna.settings import Settings, get_settings

_scim_bearer = HTTPBearer(auto_error=False)

#: The one configuration error an operator sees when SCIM is switched on but no
#: target organisation is named. Read this exact string in tests and the docs.
SCIM_TARGET_ORG_NOT_CONFIGURED = "SCIM is enabled but no target organisation is configured — set FARNA_CONTROL_SCIM_DEFAULT_ORG_ID to the organisation SCIM should provision into"


class ScimPrincipal:
    """SCIM-authenticated identity carrying the target org ID."""

    def __init__(self, organisation_id: uuid.UUID) -> None:
        self.organisation_id = organisation_id


def get_scim_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_scim_bearer),
    settings: Settings = Depends(get_settings),
) -> ScimPrincipal:
    """Validate Bearer token against FARNA_CONTROL_SCIM_TOKEN and resolve the target org."""
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing SCIM token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # The token is resolved per request so a runtime-config rotation takes
    # effect immediately without a restart. The
    # boot-time Settings value is the fallback; the runtime override wins.
    scim_token = override_or("FARNA_CONTROL_SCIM_TOKEN", settings.scim_token)
    if not scim_token:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="SCIM is not configured — set FARNA_CONTROL_SCIM_TOKEN",
        )

    # Compare as UTF-8 bytes: ``hmac.compare_digest`` raises ``TypeError`` on str
    # operands containing non-ASCII characters. The bearer credential is
    # attacker-controlled (Starlette decodes the header as latin-1), so a
    # non-ASCII token must produce a clean 401, never an uncaught 500.
    if not hmac.compare_digest(credentials.credentials.encode("utf-8"), scim_token.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid SCIM token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # FAR-2956: the target organisation is explicit or the request fails closed.
    # There is deliberately no "first org in the database" fallback — whichever
    # organisation happened to be created first was never a choice the operator
    # made, so silently provisioning into it is the foot-gun this replaces.
    default_org_id = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    if not default_org_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=SCIM_TARGET_ORG_NOT_CONFIGURED,
        )
    try:
        org_id = uuid.UUID(default_org_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="FARNA_CONTROL_SCIM_DEFAULT_ORG_ID is not a valid UUID",
        ) from None
    return ScimPrincipal(organisation_id=org_id)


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
