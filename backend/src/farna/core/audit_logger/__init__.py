"""Cryptographic audit chaining — SHA-256 linked events per organisation.

Each AuditEvent records the SHA-256 hash of the canonical JSON of the
prior event in the same org, forming a tamper-evident chain.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.auth.jwt import TenantPrincipal
from farna.core.audit_logger.hashing import compute_event_hash
from farna.core.sanitize_log import sanitise_log_value
from farna.credential_redaction import REDACTED_VALUE, scrub_credentials
from farna.db.crud.run import get_dialect_name
from farna.db.crud.run_node_outputs import dialect_insert
from farna.db.crud.team_scope import team_blind_org_scope
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.rls import set_rls_org, set_rls_user_context

#: Back-compat alias: the hash lived here before FAR-1697 and call sites (plus
#: the audit-chain unit tests) import the underscored name. It is the same
#: function object as ``compute_event_hash`` — one implementation, two names.
_compute_event_hash = compute_event_hash

_log = logging.getLogger(__name__)

APPEND_MAX_RETRIES = 3
RETRY_BASE_DELAY_S = 0.1
VERIFY_MAX_EVENTS = 10000
EXPORT_DEFAULT_PAGE_SIZE = 100
EXPORT_MAX_PAGE_SIZE = 1000
LIST_MIN_LIMIT = 1
LIST_MAX_LIMIT = 1000
BATCH_MAX_SIZE = 100

# Server-side scan export (the ``export_chain`` deferral companion): the scan
# streams the WHOLE org chain in ONE response, so there is no offset/limit
# knob — the server keyset-paginates over the stable ``(created_at ASC, id ASC)``
# order in fixed ``page_size`` batches, keeping memory bounded for any org size.
SCAN_KEYSET_PAGE_SIZE = 1000
SCAN_CSV_COLUMNS = (
    "created_at",
    "id",
    "event_type",
    "actor_user_id",
    "resource_type",
    "resource_id",
    "request_id",
    "previous_hash",
    "payload_json",
)

__all__ = [
    "append_audit_event",
    "append_audit_event_isolated",
    "compute_event_hash",
    "export_chain",
    "get_audit_events_batch",
    "get_chain_head",
    "list_audit_events",
    "stream_export_chain",
    "verify_chain",
]


def _audit_event_to_dict(e: AuditEvent) -> dict[str, Any]:
    return {
        "id": str(e.id),
        "event_type": e.event_type,
        "actor_user_id": str(e.account_id) if e.account_id else None,
        "resource_type": e.resource_type,
        "resource_id": str(e.resource_id) if e.resource_id else None,
        "payload_json": e.payload_json,
        "request_id": e.request_id,
        "previous_hash": e.previous_hash,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


def _apply_filters(
    query: Any,
    org_id: uuid.UUID,
    *,
    event_type: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    principal_kind: str | None = None,
) -> Any:
    query = query.where(AuditEvent.organisation_id == org_id)
    if event_type:
        query = query.where(AuditEvent.event_type == event_type)
    if actor_user_id:
        query = query.where(AuditEvent.account_id == actor_user_id)
    if resource_type:
        query = query.where(AuditEvent.resource_type == resource_type)
    if resource_id:
        query = query.where(AuditEvent.resource_id == resource_id)
    if from_date:
        query = query.where(AuditEvent.created_at >= from_date)
    if to_date:
        query = query.where(AuditEvent.created_at <= to_date)
    if principal_kind:
        # FAR-1385: filter by the acting principal's kind, stamped into the
        # payload by the audit wrapper (ADR 058). JSON index access renders
        # portably (``->>`` on PostgreSQL, ``json_extract`` on SQLite).
        query = query.where(AuditEvent.payload_json["principal_kind"].as_string() == principal_kind)
    return query


async def get_chain_head(session: AsyncSession, org_id: uuid.UUID) -> AuditChainHead | None:
    """Return the current chain head for an org.

    ``populate_existing=True`` forces SQLAlchemy to overwrite any
    ``AuditChainHead`` already held in this session's identity map. Without it a
    second SELECT in the same session (verification retries, or an evidence
    preload followed by a concurrent append) silently returns the cached
    pre-append head and verification compares fresh events against a stale head.
    """
    statement = select(AuditChainHead).where(AuditChainHead.organisation_id == org_id).execution_options(populate_existing=True)
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def append_audit_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    event_type: str,
    actor_user_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
    payload_json: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> AuditEvent:
    """Append a new event to the audit chain, computing the previous hash.

    Ensures the per-org chain head row exists with an atomic INSERT ...
    ON CONFLICT DO NOTHING (so concurrent first appends cannot race the
    unique head insert), then locks it with SELECT ... FOR UPDATE to prevent
    forks from concurrent appends within the same organisation.

    Retries up to APPEND_MAX_RETRIES times on an IntegrityError, with
    exponential backoff between attempts.
    """
    raw_payload = payload_json or {}
    scrubbed_payload, _ = scrub_credentials(raw_payload, sentinel=REDACTED_VALUE, scrub_keys=True)
    resolved_payload = cast(dict[str, Any], scrubbed_payload)
    for attempt in range(APPEND_MAX_RETRIES):
        try:
            return await _append_audit_event_attempt(
                session,
                org_id=org_id,
                event_type=event_type,
                actor_user_id=actor_user_id,
                resource_type=resource_type,
                resource_id=resource_id,
                resolved_payload=resolved_payload,
                request_id=request_id,
            )
        except IntegrityError:
            await _maybe_retry_integrity(attempt, org_id, event_type)
        except ProgrammingError:
            _log_append_fatal_error("ProgrammingError (missing table)", org_id, event_type)
            raise
        except SQLAlchemyError:
            _log_append_fatal_error("SQLAlchemyError", org_id, event_type)
            raise
    raise RuntimeError("append_audit_event: unexpected fallthrough")


async def _maybe_retry_integrity(attempt: int, org_id: uuid.UUID, event_type: str) -> None:
    """Handle a retryable IntegrityError.

    Logs the retry, then backs off and returns so the caller retries the
    append — unless this was the final attempt, in which case it logs
    exhaustion and re-raises the original error.
    """
    _log_integrity_retry(attempt, org_id, event_type)
    if attempt != APPEND_MAX_RETRIES - 1:
        await asyncio.sleep(RETRY_BASE_DELAY_S * (attempt + 1))
        return
    _log.exception(
        "append_audit_event: exhausted %d retries for org=%s event_type=%s",
        APPEND_MAX_RETRIES,
        org_id,
        event_type,
    )
    raise


def _log_append_fatal_error(prefix: str, org_id: uuid.UUID, event_type: str) -> None:
    """Log a non-retryable append failure (missing table / SQLAlchemy error)."""
    _log.exception(
        "append_audit_event: %s for org=%s event_type=%s",
        prefix,
        org_id,
        event_type,
    )


def _log_integrity_retry(attempt: int, org_id: uuid.UUID, event_type: str) -> None:
    """Log an IntegrityError during a retryable append attempt."""
    _log.warning(
        "append_audit_event: IntegrityError on attempt %d/%d for org=%s event_type=%s",
        attempt + 1,
        APPEND_MAX_RETRIES,
        org_id,
        event_type,
        exc_info=True,
    )


async def _append_audit_event_attempt(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    event_type: str,
    actor_user_id: uuid.UUID | None,
    resource_type: str | None,
    resource_id: uuid.UUID | None,
    resolved_payload: dict[str, Any],
    request_id: str | None,
) -> AuditEvent:
    """Perform a single attempt to append an audit event inside a nested savepoint.

    Raises IntegrityError (propagated to the caller for retry) for any
    retryable integrity conflict during the attempt.
    """
    async with session.begin_nested():
        await _ensure_chain_head(session, org_id)
        head = await _get_chain_head_locked(session, org_id)
        prev_hash = (head.last_event_hash or None) if head else None

        event = AuditEvent(
            organisation_id=org_id,
            event_type=event_type,
            account_id=actor_user_id,
            resource_type=resource_type,
            resource_id=resource_id,
            payload_json=resolved_payload,
            request_id=request_id,
            previous_hash=prev_hash,
        )
        if event.created_at is None:
            event.created_at = datetime.now(UTC)
        session.add(event)
        await session.flush()

        event_hash = _compute_event_hash(
            event_type=event_type,
            actor_user_id=actor_user_id,
            resource_type=resource_type,
            resource_id=resource_id,
            payload_json=resolved_payload,
            request_id=request_id,
            previous_hash=prev_hash,
            event_id=event.id,
            organisation_id=org_id,
            created_at=event.created_at.isoformat(),
        )

        _update_chain_head(session, head, org_id, event, event_hash)
        await session.flush()
        return event


def _update_chain_head(
    session: AsyncSession,
    head: AuditChainHead | None,
    org_id: uuid.UUID,
    event: AuditEvent,
    event_hash: str,
) -> None:
    """Advance the existing chain head or create the first one for the org."""
    if head:
        head.last_event_hash = event_hash
        head.last_event_id = event.id
        head.event_count = (head.event_count or 0) + 1
        return
    head = AuditChainHead(
        organisation_id=org_id,
        last_event_hash=event_hash,
        last_event_id=event.id,
        event_count=1,
    )
    session.add(head)


async def append_audit_event_isolated(
    session: AsyncSession,
    principal: TenantPrincipal,
    *,
    resource_type: str,
    resource_id: uuid.UUID | None = None,
    event_type: str,
    payload: dict[str, Any],
    log_key: str,
) -> None:
    """Append an audit event in a fresh post-commit transaction, failure-isolated.

    Routes use this to emit PRD §8.12 audit events AFTER the primary write
    transaction has already committed. RLS context (SET LOCAL) reverts on COMMIT,
    so it must be re-established in this fresh transaction or the STRICT-RLS
    audit INSERT is rejected. A broken append is logged under ``log_key`` and
    never fails the completed operation (CancelledError always propagates).

    Shared by the api_keys, feedback and model_backends route modules, which
    previously each re-implemented this block.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type=event_type,
                actor_user_id=principal.account_id,
                resource_type=resource_type,
                resource_id=resource_id,
                payload_json=payload,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            log_key,
            extra={
                "org_id": str(principal.organisation_id),
                "resource_id": str(resource_id),
                "event_type": event_type,
            },
        )


async def _dialect_insert(session: AsyncSession) -> Any:
    """Dialect-appropriate ``INSERT`` factory with ``ON CONFLICT`` support.

    Delegates the bind dance to ``db.crud.run.get_dialect_name`` and the
    postgres/sqlite guard to ``db.crud.run_node_outputs.dialect_insert`` so
    this module does not carry another copy of either.
    """
    return dialect_insert(await get_dialect_name(session))


async def _ensure_chain_head(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Atomically ensure the per-org chain head row exists.

    Concurrent first appends race to create the single per-org head row; a
    plain INSERT raises UniqueViolationError. ``ON CONFLICT DO NOTHING``
    absorbs the race: the loser blocks on the winner's uncommitted insert and
    then either no-ops (winner committed) or inserts its own placeholder
    (winner rolled back). The subsequent ``SELECT ... FOR UPDATE`` serialises
    all appends on the row and preserves chain ordering.

    The placeholder has an empty hash and ``event_count=0`` and is updated by
    the same transaction in ``_update_chain_head`` before commit, so a
    committed placeholder is never observable.
    """
    insert_fn = await _dialect_insert(session)
    stmt = (
        insert_fn(AuditChainHead)
        .values(
            id=uuid.uuid4(),
            organisation_id=org_id,
            last_event_hash="",
            last_event_id=None,
            event_count=0,
        )
        .on_conflict_do_nothing(index_elements=["organisation_id"])
    )
    await session.execute(stmt)


async def _get_chain_head_locked(session: AsyncSession, org_id: uuid.UUID) -> AuditChainHead | None:
    """Return the current chain head for an org, with a row-level lock.

    Prevents concurrent appends from reading the same head and creating a fork.
    """
    result = await session.execute(select(AuditChainHead).where(AuditChainHead.organisation_id == org_id).with_for_update())
    return result.scalar_one_or_none()


def _make_verify_result(
    *,
    total_events: int,
    checked_events: int,
    truncated: bool,
    valid: bool,
    first_gap_index: int | None = None,
    first_tampered_id: str | None = None,
    chain_head_match: bool | None = None,
    chain_count_mismatch: bool | None = None,
    detail: str | None = None,
    inconclusive: bool = False,
) -> dict[str, Any]:
    return {
        "valid": valid,
        "total_events": total_events,
        "checked_events": checked_events,
        "truncated": truncated,
        "first_gap_index": first_gap_index,
        "first_tampered_id": first_tampered_id,
        "chain_head_match": chain_head_match,
        "chain_count_mismatch": chain_count_mismatch,
        "detail": detail,
        "inconclusive": inconclusive,
    }


_VERIFY_SNAPSHOT_ATTEMPTS = 3


async def verify_chain(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    max_events: int = VERIFY_MAX_EVENTS,
) -> dict[str, Any]:
    """Recompute the entire audit chain and report gaps or tampering.

    Read-only: the head is read without a row lock, so verification never
    blocks an append. The count/events/head reads are separate statements, so
    an append committing between them can make the head appear ahead of the
    snapshot; that transient mismatch is retried with fresh reads (the head
    read refreshes the session identity map) before it is reported. If every
    attempt observes a DIFFERENT snapshot the result is marked
    ``inconclusive`` rather than reported as a broken chain; identical mismatch
    observations across fresh retries are a persistent integrity failure and
    stay not-valid (never ``inconclusive``).

    Returns a dict with:
      - valid: bool — True if the chain is intact within the checked range
      - total_events: int — total event count in the DB for this org
      - checked_events: int — number of events actually verified
      - truncated: bool — True if total_events > max_events (partial check)
      - first_gap_index: int | None
      - first_tampered_id: str | None
      - chain_head_match: bool | None
      - chain_count_mismatch: bool | None
      - detail: str | None — human-readable tamper evidence when a break is
        found (expected vs actual previous_hash at the first gap), None otherwise
      - inconclusive: bool — True when retries were exhausted because the
        snapshot kept changing between attempts (concurrent appends), so no
        failure can be honestly attributed to the chain itself; a persistent
        identical mismatch is not inconclusive
    """
    result: dict[str, Any] = {}
    observed: list[tuple[Any, ...]] = []
    for _attempt in range(_VERIFY_SNAPSHOT_ATTEMPTS):
        result, retryable = await _verify_chain_once(session, org_id, max_events=max_events)
        observed.append(_verify_snapshot_signature(result))
        if not retryable:
            return result
    if len(set(observed)) > 1:
        _log.warning(
            "verify_chain: snapshot did not stabilise after %d attempts for org=%s — reporting inconclusive",
            _VERIFY_SNAPSHOT_ATTEMPTS,
            org_id,
        )
        return {**result, "inconclusive": True}
    _log.warning(
        "verify_chain: persistent chain-head/count mismatch after %d fresh attempts for org=%s",
        _VERIFY_SNAPSHOT_ATTEMPTS,
        org_id,
    )
    return result


def _verify_snapshot_signature(result: dict[str, Any]) -> tuple[Any, ...]:
    """Fields that distinguish a racing snapshot from a persistent mismatch.

    Identical observations across every fresh retry mean the mismatch is real;
    different totals/head results mean concurrent appends invalidated the
    snapshot, so no chain break can be attributed.
    """
    return (
        result.get("total_events"),
        result.get("checked_events"),
        result.get("truncated"),
        result.get("first_gap_index"),
        result.get("first_tampered_id"),
        result.get("chain_head_match"),
        result.get("chain_count_mismatch"),
    )


async def _verify_chain_once(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    max_events: int,
) -> tuple[dict[str, Any], bool]:
    count_result = await session.execute(select(func.count(AuditEvent.id)).where(AuditEvent.organisation_id == org_id))
    total_events = count_result.scalar() or 0

    events_stmt = select(AuditEvent).where(AuditEvent.organisation_id == org_id).order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc()).limit(max_events).execution_options(populate_existing=True)
    result = await session.execute(events_stmt)
    events = list(result.scalars())

    if not events:
        return (
            _make_verify_result(
                total_events=total_events,
                checked_events=0,
                truncated=total_events > 0,
                valid=total_events == 0,
            ),
            False,
        )

    truncated = len(events) < total_events

    gap_index, tampered_id, expected_hash, stored_hash = _recompute_chain(events)
    detail = None
    if gap_index is not None and tampered_id is not None:
        detail = _describe_chain_break(gap_index, tampered_id, expected_hash, stored_hash)
    if gap_index is not None:
        return (
            _make_verify_result(
                total_events=total_events,
                checked_events=gap_index + 1,
                truncated=truncated,
                valid=False,
                first_gap_index=gap_index,
                first_tampered_id=tampered_id,
                detail=detail,
            ),
            False,
        )

    expected_prev = _compute_event_hash(
        event_type=events[-1].event_type,
        actor_user_id=events[-1].account_id,
        resource_type=events[-1].resource_type,
        resource_id=events[-1].resource_id,
        payload_json=events[-1].payload_json,
        request_id=events[-1].request_id,
        previous_hash=events[-1].previous_hash,
        event_id=events[-1].id,
        organisation_id=events[-1].organisation_id,
        created_at=events[-1].created_at.isoformat() if events[-1].created_at else "",
    )

    head = await get_chain_head(session, org_id)

    if head:
        chain_head_match = head.last_event_hash == expected_prev
        count_mismatch = head.event_count is not None and head.event_count != total_events
    else:
        chain_head_match = None
        count_mismatch = None

    no_head_corruption = head is not None or total_events == 0
    valid = not truncated and (chain_head_match is not False) and no_head_corruption and not count_mismatch
    retryable = count_mismatch is True or (not truncated and chain_head_match is False)

    return (
        _make_verify_result(
            total_events=total_events,
            checked_events=len(events),
            truncated=truncated,
            valid=valid,
            chain_head_match=chain_head_match,
            chain_count_mismatch=count_mismatch,
        ),
        retryable,
    )


def _recompute_chain(events: list[AuditEvent]) -> tuple[int | None, str | None, str | None, str | None]:
    """Walk the event list and verify hash chain integrity.

    Returns (first_gap_index, first_tampered_id, expected_hash, stored_hash)
    or (None, None, None, None) if intact. ``expected_hash`` is the hash the
    broken event *should* have pointed at (the recomputed hash of the prior
    event), and ``stored_hash`` is the value actually recorded — together they
    provide actionable tamper evidence.
    """
    expected_prev: str | None = None
    for idx, event in enumerate(events):
        canonical_hash = _compute_event_hash(
            event_type=event.event_type,
            actor_user_id=event.account_id,
            resource_type=event.resource_type,
            resource_id=event.resource_id,
            payload_json=event.payload_json,
            request_id=event.request_id,
            previous_hash=expected_prev,
            event_id=event.id,
            organisation_id=event.organisation_id,
            created_at=event.created_at.isoformat() if event.created_at else "",
        )
        if event.previous_hash != expected_prev:
            return (idx, str(event.id), expected_prev, event.previous_hash)
        expected_prev = canonical_hash
    return (None, None, None, None)


def _describe_chain_break(
    gap_index: int,
    tampered_id: str,
    expected_hash: str | None,
    stored_hash: str | None,
) -> str:
    """Build a human-readable tamper-evidence message for a chain break."""
    if expected_hash is None:
        return (
            f"Audit chain break at event {gap_index} (id {tampered_id}): stored previous_hash "
            f"({stored_hash}) does not match the recomputed hash of the prior event (None). "
            "This is the first event in the org's chain, so a prior-event hash is not expected; "
            "the stored previous_hash indicates tampering."
        )
    return f"Audit chain break at event {gap_index} (id {tampered_id}): stored previous_hash ({stored_hash}) does not match the recomputed hash of the prior event ({expected_hash}). The event or one before it has been tampered with."


async def export_chain(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    page: int = 1,
    page_size: int = EXPORT_DEFAULT_PAGE_SIZE,
    event_type: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    principal_kind: str | None = None,
) -> dict[str, Any]:
    """Export audit events as paginated JSON lines with optional filters."""
    safe_page = max(1, page)
    safe_page_size = max(1, min(page_size, EXPORT_MAX_PAGE_SIZE))

    query = _apply_filters(
        select(AuditEvent),
        org_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        from_date=from_date,
        to_date=to_date,
        principal_kind=principal_kind,
    )

    offset = (safe_page - 1) * safe_page_size
    query = query.order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc()).offset(offset).limit(safe_page_size)
    result = await session.execute(query)
    events: list[Any] = list(result.scalars())

    count_query = _apply_filters(
        select(func.count(AuditEvent.id)),
        org_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        from_date=from_date,
        to_date=to_date,
        principal_kind=principal_kind,
    )
    total_result = await session.execute(count_query)
    total = total_result.scalar() or 0

    items = [_audit_event_to_dict(e) for e in events]

    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "page_size": safe_page_size,
    }


async def stream_export_chain(
    *,
    factory: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    event_type: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    principal_kind: str | None = None,
    page_size: int = SCAN_KEYSET_PAGE_SIZE,
) -> AsyncIterator[dict[str, Any]]:
    """Yield the org audit chain (optionally scoped) as event dicts in one scan.

    The deferral companion to ``export_chain``: the same typed filters and org
    scoping, but no ``page``/``page_size`` pagination — the server keyset-
    paginates internally over the stable ``(created_at ASC, id ASC)`` order in
    fixed ``page_size`` batches, so memory stays bounded for any org size while
    the caller receives the entire result set as a single stream. One session
    and one transaction span the whole scan (a point-in-time snapshot against
    concurrent appends); the RLS org context is set on that session, never on a
    caller-influenced one.
    """
    safe_page_size = max(1, page_size)
    cursor_created_at: datetime | None = None
    cursor_id: uuid.UUID | None = None

    base_query = _apply_filters(
        select(AuditEvent),
        org_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        resource_id=resource_id,
        from_date=from_date,
        to_date=to_date,
        principal_kind=principal_kind,
    )

    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        while True:
            query = base_query
            if cursor_created_at is not None and cursor_id is not None:
                query = query.where((AuditEvent.created_at > cursor_created_at) | ((AuditEvent.created_at == cursor_created_at) & (AuditEvent.id > cursor_id)))
            query = query.order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc()).limit(safe_page_size)
            result = await session.execute(query)
            page: list[Any] = list(result.scalars())
            for event in page:
                yield _audit_event_to_dict(event)
            if len(page) < safe_page_size:
                break
            last = page[-1]
            cursor_created_at = last.created_at
            cursor_id = last.id


async def list_audit_events(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    cursor: str | None = None,
    limit: int = 50,
    event_type: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    resource_type: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    principal_kind: str | None = None,
) -> dict[str, Any]:
    """List audit events with cursor-based pagination and filtering.

    Cursor is a JSON object ``{"c":"<created_at_iso>","i":"<event_id>"}``
    that encodes both sort columns so pagination is correct across
    ``created_at DESC, id DESC``.

    Returns dict with items, next_cursor, total. Previous-page cursor
    is not provided — this is a forward-only cursor pattern. Callers
    should reset cursor to None to go back to the first page.

    The read runs inside :func:`team_blind_org_scope`: ``audit_events`` is
    org-scoped by ADR 070 §6 (a per-team filter would leak the hash chain
    through gaps), so the org's audit read must never be narrowed by a team
    GUC — the caller's ``app.execution_context`` is widened for the duration of
    the read and restored afterwards. The organisation gate stays first and is
    re-asserted by the helper before widening.
    """
    resolved_limit = max(LIST_MIN_LIMIT, min(limit, LIST_MAX_LIMIT))

    async with team_blind_org_scope(session, org_id):
        query = _apply_filters(
            select(AuditEvent),
            org_id,
            event_type=event_type,
            actor_user_id=actor_user_id,
            resource_type=resource_type,
            from_date=from_date,
            to_date=to_date,
            principal_kind=principal_kind,
        )

        # Total count (before pagination)
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await session.execute(count_query)
        total = total_result.scalar() or 0

        # Composite cursor: decode created_at + id from JSON
        if cursor:
            try:
                cursor_data = json.loads(cursor)
                cursor_ts = datetime.fromisoformat(cursor_data["c"])
                cursor_id = uuid.UUID(cursor_data["i"])
                query = query.where((AuditEvent.created_at < cursor_ts) | ((AuditEvent.created_at == cursor_ts) & (AuditEvent.id < cursor_id)))
            except (ValueError, KeyError, TypeError):
                _log.warning(
                    "list_audit_events: failed to decode cursor %r — falling back to first page",
                    sanitise_log_value(cursor),
                    exc_info=True,
                )

        query = query.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(resolved_limit + 1)

        result = await session.execute(query)
        events: list[Any] = list(result.scalars())

        has_more = len(events) > resolved_limit
        if has_more:
            events = events[:resolved_limit]

        items = [_audit_event_to_dict(e) for e in events]

        last_event = events[-1] if events else None
        next_cursor = None
        if last_event and has_more:
            if last_event.created_at is not None:
                next_cursor = json.dumps(
                    {"c": last_event.created_at.isoformat(), "i": str(last_event.id)},
                    separators=(",", ":"),
                )
            else:
                _log.warning(
                    "list_audit_events: last event %s has null created_at — cannot produce next cursor",
                    last_event.id,
                )

        return {
            "items": items,
            "total": total,
            "next_cursor": next_cursor,
            "limit": resolved_limit,
        }


async def get_audit_events_batch(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_ids: list[str],
) -> list[dict[str, Any]]:
    """Return full details for a batch of event IDs (max BATCH_MAX_SIZE)."""
    if len(event_ids) > BATCH_MAX_SIZE:
        _log.warning("get_audit_events_batch: truncating %d IDs to %d", len(event_ids), BATCH_MAX_SIZE)
    capped = event_ids[:BATCH_MAX_SIZE]
    ids = []
    for eid in capped:
        try:
            ids.append(uuid.UUID(eid))
        except ValueError:
            _log.warning("get_audit_events_batch: received invalid UUID %r — skipping", eid)

    if not ids:
        return []

    result = await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == org_id).where(AuditEvent.id.in_(ids)))
    events = list(result.scalars())

    return [_audit_event_to_dict(e) for e in events]
