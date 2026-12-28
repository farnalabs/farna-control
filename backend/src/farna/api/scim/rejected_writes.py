"""Record every rejected SCIM write so an administrator can see it.

SCIM is push only. When a ``POST``/``PUT``/``PATCH``/``DELETE`` on a User or a
Group is answered with an error, the provider may never send that change again
(observed: a member removal lost this way left the person in the team). This
ASGI middleware sits outside the whole SCIM surface, including its rate limiter,
and writes the failure in its own transaction, after the request's transaction
has rolled back and before the error is sent to the provider.

Only requests carrying the valid SCIM bearer token are recorded. The token and
the raw request body are never stored. Recording is best effort towards the
response: if it fails, the provider still gets its error and the failure is
logged with the target, so it is never silent.

Not covered, because Farna Control never sees them or never answers them: a
change the provider fails to send at all, a request that never reaches the
application (proxy errors, outages) and a connection dropped before a response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any, Final

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.security.utils import get_authorization_scheme_param
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from farna.auth.scim_auth import get_scim_principal
from farna.core.audit_coverage import audit_session
from farna.db.crud.notifications import create_notification
from farna.db.crud.scim_rejected_write import RejectedWrite, record_rejected_write
from farna.db.models.scim_rejected_write import (
    DETAIL_MAX_LENGTH,
    IDENTIFIER_MAX_LENGTH,
    RESOURCE_KEY_MAX_LENGTH,
    SCIM_TYPE_MAX_LENGTH,
    USER_NAME_MAX_LENGTH,
)
from farna.db.rls import set_rls_org
from farna.scim.schema import SCIM_PATH_PREFIX
from farna.settings import get_settings

_log = logging.getLogger(__name__)

#: Largest request body inspected for identifiers, and error body read back.
MAX_INSPECTED_BYTES: Final[int] = 64 * 1024
_RECORD_TIMEOUT_SECONDS: Final[float] = 5.0
_WRITE_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_RESOURCE_TYPES: Final[dict[str, str]] = {"users": "User", "groups": "Group"}
_SERVER_ERROR_DETAIL: Final[str] = "Farna Control failed to process the request"
NOTIFICATION_CATEGORY: Final[str] = "scim.write_rejected"
NOTIFICATION_ACTION_URL: Final[str] = "/admin/users#scim-sync"


def _target(path: str) -> tuple[str, str | None] | None:
    """``(resource type, id segment or None)`` for a User or Group path, else ``None``."""
    if not path.startswith(f"{SCIM_PATH_PREFIX}/"):
        return None
    segments = path[len(SCIM_PATH_PREFIX) + 1 :].rstrip("/").split("/")
    resource_type = _RESOURCE_TYPES.get(segments[0].lower())
    if resource_type is None:
        return None
    return resource_type, segments[1] if len(segments) > 1 else None


def _authenticated_org(scope: Scope) -> uuid.UUID | None:
    """The organisation of a request bearing the valid SCIM token, else ``None``.

    Uses the routes' own authentication so the two cannot disagree.
    """
    overrides = scope["app"].dependency_overrides
    settings = overrides.get(get_settings, get_settings)()
    if not settings.scim_enabled:
        return None
    scheme, credential = get_authorization_scheme_param(Headers(scope=scope).get("authorization"))
    if scheme.lower() != "bearer" or not credential:
        return None
    try:
        return get_scim_principal(HTTPAuthorizationCredentials(scheme=scheme, credentials=credential), settings).organisation_id
    except HTTPException:
        return None


def _json_object(raw: bytes) -> dict[str, Any]:
    """The top-level JSON object in *raw* with lower-cased keys, or empty."""
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        _log.debug("scim.rejected_write.body_not_json")
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key).lower(): value for key, value in parsed.items()}


def _text(value: object, limit: int) -> str | None:
    """A trimmed, NUL-free, length-bounded string, or ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\x00", "").strip()[:limit]
    return cleaned.encode("utf-8", "replace").decode("utf-8") or None


def _resource_key(segment: str | None, user_name: str | None, external_id: str | None, display_name: str | None) -> str:
    """The coalescing key: the addressed id, else the identity a create named."""
    if segment is not None:
        key = f"id:{segment.lower()}"
    elif user_name:
        key = f"userName:{user_name.lower()}"
    elif external_id:
        key = f"externalId:{external_id}"
    elif display_name:
        key = f"displayName:{display_name.lower()}"
    else:
        key = "unidentified"
    return key[:RESOURCE_KEY_MAX_LENGTH]


def _parse_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def build_rejected_write(method: str, path: str, request_body: bytes, status_code: int, response_body: bytes) -> RejectedWrite | None:
    """Reduce a failed request to the few safe fields that are stored."""
    target = _target(path)
    if target is None:
        return None
    resource_type, raw_segment = target
    segment = _text(raw_segment, IDENTIFIER_MAX_LENGTH)
    payload = _json_object(request_body)
    error = _json_object(response_body)
    user_name = _text(payload.get("username"), USER_NAME_MAX_LENGTH) if resource_type == "User" else None
    external_id = _text(payload.get("externalid"), IDENTIFIER_MAX_LENGTH)
    display_name = _text(payload.get("displayname"), IDENTIFIER_MAX_LENGTH)
    detail = _SERVER_ERROR_DETAIL if status_code >= 500 else _text(error.get("detail"), DETAIL_MAX_LENGTH)
    return RejectedWrite(
        resource_type=resource_type,
        resource_key=_resource_key(segment, user_name, external_id, display_name),
        resource_id=_parse_uuid(segment),
        user_name=user_name,
        external_id=external_id,
        display_name=display_name,
        method=method,
        status_code=status_code,
        scim_type=_text(error.get("scimtype"), SCIM_TYPE_MAX_LENGTH),
        detail=detail or "The request was rejected",
    )


async def _persist(scope: Scope, org_id: uuid.UUID, write: RejectedWrite) -> None:
    """Write the row, and notify administrators, in a transaction of their own."""
    provide_session = scope["app"].dependency_overrides.get(audit_session, audit_session)
    async with asynccontextmanager(provide_session)() as session, session.begin():
        await set_rls_org(session, org_id)
        if not await record_rejected_write(session, org_id, write):
            return
        label = write.user_name or write.display_name or str(write.resource_id or write.external_id or "unknown")
        await create_notification(
            session,
            org_id=org_id,
            scope="admin",
            level="warning",
            category=NOTIFICATION_CATEGORY,
            title=f"A {write.resource_type.lower()} change from your identity provider was rejected",
            body=f"{write.resource_type} {label}: {write.method} failed with status {write.status_code}. Membership may be wrong; check it against your identity provider.",
            action_url=NOTIFICATION_ACTION_URL,
            dismiss_strategy="org_admin",
            dismissible_at_scope=True,
        )


async def _record(scope: Scope, org_id: uuid.UUID, request_body: bytes, status_code: int, response_body: bytes) -> None:
    write = build_rejected_write(scope["method"], scope["path"], request_body, status_code, response_body)
    if write is None:
        return
    context = {
        "organisation_id": str(org_id),
        "resource_type": write.resource_type,
        "resource_key": write.resource_key,
        "method": write.method,
        "status_code": write.status_code,
        "scim_type": write.scim_type,
    }
    _log.warning("scim.write_rejected", extra=context)
    try:
        await asyncio.wait_for(_persist(scope, org_id, write), _RECORD_TIMEOUT_SECONDS)
    except Exception:
        # The provider must still get its own answer; the log line above and
        # this one keep the lost record visible.
        _log.exception("scim.rejected_write.record_failed %s", json.dumps(context))


async def _buffer_body(receive: Receive) -> tuple[bytes, Receive]:
    """Read up to the inspection bound and return a ``receive`` that replays it."""
    messages: list[Message] = []
    body = bytearray()
    while len(body) <= MAX_INSPECTED_BYTES:
        message = await receive()
        messages.append(message)
        body.extend(message.get("body", b""))
        if message["type"] != "http.request" or not message.get("more_body", False):
            break

    async def replay() -> Message:
        if messages:
            return messages.pop(0)
        return await receive()

    return bytes(body) if len(body) <= MAX_INSPECTED_BYTES else b"", replay


class ScimRejectedWriteMiddleware:
    """Pure ASGI middleware recording failed SCIM User and Group writes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _WRITE_METHODS or _target(scope["path"]) is None:
            await self.app(scope, receive, send)
            return
        org_id = _authenticated_org(scope)
        if org_id is None:
            await self.app(scope, receive, send)
            return
        request_body, replay = await _buffer_body(receive)
        held: list[Message] = []
        response_body = bytearray()
        status_code = 0

        async def capture(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            if status_code < 400:
                await send(message)
                return
            held.append(message)
            if message["type"] != "http.response.body":
                return
            response_body.extend(message.get("body", b"")[:MAX_INSPECTED_BYTES])
            if message.get("more_body", False):
                return
            await _record(scope, org_id, request_body, status_code, bytes(response_body))
            for pending in held:
                await send(pending)

        try:
            await self.app(scope, replay, capture)
        except Exception:
            # No response was produced; the server will answer 500.
            if status_code == 0:
                await _record(scope, org_id, request_body, 500, b"")
            raise
