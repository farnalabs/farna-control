"""Audit refused and unknown SCIM requests.

Route mutations already record a machine event through ``audited()`` or the
in-transaction ``append_machine_audit_event``. Refusals that never reach a route
dependency — an unknown path such as ``POST /scim/v2/Bulk``, a wrong method
(405), or a request-validation failure answered before the dependency runs —
previously left no audit event at all. This middleware observes the response
and, when an authenticated SCIM request is answered with an error status and no
audit event was already recorded for it, writes one machine-attributed SCIM
error event (``scim_request_rejected``) on its own transaction.

The write is best effort towards the response: an audit failure is logged and
never replaces the provider's error. Requests without a valid SCIM bearer (401,
429 lockout) have no attributable organisation and are not recorded here.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.security.utils import get_authorization_scheme_param
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Scope

from farna.api.scim.errors import is_scim_path, scim_error_response
from farna.auth.scim_auth import get_scim_principal
from farna.core.audit_coverage import append_machine_audit_event, audit_session
from farna.core.runtime_config.store import get_runtime_config_store
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

#: The event type recorded for a refused SCIM request that produced no event
#: through the route audit path (unknown path, wrong method, pre-route 4xx).
SCIM_REFUSAL_EVENT_TYPE = "scim_request_rejected"
SCIM_REFUSAL_RESOURCE_TYPE = "scim_resource"
SCIM_REFUSAL_CHANNEL = "scim"
_RECORD_TIMEOUT_SECONDS = 5.0


def _settings_for(scope: Scope) -> Settings:
    """The effective Settings for a request (honouring a test dependency override)."""
    app = scope.get("app")
    overrides = getattr(app, "dependency_overrides", {})
    return cast(Settings, overrides.get(get_settings, get_settings)())


def _audit_session_provider(scope: Scope) -> Any:
    """The session provider for an isolated audit write, honouring overrides."""
    app = scope.get("app")
    overrides = getattr(app, "dependency_overrides", {})
    return overrides.get(audit_session, audit_session)


async def _refresh_scim_token_override(request: Request, settings: Settings) -> None:
    """Refresh the durable SCIM bearer override into this process's store.

    The durable override (used so a rotation is shared across processes and
    survives a restart) is read once per SCIM request and applied before any
    token comparison runs. Callers fail closed when this raises.
    """
    from farna.core.runtime_config.durable import hydrate_persisted_overrides

    provider = _audit_session_provider(request.scope)
    store = get_runtime_config_store()
    async with asynccontextmanager(provider)() as session, session.begin():
        await hydrate_persisted_overrides(store, session, settings)


def _authenticated_org(scope: Scope) -> uuid.UUID | None:
    """The organisation of a request bearing the valid SCIM bearer, else ``None``."""
    settings = _settings_for(scope)
    if not getattr(settings, "scim_enabled", False):
        return None
    headers = Headers(scope=scope)
    scheme, credential = get_authorization_scheme_param(headers.get("authorization"))
    if scheme.lower() != "bearer" or not credential:
        return None
    try:
        return get_scim_principal(HTTPAuthorizationCredentials(scheme=scheme, credentials=credential), settings).organisation_id
    except HTTPException:
        return None


async def _persist_refusal(request: Request, org_id: uuid.UUID, status_code: int) -> None:
    """Write one machine-attributed refusal event in its own transaction."""
    provide_session = _audit_session_provider(request.scope)
    async with asynccontextmanager(provide_session)() as session, session.begin():
        await set_rls_org(session, org_id)
        await append_machine_audit_event(
            session,
            request=request,
            organisation_id=org_id,
            event_type=SCIM_REFUSAL_EVENT_TYPE,
            resource_type=SCIM_REFUSAL_RESOURCE_TYPE,
            resource_id=None,
            channel=SCIM_REFUSAL_CHANNEL,
            outcome="error",
            extra_payload={"status": str(status_code)},
        )


async def _record_refusal(request: Request, org_id: uuid.UUID, status_code: int) -> None:
    """Record a refusal, logging any failure without altering the response."""
    try:
        await asyncio.wait_for(_persist_refusal(request, org_id, status_code), _RECORD_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "scim.refusal_audit_failed",
            extra={"path": request.url.path, "method": request.method, "status": status_code},
            exc_info=True,
        )


class ScimRefusalAuditMiddleware(BaseHTTPMiddleware):
    """Audit authenticated SCIM error responses that recorded no event."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if is_scim_path(request.url.path):
            settings = _settings_for(request.scope)
            if getattr(settings, "scim_enabled", False):
                try:
                    await _refresh_scim_token_override(request, settings)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _log.warning(
                        "scim.token_override_load_failed",
                        extra={"path": request.url.path},
                        exc_info=True,
                    )
                    return scim_error_response(503, "SCIM authentication configuration is temporarily unavailable")
        response = await call_next(request)
        if response.status_code < 400 or not is_scim_path(request.url.path):
            return response
        if getattr(request.state, "scim_audit_recorded", False) is True:
            return response
        org_id = _authenticated_org(request.scope)
        if org_id is None:
            return response
        await _record_refusal(request, org_id, response.status_code)
        return response
