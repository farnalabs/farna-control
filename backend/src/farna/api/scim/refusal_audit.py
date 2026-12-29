"""Audit refused and unknown SCIM requests, at a bounded rate.

The mutation routes record their own failed attempts (``audited()``). This ASGI
middleware covers every other refusal on ``/scim``: an unknown path, a wrong
method, an invalid request, a refused read, a throttled or unauthenticated
call. A refusal is a 4xx or a 501; other server errors are faults, not
refusals.

The audit chain must not grow as fast as a caller can send requests, so each
process writes at most a fixed number of events per window, with a much smaller
budget for callers without a valid SCIM credential. What the budget drops is
logged and counted, and the count travels on the next event written.

Recording is best effort towards the response: a failed write is logged and the
caller still gets its answer.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Final

from starlette.types import ASGIApp, Receive, Scope, Send

from farna.api.scim.errors import SCIM_ROOT_PATH, is_scim_path
from farna.api.scim.rejected_writes import _authenticated_org, _HeldErrorResponse
from farna.core.audit_coverage import AUDIT_ATTEMPT_RECORDED, audit_session
from farna.core.audit_logger import append_audit_event
from farna.core.principals import KIND_MACHINE
from farna.core.runtime_config.key_bridge import override_or
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

REFUSAL_EVENT_TYPE: Final[str] = "scim_request_refused"
#: ``(events, window seconds)`` per process.
AUTHENTICATED_BUDGET: Final[tuple[int, float]] = (20, 60.0)
ANONYMOUS_BUDGET: Final[tuple[int, float]] = (1, 300.0)
_MAX_PATH_LENGTH: Final[int] = 200
_RECORD_TIMEOUT_SECONDS: Final[float] = 5.0


class _Budget:
    """At most ``limit`` events in each window; counts what it drops."""

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self.reset()

    def reset(self) -> None:
        self._window_start: float | None = None
        self._used = 0
        self._dropped = 0

    def take(self) -> int | None:
        """``None`` when the event must be dropped, else the number dropped before it."""
        now = time.monotonic()
        if self._window_start is None or now - self._window_start >= self.window_s:
            self._window_start = now
            self._used = 0
        if self._used >= self.limit:
            self._dropped += 1
            return None
        self._used += 1
        dropped, self._dropped = self._dropped, 0
        return dropped


authenticated_budget = _Budget(*AUTHENTICATED_BUDGET)
anonymous_budget = _Budget(*ANONYMOUS_BUDGET)


def _settings(scope: Scope) -> Settings:
    overrides = scope["app"].dependency_overrides
    settings_factory: Callable[[], Settings] = overrides.get(get_settings, get_settings)
    return settings_factory()


def _target_org(settings: Settings) -> uuid.UUID | None:
    """The organisation SCIM is configured for, which owns anonymous refusals."""
    raw = override_or("FARNA_CONTROL_SCIM_DEFAULT_ORG_ID", settings.scim_default_org_id)
    try:
        return uuid.UUID(raw)
    except ValueError:
        _log.warning("scim.refusal_audit.no_target_organisation")
        return None


async def _record(scope: Scope, status_code: int) -> None:
    settings = _settings(scope)
    if not settings.scim_enabled:
        return
    # A 401 is anonymous whatever the header claimed.
    org_id = None if status_code == 401 else _authenticated_org(scope)
    authenticated = org_id is not None
    org_id = org_id or _target_org(settings)
    if org_id is None:
        return
    dropped = (authenticated_budget if authenticated else anonymous_budget).take()
    if dropped is None:
        _log.debug("scim.refusal_audit.over_budget")
        return
    payload: dict[str, object] = {
        "http_method": scope["method"],
        "path": scope["path"].replace("\x00", "")[:_MAX_PATH_LENGTH],
        "status_code": status_code,
        "outcome": "error",
        "channel": "scim",
        "authenticated": authenticated,
    }
    if authenticated:
        payload["principal_kind"] = KIND_MACHINE
    if dropped:
        payload["refusals_not_recorded"] = dropped
    # A refusal from outside the correlation middleware has no id yet.
    request_id = scope.get("state", {}).get("request_id") or str(uuid.uuid4())
    provide_session = scope["app"].dependency_overrides.get(audit_session, audit_session)
    failure: str | None = None
    try:
        async with asyncio.timeout(_RECORD_TIMEOUT_SECONDS), asynccontextmanager(provide_session)() as session, session.begin():
            await set_rls_org(session, org_id)
            await append_audit_event(
                session,
                org_id=org_id,
                event_type=REFUSAL_EVENT_TYPE,
                resource_type="scim_request",
                payload_json=payload,
                request_id=request_id,
            )
    except Exception as exc:
        # Only the type: database error text carries the statement's parameters.
        failure = type(exc).__name__
    if failure is not None:
        _log.error("scim.refusal_audit.record_failed organisation_id=%s error=%s", org_id, failure)


class ScimRefusalAuditMiddleware:
    """Pure ASGI middleware auditing SCIM refusals that no route recorded."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The OAuth token endpoint is not a SCIM resource and audits itself.
        if scope["type"] != "http" or not is_scim_path(scope["path"]) or scope["path"].startswith(f"{SCIM_ROOT_PATH}/oauth/"):
            await self.app(scope, receive, send)
            return
        # Created here so what the route writes to ``request.state`` is visible.
        state = scope.setdefault("state", {})

        async def record(status_code: int, _body: bytes) -> None:
            if (status_code < 500 or status_code == 501) and not state.get(AUDIT_ATTEMPT_RECORDED):
                await _record(scope, status_code)

        await self.app(scope, receive, _HeldErrorResponse(send, record))
