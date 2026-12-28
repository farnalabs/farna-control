"""WebSocket endpoint for real-time run event streaming.

URL: GET /api/v1/runs/{run_id}/ws?since_event_seq=N&token=<ws-token>

Auth: Opaque 60s single-use token (preferred) or legacy JWT fallback,
obtained from POST /api/v1/auth/ws-token.
Passed as ``token`` query parameter (WebSocket handshake does not support
Authorization headers).

Protocol:
- Client obtains a ws-token via POST /api/v1/auth/ws-token (Bearer JWT auth).
- Connect with ``?since_event_seq=N`` to replay buffered events since seq N.
- Server sends ``RunEvent.to_json()`` objects for live events.
- When run reaches a terminal state, server sends ``{"status": "terminal"}``
  and closes the connection.
- If the run is already terminal at connect time, server sends terminal status
  and closes immediately (no ongoing subscription).
- After disconnect, clients should call GET /api/v1/runs/{id} (REST) to
  rebuild authoritative state.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.api.constants import MSG_UNEXPECTED_ERROR
from farna.api.db_error_handling import handle_db_errors, session_contract_error_payload
from farna.api.dependencies import _get_engine
from farna.api.run_scope import load_run_in_scope
from farna.auth.dependencies import apply_principal_credential_scope
from farna.auth.jwt import AuthenticatedPrincipal
from farna.auth.ws_token import WsTokenExpiredError, consume_ws_token
from farna.core.logging_config import org_id_var
from farna.core.pipeline_engine.error_codes import sanitize_error_text
from farna.core.pipeline_engine.event_broker import get_registry
from farna.core.pipeline_engine.event_store import RunEvent, RunEventStore
from farna.db.models.run import TERMINAL_STATUSES, Run
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import get_settings

_CODE_RUN_WS_RUN_WEBSOCKET = "run_ws.run_websocket"

#: Event types whose publication means the run has ended. A terminal event read
#: from the durable log ends the stream without waiting for a status read.
_TERMINAL_EVENT_TYPES = frozenset({"run_completed", "run_failed", "run_cancelled"})

#: How often the transport polls the durable log for cross-instance delivery.
#: The local broker queue delivers instantly when the socket shares a process
#: with the executor; this is the floor for every other instance.
_POLL_INTERVAL_SECONDS = 1.0

#: Check the run's own status every N idle polls, so a worker that died before
#: publishing a terminal event still ends the socket (never an idle-forever fix).
_STATUS_POLL_EVERY = 5


_log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/runs", tags=["runs-ws"])


def _sanitize_event(event: RunEvent) -> dict[str, Any]:
    """Serialise a broker event for the browser with error fields scrubbed.

    Defense-in-depth read-side guard: the executor sanitizes error detail at
    the publish/write site (FAR-163), but this forwarder must never ship raw
    tracebacks to the browser even if a future publisher skips that step.
    Only the error-carrying payload keys are scrubbed — node output payloads
    pass through untouched, and the original event is never mutated.
    """
    data = event.to_json()
    payload = data.get("payload")
    if isinstance(payload, dict):
        scrubbed = dict(payload)
        for key in ("detail", "error", "stall_reason"):
            if isinstance(scrubbed.get(key), str):
                scrubbed[key] = sanitize_error_text(scrubbed[key])
        data["payload"] = scrubbed
    return data


async def _consume_run_ws_token(redis_url: str, token: str) -> dict[str, Any] | None:
    """Consume the opaque single-use ws-token; None on expiry or failure."""
    redis = Redis.from_url(redis_url, decode_responses=False)
    try:
        payload = await consume_ws_token(redis, token)
    except WsTokenExpiredError:
        payload = None
    except Exception as exc:
        _log.exception(_CODE_RUN_WS_RUN_WEBSOCKET)
        _log.warning("ws_token.consume_failed", extra={"error": str(exc)})
        payload = None
    finally:
        await redis.aclose()
    return payload


async def _load_run_with_rls(
    session_factory: async_sessionmaker[AsyncSession],
    principal: AuthenticatedPrincipal,
    run_id: uuid.UUID,
) -> Run | None:
    """Load the run inside a fresh RLS-scoped transaction (or None when hidden).

    ADR 070 §4: the shared per-run clamp applies here exactly as on the REST
    readers, so a socket for a run outside the caller's team boundary is
    indistinguishable from a missing run (the route answers its normal
    ``run_not_found`` frame and closes 4004).
    """
    async with session_factory() as session, session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role or "")
        await apply_principal_credential_scope(session, principal)
        return await load_run_in_scope(session, principal, run_id)


async def _read_run_status(
    session_factory: async_sessionmaker[AsyncSession],
    principal: AuthenticatedPrincipal,
    run_id: uuid.UUID,
) -> str | None:
    """Read only the run's status under the caller's org context.

    Returns ``None`` when the run is no longer visible (deleted or moved out of
    the caller's team boundary) — the socket then ends rather than idling. A
    principal with no organisation (should not happen on this route) is treated
    the same way rather than reading unscoped.
    """
    if principal.organisation_id is None:
        return None
    async with session_factory() as session, session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role or "")
        await apply_principal_credential_scope(session, principal)
        return await session.scalar(select(Run.status).where(Run.id == run_id))


async def _forward_run_events(
    ws: WebSocket,
    store: RunEventStore,
    queue: asyncio.Queue[RunEvent | None] | None,
    run_id: uuid.UUID,
    since_event_seq: int,
    run_status: str,
    read_run_status: Callable[[], Awaitable[str | None]],
) -> None:
    """Replay durable history, then forward live events until terminal/disconnect.

    FAR-3134: history and order come from the durable store, so a reconnect to a
    different instance replays the same stream. Live delivery has two sources:
    the local broker queue (same process as the executor) and a periodic durable
    poll (any other instance, and the normal case when the run executes in the
    SAQ worker). Both are deduplicated by ``seq``.
    """
    try:
        last_seq, stream_ended = await _replay_durable(ws, store, run_id, since_event_seq)
        if stream_ended:
            await ws.send_json({"status": "terminal", "run_status": run_status, "run_id": str(run_id)})
            return
        if run_status in TERMINAL_STATUSES:
            await ws.send_json({"status": "terminal", "run_status": run_status, "run_id": str(run_id)})
            return
        await _pump_until_terminal(ws, store, queue, run_id, last_seq, read_run_status)
    except WebSocketDisconnect:
        pass


async def _replay_durable(
    ws: WebSocket,
    store: RunEventStore,
    run_id: uuid.UUID,
    since_seq: int,
) -> tuple[int, bool]:
    """Send every retained event after *since_seq*, oldest first.

    Returns ``(last_sent_seq, saw_terminal_event)``. The explicit
    ``cursor_expired`` frame is sent once when the cursor predates retention, so
    the client refetches run state instead of silently resuming with a hole.
    """
    last_seq = since_seq
    announced_expiry = False
    while True:
        page = await store.read_since(run_id, last_seq)
        if page.cursor_expired and not announced_expiry:
            announced_expiry = True
            await ws.send_json(
                {
                    "status": "cursor_expired",
                    "requested_seq": since_seq,
                    "oldest_seq": page.oldest_seq,
                    "run_id": str(run_id),
                }
            )
        for event in page.events:
            await ws.send_json(_sanitize_event(event))
            last_seq = event.seq
            if event.event_type in _TERMINAL_EVENT_TYPES:
                return last_seq, True
        if not page.has_more:
            return last_seq, False


async def _pump_until_terminal(
    ws: WebSocket,
    store: RunEventStore,
    queue: asyncio.Queue[RunEvent | None] | None,
    run_id: uuid.UUID,
    last_seq: int,
    read_run_status: Callable[[], Awaitable[str | None]],
) -> None:
    """Forward live events (local queue + durable poll) until the run ends.

    The durable poll is what makes a run executed by a worker stream to a client
    on ANY instance. A status read every ``_STATUS_POLL_EVERY`` idle polls ends
    the stream when the run reaches a terminal state without a terminal event
    (for example a worker that died before publishing one).
    """
    polls = 0
    while True:
        item = await _next_live_item(queue)
        if isinstance(item, _LocalBrokerClosed):
            last_seq, _ = await _drain_durable(ws, store, run_id, last_seq)
            await ws.send_json({"status": "terminal", "run_id": str(run_id)})
            return
        if item is not None:
            last_seq, ended = await _forward_local_event(ws, run_id, item, last_seq)
            if ended:
                return
            continue
        # No local event in this tick: read the durable log (cross-instance) and
        # periodically check whether the run itself has ended.
        polls += 1
        last_seq, stop = await _poll_durable_tick(ws, store, run_id, last_seq, polls, read_run_status)
        if stop:
            return


async def _poll_durable_tick(
    ws: WebSocket,
    store: RunEventStore,
    run_id: uuid.UUID,
    last_seq: int,
    polls: int,
    read_run_status: Callable[[], Awaitable[str | None]],
) -> tuple[int, bool]:
    """Advance one idle tick: drain the durable log, then poll the run status.

    Returns ``(last_seq, stop)``. ``stop`` is True when a terminal event was
    drained or the run has ended (the terminal frame has already been sent).
    The status read happens once every ``_STATUS_POLL_EVERY`` idle polls so a
    run that ends without a terminal event still closes the stream.
    """
    last_seq, saw_terminal = await _drain_durable(ws, store, run_id, last_seq)
    if saw_terminal:
        await ws.send_json({"status": "terminal", "run_id": str(run_id)})
        return last_seq, True
    if polls % _STATUS_POLL_EVERY:
        return last_seq, False
    status = await read_run_status()
    if status is None or status in TERMINAL_STATUSES:
        last_seq, _ = await _drain_durable(ws, store, run_id, last_seq)
        await ws.send_json({"status": "terminal", "run_status": status, "run_id": str(run_id)})
        return last_seq, True
    return last_seq, False


async def _forward_local_event(
    ws: WebSocket,
    run_id: uuid.UUID,
    item: RunEvent,
    last_seq: int,
) -> tuple[int, bool]:
    """Forward one local live item when it advances the cursor.

    Returns ``(last_seq, ended)``. ``ended`` is True when a terminal event was
    forwarded and the terminal frame has already been sent, so the caller stops.
    A stale (already-seen) item is dropped without sending anything.
    """
    if item.seq <= last_seq:
        return last_seq, False
    await ws.send_json(_sanitize_event(item))
    if item.event_type in _TERMINAL_EVENT_TYPES:
        await ws.send_json({"status": "terminal", "run_id": str(run_id)})
        return item.seq, True
    return item.seq, False


async def _drain_durable(
    ws: WebSocket,
    store: RunEventStore,
    run_id: uuid.UUID,
    last_seq: int,
) -> tuple[int, bool]:
    """Send newly persisted events after *last_seq*. Returns (seq, saw_terminal)."""
    while True:
        page = await store.read_since(run_id, last_seq)
        for event in page.events:
            await ws.send_json(_sanitize_event(event))
            last_seq = event.seq
            if event.event_type in _TERMINAL_EVENT_TYPES:
                return last_seq, True
        if not page.has_more:
            return last_seq, False


class _LocalBrokerClosed:
    """Marker: the in-process broker sent its terminal sentinel."""


_LOCAL_BROKER_CLOSED = _LocalBrokerClosed()


async def _next_live_item(queue: asyncio.Queue[RunEvent | None] | None) -> RunEvent | _LocalBrokerClosed | None:
    """Wait up to one poll interval for a local live event.

    Returns the event, ``_LOCAL_BROKER_CLOSED`` for the broker's ``None``
    sentinel, or ``None`` on timeout (a reader-side broker that never publishes).
    """
    if queue is None:
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        return None
    try:
        item = await asyncio.wait_for(queue.get(), timeout=_POLL_INTERVAL_SECONDS)
    except TimeoutError:
        return None
    if item is None:
        return _LOCAL_BROKER_CLOSED
    return item


@router.websocket("/{run_id}/ws")
@handle_db_errors(_CODE_RUN_WS_RUN_WEBSOCKET)
async def run_websocket(
    ws: WebSocket,
    run_id: uuid.UUID,
    since_event_seq: int = 0,
    token: str | None = None,
) -> None:
    """Stream run events over WebSocket.

    Requires a short-lived ws-token from POST /api/v1/auth/ws-token
    (default 60s TTL, configurable via ws_token_ttl_seconds).
    Sends JSON objects conforming to RunEvent.to_json() schema.
    Closes with code 4001 on auth failure, 4004 on unknown run.
    """
    # --- Auth ---
    if token is None:
        await ws.close(code=4001)
        return
    settings = get_settings()

    payload = await _consume_run_ws_token(settings.redis_url, token)
    if payload is None:
        await ws.close(code=4001)
        return
    principal = AuthenticatedPrincipal(
        username=payload["sub"],
        organisation_id=uuid.UUID(payload["org_id"]),
        account_id=uuid.UUID(payload.get("account_id") or payload.get("user_id")),
        org_role=payload["org_role"],
    )
    # FAR-1417: bind the resolved organisation so every ERROR below reaches
    # error_events. WebSocket scopes do not traverse BaseHTTPMiddleware, so
    # neither the correlation middleware nor CatchAllMiddleware's re-bind ever
    # runs for this route — the principal is the only place the org is known.
    #
    # Scope is the SOCKET's ASGI task, not a `finally` here: uvicorn runs each
    # websocket in `create_task(run_asgi())` (and each HTTP request in a fresh
    # `contextvars.Context()`), so this value dies with the connection and can
    # never be attributed to another socket or request. An in-body reset would
    # be wrong anyway — `handle_db_errors` (the route's outermost decorator)
    # logs its ERROR records OUTSIDE this frame, so resetting before the
    # exception propagates would drop exactly the escaping-error records this
    # bind exists to capture (test_route_introspection also pins that
    # decorator as the registered endpoint's outermost wrapper).
    org_id_var.set(str(principal.organisation_id))

    # Guard against a negative cursor. There is deliberately NO upper clamp any
    # more: seq is a durable per-run cursor (FAR-3134), so a value above the old
    # 100-event ring size is legitimate and resetting it would drop the gap.
    if since_event_seq < 0:
        await ws.close(code=4001)
        return

    await ws.accept()

    # Alpha: engine created directly here rather than via DI (acceptable for alpha;
    # shares the same process-global pool used by the REST API via get_or_create_engine).
    engine = _get_engine(settings)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        run = await _load_run_with_rls(session_factory, principal, run_id)
    except ProgrammingError:
        _log.exception(_CODE_RUN_WS_RUN_WEBSOCKET)
        await ws.send_json({"error": "migration_required", "detail": "Run database migrations to enable this feature."})
        await ws.close(code=1011)
        return
    except SQLAlchemyError as exc:
        # FAR-1502: reuse the ONE shared session-contract classifier (payload
        # form, as the MCP surface does) so a programming bug gets the
        # specific ``session_contract_error`` frame instead of a
        # retry-inviting outage frame. Transient errors keep the aligned
        # ``database_unavailable`` vocabulary — the same code the REST/MCP
        # surfaces use for this frame (was ``db_unavailable``).
        if (contract_error := session_contract_error_payload(exc, "run_ws.run_websocket")) is not None:
            await ws.send_json(contract_error)
            await ws.close(code=1011)
            return
        _log.exception(_CODE_RUN_WS_RUN_WEBSOCKET)
        await ws.send_json({"error": "database_unavailable", "detail": "Database temporarily unavailable."})
        await ws.close(code=1011)
        return
    except Exception:
        _log.exception("run_ws.db_check_failed")
        # FAR-1502: ``server_error`` is the reserved catch-all across
        # surfaces; the generic ``internal_error`` is disallowed.
        await ws.send_json({"error": "server_error", "detail": MSG_UNEXPECTED_ERROR})
        await ws.close(code=1011)
        return

    if run is None:
        await ws.send_json({"error": "run_not_found", "detail": f"Run {run_id} not found"})
        await ws.close(code=4004)
        return

    # FAR-3134: history comes from the durable store, so a run that is already
    # terminal still replays its events before the terminal frame. Previously an
    # early return dropped the entire gap a reconnecting client had missed.
    store = RunEventStore(session_factory)

    async def _read_status() -> str | None:
        return await _read_run_status(session_factory, principal, run_id)

    queue: asyncio.Queue[RunEvent | None] | None = None
    broker: Any | None = None
    if run.status not in TERMINAL_STATUSES:
        # Subscribe BEFORE replaying so an event published during replay is not
        # lost; duplicates are harmless (deduplicated by seq in the forwarder).
        broker = get_registry().get_or_create(run_id)
        queue = broker.subscribe()

    try:
        await _forward_run_events(ws, store, queue, run_id, since_event_seq, run.status, _read_status)
    finally:
        if broker is not None and queue is not None:
            broker.unsubscribe(queue)
    await ws.close()
