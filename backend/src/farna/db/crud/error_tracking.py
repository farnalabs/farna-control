from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.credential_redaction import REDACTED_VALUE, scrub_credentials, scrub_text_credentials
from farna.db.crud.run import CAPACITY_MARKERS
from farna.db.models.error_event import (
    ATTRIBUTION_ORGANISATION,
    ATTRIBUTION_UNATTRIBUTED,
    ErrorEvent,
    UnattributedErrorAggregate,
)
from farna.db.models.error_group import ErrorGroup
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.trigger_event import TriggerEvent

UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS = 60
MAX_UNATTRIBUTED_ERROR_AGGREGATES = 1000
UNATTRIBUTED_WRITE_LOCK_NAMESPACE = "farna:unattributed_error"
_UUID_SEGMENT_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_LONG_HEX_SEGMENT_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def unattributed_window_start(now: datetime) -> datetime:
    epoch = int(_as_utc(now).timestamp())
    bucket = epoch - (epoch % UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS)
    return datetime.fromtimestamp(bucket, tz=UTC)


def unattributed_route_key(route: str) -> str:
    normalised = _UUID_SEGMENT_RE.sub("{id}", route)
    return _LONG_HEX_SEGMENT_RE.sub("{id}", normalised)


def unattributed_dedupe_key(route: str, status_code: int, error_class: str) -> str:
    raw = f"{unattributed_route_key(route)}|{status_code}|{error_class}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _dialect_insert(session: Any, model: Any) -> Any:
    if _is_postgres_session(session):
        return pg_insert(model)
    return sqlite_insert(model)


async def create_error_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    fingerprint: str,
    level: str,
    message: str,
    source: str,
    stacktrace: str | None = None,
    context_json: dict[str, Any] | None = None,
    environment: str | None = None,
    version: str | None = None,
    attribution: str | None = None,
) -> ErrorEvent:
    scrubbed_context: dict[str, Any] | None = None
    if context_json is not None:
        scrubbed_context, _changed = scrub_credentials(context_json, sentinel=REDACTED_VALUE, scrub_keys=True)
    effective_attribution = attribution
    if effective_attribution is None:
        effective_attribution = ATTRIBUTION_UNATTRIBUTED if org_id is None else ATTRIBUTION_ORGANISATION
    event = ErrorEvent(
        organisation_id=org_id,
        fingerprint=fingerprint,
        level=level,
        message=scrub_text_credentials(message) or "",
        source=source,
        stacktrace=scrub_text_credentials(stacktrace),
        context_json=scrubbed_context,
        environment=environment,
        version=version,
        attribution=effective_attribution,
    )
    session.add(event)
    await session.flush()
    return event


def _is_postgres_session(session: Any) -> bool:
    dialect_name = getattr(getattr(getattr(session, "bind", None), "dialect", None), "name", "")
    return bool(dialect_name == "postgresql")


def unattributed_write_lock_key(dedupe_key: str) -> int:
    digest = hashlib.sha256(f"{UNATTRIBUTED_WRITE_LOCK_NAMESPACE}:{dedupe_key}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _lock_unattributed_writes(session: Any, dedupe_key: str) -> None:
    if _is_postgres_session(session):
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": unattributed_write_lock_key(dedupe_key)})


async def _evict_unattributed_aggregates(session: AsyncSession, claimed_id: uuid.UUID, excess: int) -> None:
    if excess <= 0:
        return
    oldest_ids = (
        select(UnattributedErrorAggregate.id)
        .where(UnattributedErrorAggregate.id != claimed_id)
        .order_by(
            case((UnattributedErrorAggregate.event_id.is_(None), 0), else_=1),
            UnattributedErrorAggregate.updated_at.asc(),
            UnattributedErrorAggregate.id.asc(),
        )
        .limit(excess)
    )
    await session.execute(delete(UnattributedErrorAggregate).where(UnattributedErrorAggregate.id.in_(oldest_ids)))


async def record_unattributed_error(
    session: AsyncSession,
    *,
    route: str,
    status_code: int,
    error_class: str,
    message: str,
    method: str | None = None,
    stacktrace: str | None = None,
    context_json: dict[str, Any] | None = None,
    level: str = "error",
    source: str = "backend",
    environment: str | None = None,
    version: str | None = None,
    now: datetime | None = None,
) -> UnattributedErrorAggregate | None:
    observed_at = _as_utc(now or datetime.now(UTC))
    safe_route = unattributed_route_key(route or "unknown")[:512]
    safe_error_class = (error_class or "Exception")[:255]
    window_start = unattributed_window_start(observed_at)
    dedupe_key = unattributed_dedupe_key(safe_route, status_code, safe_error_class)
    await _lock_unattributed_writes(session, dedupe_key)

    claim_stmt = (
        _dialect_insert(session, UnattributedErrorAggregate)
        .values(
            id=uuid.uuid4(),
            dedupe_key=dedupe_key,
            route=safe_route,
            status_code=status_code,
            error_class=safe_error_class,
            window_start=window_start,
            occurrence_count=1,
            first_seen=observed_at,
            last_seen=observed_at,
            created_at=observed_at,
            updated_at=observed_at,
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(UnattributedErrorAggregate.id)
    )
    claimed_id = (await session.execute(claim_stmt)).scalar_one_or_none()

    if claimed_id is not None:
        aggregate_count = await session.scalar(select(func.count(UnattributedErrorAggregate.id)))
        await _evict_unattributed_aggregates(session, claimed_id, (aggregate_count or 0) - MAX_UNATTRIBUTED_ERROR_AGGREGATES)
        event_context = dict(context_json or {})
        event_context.setdefault("route", safe_route)
        if method is not None:
            event_context.setdefault("method", method)
        event_context.setdefault("status_code", status_code)
        event_context.setdefault("error_class", safe_error_class)
        event = await create_error_event(
            session=session,
            org_id=None,
            fingerprint=dedupe_key,
            level=level,
            message=message or f"Unattributed error on {safe_route}",
            source=source,
            stacktrace=stacktrace,
            context_json=event_context,
            environment=environment,
            version=version,
            attribution=ATTRIBUTION_UNATTRIBUTED,
        )
        await session.execute(update(UnattributedErrorAggregate).where(UnattributedErrorAggregate.id == claimed_id).values(event_id=event.id, updated_at=observed_at))
        query = select(UnattributedErrorAggregate).where(UnattributedErrorAggregate.id == claimed_id)
        aggregate = await session.scalar(query.execution_options(populate_existing=True))
        if aggregate is None:
            raise RuntimeError("unattributed error aggregate row missing after upsert")
        return aggregate

    existing = await session.scalar(select(UnattributedErrorAggregate).where(UnattributedErrorAggregate.dedupe_key == dedupe_key).execution_options(populate_existing=True))
    if existing is None:
        raise RuntimeError("unattributed error aggregate row missing after upsert")
    existing_window_start = _as_utc(existing.window_start)
    existing_first_seen = _as_utc(existing.first_seen)
    existing_last_seen = _as_utc(existing.last_seen)
    existing_updated_at = _as_utc(existing.updated_at)
    if window_start <= existing_window_start:
        existing.occurrence_count += 1
        existing.last_seen = max(existing_last_seen, observed_at)
        existing.updated_at = max(existing_updated_at, observed_at)
    else:
        existing.window_start = window_start
        existing.occurrence_count = 1
        existing.first_seen = max(existing_first_seen, observed_at)
        existing.last_seen = max(existing_last_seen, observed_at, existing.first_seen)
        existing.updated_at = max(existing_updated_at, observed_at)
    return existing


def _unattributed_events_query() -> Any:
    return (
        select(UnattributedErrorAggregate, ErrorEvent)
        .join(ErrorEvent, ErrorEvent.id == UnattributedErrorAggregate.event_id)
        .where(
            ErrorEvent.attribution == ATTRIBUTION_UNATTRIBUTED,
            ErrorEvent.organisation_id.is_(None),
        )
    )


async def list_unattributed_errors(
    session: AsyncSession,
    *,
    route: str | None = None,
    error_class: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[tuple[UnattributedErrorAggregate, ErrorEvent]]:
    q = _unattributed_events_query()
    if route is not None:
        q = q.where(UnattributedErrorAggregate.route == unattributed_route_key(route))
    if error_class is not None:
        q = q.where(UnattributedErrorAggregate.error_class == error_class)
    q = q.order_by(UnattributedErrorAggregate.last_seen.desc(), UnattributedErrorAggregate.id).offset(offset).limit(limit)
    result = await session.execute(q)
    return [(row[0], row[1]) for row in result.all()]


async def count_unattributed_errors(
    session: AsyncSession,
    *,
    route: str | None = None,
    error_class: str | None = None,
) -> int:
    q = (
        select(func.count(UnattributedErrorAggregate.id))
        .select_from(UnattributedErrorAggregate)
        .join(ErrorEvent, ErrorEvent.id == UnattributedErrorAggregate.event_id)
        .where(
            ErrorEvent.attribution == ATTRIBUTION_UNATTRIBUTED,
            ErrorEvent.organisation_id.is_(None),
        )
    )
    if route is not None:
        q = q.where(UnattributedErrorAggregate.route == unattributed_route_key(route))
    if error_class is not None:
        q = q.where(UnattributedErrorAggregate.error_class == error_class)
    result = await session.execute(q)
    return result.scalar_one() or 0


async def get_unattributed_error(
    session: AsyncSession,
    *,
    aggregate_id: uuid.UUID,
) -> tuple[UnattributedErrorAggregate, ErrorEvent] | None:
    q = _unattributed_events_query().where(UnattributedErrorAggregate.id == aggregate_id)
    result = await session.execute(q)
    row = result.first()
    if row is None:
        return None
    return (row[0], row[1])


async def get_error_group_by_fingerprint(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    fingerprint: str,
) -> ErrorGroup | None:
    result = await session.execute(
        select(ErrorGroup).where(
            ErrorGroup.organisation_id == org_id,
            ErrorGroup.fingerprint == fingerprint,
        )
    )
    return result.scalar_one_or_none()


async def upsert_error_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    fingerprint: str,
    level: str,
    sample_event_id: uuid.UUID | None = None,
) -> ErrorGroup:
    result = await session.execute(
        select(ErrorGroup)
        .where(
            ErrorGroup.organisation_id == org_id,
            ErrorGroup.fingerprint == fingerprint,
        )
        # ErrorGroup.sample_event is lazy="joined", so this SELECT emits a LEFT
        # OUTER JOIN to error_events. Unqualified FOR UPDATE would try to lock
        # the nullable (right) side of that outer join, which Postgres rejects
        # with FeatureNotSupportedError. Lock only the error_groups row.
        .with_for_update(of=ErrorGroup)
    )
    group = result.scalar_one_or_none()
    if group is None:
        group = ErrorGroup(
            organisation_id=org_id,
            fingerprint=fingerprint,
            level_peak=level,
            sample_event_id=sample_event_id,
        )
        session.add(group)
        await session.flush()
        group.count = 1
    else:
        group.count += 1
        group.last_seen = datetime.now(UTC)
        level_rank = {"warning": 0, "error": 1, "critical": 2}
        if level_rank.get(level, 0) > level_rank.get(group.level_peak, -1):
            group.level_peak = level
        if sample_event_id is not None:
            group.sample_event_id = sample_event_id
    await session.flush()
    return group


async def get_error_groups(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    status: str | None = None,
    level: str | None = None,
    source: str | None = None,
    environment: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ErrorGroup]:
    q = select(ErrorGroup).where(ErrorGroup.organisation_id == org_id)

    if status is not None:
        q = q.where(ErrorGroup.status == status)
    if level is not None:
        q = q.where(ErrorGroup.level_peak == level)

    has_event_filters = source is not None or environment is not None or search is not None
    if has_event_filters:
        event_sub = select(ErrorEvent.fingerprint).where(
            ErrorEvent.organisation_id == org_id,
        )
        if source is not None:
            event_sub = event_sub.where(ErrorEvent.source == source)
        if environment is not None:
            event_sub = event_sub.where(ErrorEvent.environment == environment)
        if search is not None:
            event_sub = event_sub.where(ErrorEvent.message.ilike(f"%{search}%"))
        q = q.where(ErrorGroup.fingerprint.in_(event_sub))

    q = q.order_by(ErrorGroup.last_seen.desc()).offset(offset).limit(limit)
    try:
        result = await session.execute(q)
        return list(result.scalars().all())
    except ProgrammingError:
        return []


async def count_error_groups(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    status: str | None = None,
    level: str | None = None,
    source: str | None = None,
    environment: str | None = None,
    search: str | None = None,
) -> int:
    q = select(func.count(ErrorGroup.id)).where(ErrorGroup.organisation_id == org_id)

    if status is not None:
        q = q.where(ErrorGroup.status == status)
    if level is not None:
        q = q.where(ErrorGroup.level_peak == level)

    has_event_filters = source is not None or environment is not None or search is not None
    if has_event_filters:
        event_sub = select(ErrorEvent.fingerprint).where(
            ErrorEvent.organisation_id == org_id,
        )
        if source is not None:
            event_sub = event_sub.where(ErrorEvent.source == source)
        if environment is not None:
            event_sub = event_sub.where(ErrorEvent.environment == environment)
        if search is not None:
            event_sub = event_sub.where(ErrorEvent.message.ilike(f"%{search}%"))
        q = q.where(ErrorGroup.fingerprint.in_(event_sub))

    try:
        result = await session.execute(q)
        return result.scalar_one() or 0
    except ProgrammingError:
        return 0


async def get_error_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
) -> ErrorGroup | None:
    result = await session.execute(
        select(ErrorGroup).where(
            ErrorGroup.organisation_id == org_id,
            ErrorGroup.id == group_id,
        )
    )
    return result.scalar_one_or_none()


async def get_error_events_by_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[ErrorEvent]:
    group = await get_error_group(session=session, org_id=org_id, group_id=group_id)
    if group is None:
        return []

    q = (
        select(ErrorEvent)
        .where(
            ErrorEvent.organisation_id == org_id,
            ErrorEvent.fingerprint == group.fingerprint,
        )
        .order_by(ErrorEvent.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await session.execute(q)
    return list(result.scalars().all())


async def count_error_events_by_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
) -> int:
    group = await get_error_group(session=session, org_id=org_id, group_id=group_id)
    if group is None:
        return 0

    q = select(func.count(ErrorEvent.id)).where(
        ErrorEvent.organisation_id == org_id,
        ErrorEvent.fingerprint == group.fingerprint,
    )
    result = await session.execute(q)
    return result.scalar_one() or 0


async def update_error_group(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    status: str | None = None,
    assigned_to: uuid.UUID | None = None,
) -> ErrorGroup:
    group = await get_error_group(session=session, org_id=org_id, group_id=group_id)
    if group is None:
        raise ValueError("ErrorGroup not found")

    if status is not None:
        group.status = status
        if status == "resolved":
            group.resolved_at = datetime.now(UTC)
            await _mark_group_events_resolved(session, org_id, group.fingerprint)
    if assigned_to is not None:
        group.assigned_to = assigned_to

    await session.flush()
    return group


async def _mark_group_events_resolved(
    session: AsyncSession,
    org_id: uuid.UUID,
    fingerprint: str,
) -> None:
    """Propagate a group resolution to its events.

    Events already in a terminal state (``resolved``/``archived``) keep their
    existing state; only ``new``/``acknowledged`` events are transitioned so the
    group's events reflect the same resolution timestamp.
    """
    now = datetime.now(UTC)
    await session.execute(
        update(ErrorEvent)
        .where(
            ErrorEvent.organisation_id == org_id,
            ErrorEvent.fingerprint == fingerprint,
            ErrorEvent.status.in_(("new", "acknowledged")),
        )
        .values(status="resolved", resolved_at=now)
    )


def scheduler_starvation_age_anchor() -> Any:
    """The per-run starvation age anchor expression (FAR-604).

    ``COALESCE(MIN(trigger_events.received_at), runs.created_at)`` — the run's
    EARLIEST trigger-event receipt, falling back to ``created_at`` when no
    trigger event exists (manual runs). NOT ``created_at`` alone: a capacity
    coalescing re-delivery refreshes the pending run's ``created_at`` on the
    dispatcher's short re-dispatch cadence, which would reset a
    ``created_at``-keyed age every cycle (a days-long wedge would read as
    minutes old and the starvation banner would flap). Trigger-event receipts
    are immutable per delivery, so ``MIN(received_at)`` is the true first-seen
    instant.

    Exposed as a module function so tests can pin the anchor's shape (the
    trigger-event join must not regress to a ``created_at``-only key).
    """
    earliest_receipt = select(func.min(TriggerEvent.received_at)).where(TriggerEvent.run_id == Run.id).scalar_subquery()
    return func.coalesce(earliest_receipt, Run.created_at)


async def get_scheduler_starvation_pipelines(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    threshold: datetime,
) -> list[Any]:
    """Aggregate the org's capacity-starved pipelines (FAR-604).

    A pipeline is starved when it has unstarted pending runs
    (``status='pending'``, ``started_at IS NULL``) carrying a capacity marker
    in ``error_code`` (the SAME canonical ``CAPACITY_MARKERS`` the capacity
    sweep / dispatcher reconcile key on) whose age anchor is older than
    *threshold*. The age anchor is the run's earliest trigger-event receipt
    (see :func:`scheduler_starvation_age_anchor`) — ``created_at`` alone is
    reset by coalescing re-deliveries. One row per starved pipeline (bounded
    by the org's pipeline count); rows carry ``(pipeline_id, pipeline_name,
    pending_count, oldest_anchor)``. The caller owns RLS pinning and error
    mapping.
    """
    anchor = scheduler_starvation_age_anchor()
    stmt = (
        select(
            Run.pipeline_id,
            Pipeline.name.label("pipeline_name"),
            func.count(Run.id).label("pending_count"),
            func.min(anchor).label("oldest_created_at"),
        )
        .outerjoin(Pipeline, Pipeline.id == Run.pipeline_id)
        .where(
            Run.organisation_id == org_id,
            Run.status == "pending",
            Run.started_at.is_(None),
            Run.error_code.in_(CAPACITY_MARKERS),
            anchor < threshold,
        )
        .group_by(Run.pipeline_id, Pipeline.name)
        .order_by(func.min(anchor).asc())
    )
    rows = (await session.execute(stmt)).all()
    return list(rows)
