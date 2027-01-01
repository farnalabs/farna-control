"""Record every rejected SCIM write so an administrator can see it.

SCIM is push only. When a ``POST``/``PUT``/``PATCH``/``DELETE`` on a User or a
Group is answered with an error, the provider may never send that change again
(observed: a member removal lost this way left the person in the team). This
ASGI middleware sits outside the SCIM routes and the SCIM rate limiter, and
writes the failure in its own transaction, after the request's transaction has
rolled back and before the error is sent to the provider.

Refusals that are not about one resource (throttling, the feature not licensed)
become one organisation-wide warning. After it is written, further ones are only
logged for a minute per process, so a throttled first sync neither floods the
list nor costs a transaction per request. Every other error, including 501 and
503, is about the resource addressed and is recorded against it.

Only authenticated requests are recorded: the static SCIM token, or an OAuth
access token whose client is live. Where the route did not get as far as
accepting the token (a body that is not JSON, or a failure during the client
check) the recorder checks the client itself, so a revoked or rotated token
writes nothing. A throttled request never reaches the route, and there a
correctly signed, unexpired access token for the SCIM organisation is enough.
The OAuth token endpoint is not a resource write and is never recorded.
The token and the raw request body are never stored, and neither identifiers from the body nor
database error text are logged. Recording is best effort towards the response:
if it fails, the provider still gets its error and the failure is logged.

NOT recorded, so an empty list is not proof that the directory is in step:

* a change the provider never sends;
* a request that never reaches the application (proxy errors, outages);
* a refusal by middleware outside this one (for example during shutdown, a
  request timeout or an upload size limit);
* a client that disconnects before a response is produced;
* any failure while the database is unreachable, or a write of the record that
  takes longer than five seconds;
* a failed write by an OAuth client that the route had not accepted when the
  recorder cannot check the client either (it fails closed);
* requests refused before authentication succeeds, which includes a missing or
  invalid ``FARNA_CONTROL_SCIM_DEFAULT_ORG_ID``;
* throttled or unlicensed requests within a minute of the last recorded one.
  They are logged, and the warning already raised stands for them, unless an
  administrator acknowledged it in that minute.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Final

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from farna.auth.scim_auth import check_client, configured_scim_org_id, get_scim_principal
from farna.auth.scim_oauth import CLIENT_STATE_ATTRIBUTE, InvalidScimTokenError, ScimTokenClaims, decode_access_token, is_scim_access_token
from farna.core.audit_coverage import audit_session
from farna.db.crud.notifications import create_notification, has_undismissed_notification
from farna.db.crud.scim_rejected_write import (
    REFUSED_KEY,
    SURFACE_METHOD,
    SURFACE_RESOURCE_TYPE,
    THROTTLED_KEY,
    UNIDENTIFIED_PREFIX,
    RejectedWrite,
    record_rejected_write,
)
from farna.db.models.scim_rejected_write import (
    DETAIL_MAX_LENGTH,
    IDENTIFIER_MAX_LENGTH,
    RESOURCE_KEY_MAX_LENGTH,
    SCIM_TYPE_MAX_LENGTH,
    USER_NAME_MAX_LENGTH,
)
from farna.db.rls import set_rls_org
from farna.scim.schema import SCIM_PATH_PREFIX
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

#: Largest request body parsed for identifiers. A group with tens of thousands
#: of members fits; the routes read the whole body into memory anyway.
MAX_INSPECTED_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_ERROR_BYTES: Final[int] = 64 * 1024
#: Least time between two writes of the same organisation-wide warning.
SURFACE_WRITE_INTERVAL_SECONDS: Final[float] = 60.0
_RECORD_TIMEOUT_SECONDS: Final[float] = 5.0
_WRITE_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_RESOURCE_TYPES: Final[dict[str, str]] = {"users": "User", "groups": "Group"}
_SERVER_ERROR_DETAIL: Final[str] = "Farna Control failed to process the request"
_NEEDS_ROUTE_PROOF: Final[str] = "scim_rejected_needs_proof"
NOTIFICATION_CATEGORY: Final[str] = "scim.write_rejected"
NOTIFICATION_ACTION_URL: Final[str] = "/admin/users#scim-sync"
_THROTTLED_DETAIL: Final[str] = "Requests from your identity provider were throttled, so some changes may not have been applied. Check all memberships against your identity provider."
_REFUSED_DETAIL: Final[str] = "Farna Control refused changes from your identity provider because SCIM is not included in your plan. Check all memberships against your identity provider."
_SURFACE_REFUSALS: Final[dict[int, tuple[str, str]]] = {
    429: (THROTTLED_KEY, _THROTTLED_DETAIL),
    402: (REFUSED_KEY, _REFUSED_DETAIL),
}
# Lets an identical unidentified retry coalesce without storing a digest anyone
# could test guesses against.
_DIGEST_KEY: Final[bytes] = secrets.token_bytes(32)
_surface_written: dict[tuple[uuid.UUID, str], float] = {}
# Writes in progress, so a burst of refusals does not start one transaction each.
_surface_in_flight: set[tuple[uuid.UUID, str]] = set()


def _target(method: str, path: str) -> tuple[str, str | None] | None:
    """``(resource type, id segment or None)`` for a User or Group write, else ``None``.

    Only the shapes that change a resource count: ``POST`` on a collection and
    ``PUT``/``PATCH``/``DELETE`` on one member. ``/.search`` and unknown
    subpaths carry no change, so refusing them loses nothing.
    """
    if not path.startswith(f"{SCIM_PATH_PREFIX}/"):
        return None
    segments = path[len(SCIM_PATH_PREFIX) + 1 :].rstrip("/").split("/")
    resource_type = _RESOURCE_TYPES.get(segments[0].lower())
    if resource_type is None or len(segments) != (1 if method == "POST" else 2):
        return None
    if method == "POST":
        return resource_type, None
    return None if segments[1].lower() == ".search" else (resource_type, segments[1])


def _access_token_claims(credential: str, settings: Settings) -> ScimTokenClaims | None:
    """The claims of a signed, unexpired access token for the SCIM organisation, else ``None``.

    Signature only: whether its client is still live is checked before a write.
    """
    try:
        claims = decode_access_token(credential, settings.secret_key)
        org_id = configured_scim_org_id(settings)
    except (InvalidScimTokenError, HTTPException):
        return None
    return claims if claims.organisation_id == org_id else None


def _authenticated_org(scope: Scope) -> uuid.UUID | None:
    """The organisation of a request with an acceptable SCIM bearer, else ``None``.

    The static token uses the routes' own authentication so the two cannot
    disagree. An access token is only a candidate until its client is known to be
    live, so its claims are kept in the request state.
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
        if not is_scim_access_token(credential):
            return None
    claims = _access_token_claims(credential, settings)
    if claims is None:
        return None
    scope.setdefault("state", {})[_NEEDS_ROUTE_PROOF] = claims
    return claims.organisation_id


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


def _resource_key(segment: str | None, user_name: str | None, external_id: str | None, display_name: str | None, body: bytes | None) -> str:
    """The coalescing key: the addressed id, else the identity a create named.

    A create that names nothing only coalesces with a byte-identical retry, so
    two different lost creates are never merged.
    """
    if segment is not None:
        key = f"id:{segment.lower()}"
    elif user_name:
        key = f"userName:{user_name.lower()}"
    elif external_id:
        key = f"externalId:{external_id}"
    elif display_name:
        key = f"displayName:{display_name.lower()}"
    else:
        digest = hmac.new(_DIGEST_KEY, body, hashlib.sha256).hexdigest()[:32] if body else uuid.uuid4().hex
        key = f"{UNIDENTIFIED_PREFIX}{digest}"
    return key[:RESOURCE_KEY_MAX_LENGTH]


def _parse_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def build_rejected_write(
    method: str,
    path: str,
    request_body: bytes | None,
    status_code: int,
    response_body: bytes,
    *,
    fingerprint: bytes | None = None,
) -> RejectedWrite | None:
    """Reduce a failed request to the few safe fields that are stored.

    ``request_body`` is ``None`` when it was too large to inspect;
    ``fingerprint`` then stands for it, so a retry coalesces with the first try.
    """
    target = _target(method, path)
    if target is None:
        return None
    surface = _SURFACE_REFUSALS.get(status_code)
    if surface is not None:
        key, surface_detail = surface
        return RejectedWrite(SURFACE_RESOURCE_TYPE, key, None, None, None, None, SURFACE_METHOD, status_code, None, surface_detail)
    resource_type, raw_segment = target
    segment = _text(raw_segment, IDENTIFIER_MAX_LENGTH)
    payload = _json_object(request_body) if request_body else {}
    error = _json_object(response_body)
    user_name = _text(payload.get("username"), USER_NAME_MAX_LENGTH) if resource_type == "User" else None
    external_id = _text(payload.get("externalid"), IDENTIFIER_MAX_LENGTH)
    display_name = _text(payload.get("displayname"), IDENTIFIER_MAX_LENGTH)
    detail = _SERVER_ERROR_DETAIL if status_code >= 500 else _text(error.get("detail"), DETAIL_MAX_LENGTH)
    return RejectedWrite(
        resource_type=resource_type,
        resource_key=_resource_key(segment, user_name, external_id, display_name, request_body or fingerprint),
        resource_id=_parse_uuid(segment),
        user_name=user_name,
        external_id=external_id,
        display_name=display_name,
        method=method,
        status_code=status_code,
        scim_type=_text(error.get("scimtype"), SCIM_TYPE_MAX_LENGTH),
        detail=detail or "The request was rejected",
    )


async def _notify(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Tell administrators warnings are open. Names no one: it covers them all.

    Sent whenever no unexpired notification of this kind is left undismissed, so
    an old warning that was dismissed, or a notification that failed to send,
    does not silence the next one.
    """
    failure: str | None = None
    try:
        async with session.begin_nested():
            if await has_undismissed_notification(session, org_id=org_id, category=NOTIFICATION_CATEGORY):
                return
            await create_notification(
                session,
                org_id=org_id,
                scope="admin",
                level="warning",
                category=NOTIFICATION_CATEGORY,
                title="Changes from your identity provider were rejected",
                body="Users or teams may be out of step with your identity provider. Review the warnings on the Users page and check them there.",
                action_url=NOTIFICATION_ACTION_URL,
                dismiss_strategy="org_admin",
                dismissible_at_scope=True,
            )
    except Exception as exc:
        # The savepoint keeps the record itself, which matters more.
        failure = type(exc).__name__
    if failure is not None:
        # Outside the handler so no traceback, and so no SQL parameters, is logged.
        _log.error("scim.rejected_write.notify_failed organisation_id=%s error=%s", org_id, failure)


async def _check_client_live(scope: Scope, claims: ScimTokenClaims) -> bool:
    provide_session = scope["app"].dependency_overrides.get(audit_session, audit_session)
    async with asynccontextmanager(provide_session)() as session, session.begin():
        reason, _ = await check_client(session, claims, claims.organisation_id)
    return reason is None


async def _client_is_live(scope: Scope, claims: ScimTokenClaims) -> bool:
    """Whether the client behind *claims* may still write; unknown counts as no."""
    failure: str | None = None
    try:
        return await asyncio.wait_for(_check_client_live(scope, claims), _RECORD_TIMEOUT_SECONDS)
    except Exception as exc:
        failure = type(exc).__name__
    _log.error("scim.rejected_write.client_check_failed organisation_id=%s error=%s", claims.organisation_id, failure)
    return False


async def _may_record(scope: Scope, state: dict[str, Any], status_code: int) -> bool:
    """Whether this failure was made with a credential allowed to leave a warning.

    The static token was verified up front, and an access token the route
    accepted names its client in the request state. A 429 comes from the limiter
    before any client check. A 401 is the route refusing the client. Anything
    else (a body that is not JSON, a failed client check) is checked here.
    """
    claims = state.get(_NEEDS_ROUTE_PROOF)
    if claims is None or status_code == 429 or CLIENT_STATE_ATTRIBUTE in state:
        return True
    return status_code != 401 and await _client_is_live(scope, claims)


async def _persist(scope: Scope, org_id: uuid.UUID, write: RejectedWrite) -> None:
    """Write the row, and notify administrators, in a transaction of their own."""
    provide_session = scope["app"].dependency_overrides.get(audit_session, audit_session)
    async with asynccontextmanager(provide_session)() as session, session.begin():
        await set_rls_org(session, org_id)
        # Holds the organisation's lock until commit, so two writers cannot both notify.
        await record_rejected_write(session, org_id, write)
        await _notify(session, org_id)


def _surface_write_due(slot: tuple[uuid.UUID, str]) -> bool:
    """Whether an organisation-wide warning needs writing again."""
    if slot in _surface_in_flight:
        return False
    last = _surface_written.get(slot)
    return last is None or time.monotonic() - last >= SURFACE_WRITE_INTERVAL_SECONDS


async def _record(
    scope: Scope,
    org_id: uuid.UUID,
    request_body: bytes | None,
    status_code: int,
    response_body: bytes,
    fingerprint: bytes | None,
) -> None:
    write = build_rejected_write(scope["method"], scope["path"], request_body, status_code, response_body, fingerprint=fingerprint)
    if write is None:
        return
    # No resource key: for a create it is a user name, often an email address.
    context = {
        "organisation_id": str(org_id),
        "resource_type": write.resource_type,
        "resource_id": str(write.resource_id) if write.resource_id else None,
        "method": write.method,
        "status_code": write.status_code,
        "scim_type": write.scim_type,
    }
    _log.warning("scim.write_rejected", extra=context)
    slot = (org_id, write.resource_key) if write.resource_type == SURFACE_RESOURCE_TYPE else None
    if slot is not None:
        if not _surface_write_due(slot):
            return
        _surface_in_flight.add(slot)
    failure: str | None = None
    try:
        await asyncio.wait_for(_persist(scope, org_id, write), _RECORD_TIMEOUT_SECONDS)
        if slot is not None:
            # Only a warning that was really written may stand for later ones.
            _surface_written[slot] = time.monotonic()
    except Exception as exc:
        # The provider must still get its own answer. Only the error type is
        # logged: database error text carries the statement's parameters.
        failure = type(exc).__name__
    finally:
        if slot is not None:
            _surface_in_flight.discard(slot)
    if failure is not None:
        _log.error("scim.rejected_write.record_failed %s", json.dumps({**context, "error": failure}))


async def _buffer_body(receive: Receive) -> tuple[bytes, Receive]:
    """Read up to the inspection bound and return a ``receive`` that replays it.

    More than ``MAX_INSPECTED_BYTES`` back means the body is larger than the bound.
    """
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

    return bytes(body), replay


def _inspectable(scope: Scope, buffered: bytes) -> tuple[bytes | None, bytes | None]:
    """``(body to inspect, fingerprint)``; an oversized body has only the second."""
    if len(buffered) <= MAX_INSPECTED_BYTES:
        return buffered, None
    # The same prefix and declared length identify a retry of this body.
    return None, Headers(scope=scope).get("content-length", "").encode() + buffered[:MAX_INSPECTED_BYTES]


class _HeldErrorResponse:
    """A ``send`` that holds an error response back until it has been recorded."""

    def __init__(self, send: Send, record: Callable[[int, bytes], Awaitable[None]]) -> None:
        self.status_code = 0
        self._send = send
        self._record = record
        self._held: list[Message] = []
        self._body = bytearray()

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.status_code = message["status"]
        if self.status_code < 400:
            await self._send(message)
            return
        self._held.append(message)
        if message["type"] != "http.response.body":
            return
        self._body.extend(message.get("body", b"")[:_MAX_ERROR_BYTES])
        if message.get("more_body", False):
            return
        await self._record(self.status_code, bytes(self._body))
        for pending in self._held:
            await self._send(pending)


class ScimRejectedWriteMiddleware:
    """Pure ASGI middleware recording failed SCIM User and Group writes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _WRITE_METHODS or _target(scope["method"], scope["path"]) is None:
            await self.app(scope, receive, send)
            return
        org_id = _authenticated_org(scope)
        if org_id is None:
            await self.app(scope, receive, send)
            return
        # Created here so the route's ``request.state`` writes are visible below.
        state = scope.setdefault("state", {})
        buffered, replay = await _buffer_body(receive)
        request_body, fingerprint = _inspectable(scope, buffered)

        async def record(status_code: int, response_body: bytes) -> None:
            if await _may_record(scope, state, status_code):
                await _record(scope, org_id, request_body, status_code, response_body, fingerprint)

        capture = _HeldErrorResponse(send, record)
        try:
            await self.app(scope, replay, capture)
        except Exception:
            # No response was produced; the server will answer 500.
            if capture.status_code == 0:
                await record(500, b"")
            raise
