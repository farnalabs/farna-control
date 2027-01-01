"""Authenticated runtime tool-event ingest.

Every accepted event is ``reported`` provenance (``PROVENANCE_REPORTED``) and
stamped ``witnessed_via: <runtime-label>/plugin@<hash>`` (the plugin reports its
runtime label as ``runtime@version``; the request validates the joint length
against the 255-character column). It is never
``observed``, never ``attested``, and is never an input to guardrail
enforcement or seam coverage: no mechanism can prove the event came from our
plugin, because the hook executes inside the runtime's process, in the agent's
address space, under the agent's uid. Anything the plugin can read a
prompt-injected agent can read and replay; a per-run HMAC embedded in the
plugin authenticates "a process that read our file", not the plugin; a unix
socket is unavailable on E2B; a per-run loopback port is obscurity and not even
reachable on E2B. What is attainable is per-run attribution, revocation and
replay resistance, which the per-run runner credential already provides.

Failed authentication and rejected events fail closed on the EVENT, never on
the run: the event is dropped, audited, and counted, and sustained rejection
marks the per-run stream ``unavailable`` as a reported fact with a notifier
alert. A periodic absence sweep marks existing per-run streams whose non-terminal
run has no accepted event within the absence window (default 1800 seconds,
``TOOL_EVENT_STREAM_ABSENCE_WINDOW_SECONDS``) as unavailable (audit and notifier
once). A stream exists only once the run first contacts ingest (an accepted
event or a post-permission-floor rejection); a run whose plugin never contacts
ingest has no stream row and is not swept or marked. An in-event elapsed-time
check is deliberately absent so a healthy stream that resumes after a quiet
spell is not false-positived. The node is never failed.

The stream availability state machine
-------------------------------------
``available`` (``RunToolEventStream.unavailable is False``) is the initial
state. A stream transitions to ``unavailable`` on either a genuine rejection
threshold (``UNAVAILABLE_REASON_REJECTION_THRESHOLD``) or the absence sweep
(``UNAVAILABLE_REASON_ABSENCE_WINDOW``); that transition writes one
``guardrail.tool_event_stream_unavailable`` audit record and dispatches one
best-effort notifier alert. While the stream is already unavailable, another
rejection or sweep observation is a no-op: audit and notification happen once
per transition, never once per observation.

A later ACCEPTED event (a new event, never a duplicate replay) recovers the
stream: ``unavailable`` is cleared, its reason/at fields are cleared, the
rejection counter resets so the rejection threshold is a sustained streak
rather than a single post-recovery rejection, and one
``guardrail.tool_event_stream_recovered`` audit record is written. Because the
recovered stream has ``unavailable=False`` and a fresh ``last_accepted_at``,
a subsequent quiet spell can legitimately transition it to unavailable again
with a new audit record and a new notification. An absent stream cannot be
recovered without a new accepted event, so a one-off quiet spell is never
permanent.

The notifier alert is best-effort after commit, so a failed or budget-skipped
alert is surfaced in the sweep's ``notify_failed`` count and the audit record
remains.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.core.audit_logger import append_audit_event
from farna.core.guardrails.action_descriptor import ActionDescriptor
from farna.core.notifier import EVENT_TOOL_EVENT_STREAM_UNAVAILABLE
from farna.core.provenance import PROVENANCE_REPORTED
from farna.db.models.run import TERMINAL_STATUSES, Run
from farna.db.models.run_tool_event import RunToolEvent, RunToolEventStream

_log = logging.getLogger(__name__)

TOOL_EVENT_REJECTION_THRESHOLD: int = 5
TOOL_EVENT_STREAM_ABSENCE_WINDOW_SECONDS: int = 1800
TOOL_EVENT_NOTIFY_TIMEOUT_SECONDS: float = 5.0
TOOL_EVENT_ABSENCE_SWEEP_BATCH_SIZE: int = 200
TOOL_EVENT_ABSENCE_SWEEP_BUDGET_SECONDS: float = 30.0
TOOL_EVENT_AUTH_REJECTION_AUDIT_ROUTE: str = "/api/v1/runs/{run_id}/tool-events"

TOOL_EVENT_REJECTED_AUDIT_EVENT: str = "guardrail.tool_event_rejected"
TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT: str = "guardrail.tool_event_stream_unavailable"
TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT: str = "guardrail.tool_event_stream_recovered"

UNAVAILABLE_REASON_REJECTION_THRESHOLD: str = "rejection_threshold"
UNAVAILABLE_REASON_ABSENCE_WINDOW: str = "absence_window"

REJECTION_REASON_RUN_NOT_FOUND: str = "run_not_found"
REJECTION_REASON_RUN_TERMINAL: str = "run_terminal"
REJECTION_REASON_OUT_OF_ORDER: str = "out_of_order"

EventStatus = Literal["accepted", "duplicate", "rejected"]


@dataclass(frozen=True)
class RejectionRecord:
    reason: str
    rejected_count: int
    unavailable_transitioned: bool
    unavailable_reason: str | None


@dataclass(frozen=True)
class ToolEventOutcome:
    status: EventStatus
    call_id: str
    seq: int
    provenance: str
    witnessed_via: str
    stream_unavailable: bool
    http_status: int
    reason: str | None
    rejected_count: int
    unavailable_transitioned: bool
    unavailable_reason: str | None


def build_witnessed_via(runtime: str, plugin_hash: str) -> str:
    """Build the reported channel stamp from the plugin's ``runtime@version`` label and hash."""
    return f"{runtime}/plugin@{plugin_hash}"


async def _get_locked_stream(session: AsyncSession, *, org_id: uuid.UUID, run_id: uuid.UUID) -> RunToolEventStream:
    statement = select(RunToolEventStream).where(RunToolEventStream.organisation_id == org_id, RunToolEventStream.run_id == run_id).with_for_update()
    stream = (await session.execute(statement)).scalar_one_or_none()
    if stream is not None:
        return stream
    await session.execute(pg_insert(RunToolEventStream).values(organisation_id=org_id, run_id=run_id, last_seq=0, accepted_count=0, rejected_count=0, unavailable=False).on_conflict_do_nothing(index_elements=["run_id"]))
    stream = (await session.execute(statement)).scalar_one_or_none()
    if stream is None:
        _log.error("guardrail.tool_event_stream_create_failed", extra={"run_id": str(run_id)})
        raise RuntimeError("tool_event_stream_create_failed")
    return stream


async def _mark_unavailable(
    session: AsyncSession,
    stream: RunToolEventStream,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str,
    now: datetime,
) -> bool:
    if stream.unavailable:
        return False
    stream.unavailable = True
    stream.unavailable_reason = reason
    stream.unavailable_at = now
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT,
        resource_type="run",
        resource_id=run_id,
        payload_json={
            "run_id": str(run_id),
            "reason": reason,
            "rejected_count": stream.rejected_count,
            "accepted_count": stream.accepted_count,
            "provenance": PROVENANCE_REPORTED,
            "stream_state": "unavailable",
            "unavailable_at": _aware(stream.unavailable_at).isoformat(),
        },
    )
    return True


async def _mark_recovered(
    session: AsyncSession,
    stream: RunToolEventStream,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    now: datetime,
) -> bool:
    """Recover an unavailable stream after a genuinely accepted event.

    The rejection streak resets with the recovery so one rejection after a
    recovered event cannot immediately re-trip the threshold. A subsequent
    quiet spell can transition the stream unavailable again as a new genuine
    transition (new audit record and notification).
    """
    if not stream.unavailable:
        return False
    previous_reason = stream.unavailable_reason
    stream.unavailable = False
    stream.unavailable_reason = None
    stream.unavailable_at = None
    stream.rejected_count = 0
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT,
        resource_type="run",
        resource_id=run_id,
        payload_json={
            "run_id": str(run_id),
            "previous_reason": previous_reason,
            "rejected_count": stream.rejected_count,
            "accepted_count": stream.accepted_count,
            "provenance": PROVENANCE_REPORTED,
            "stream_state": "available",
            "recovered_at": _aware(now).isoformat(),
        },
    )
    return True


async def _append_rejection_audit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str,
    call_id: str | None,
    rejected_count: int,
    rejected_at: datetime,
) -> None:
    payload: dict[str, Any] = {
        "run_id": str(run_id),
        "reason": reason,
        "rejected_count": rejected_count,
        "rejected_at": _aware(rejected_at).isoformat(),
    }
    if call_id is not None:
        payload["call_id"] = call_id
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=TOOL_EVENT_REJECTED_AUDIT_EVENT,
        resource_type="run",
        resource_id=run_id,
        payload_json=payload,
    )


async def _apply_rejection(
    session: AsyncSession,
    stream: RunToolEventStream,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str,
    call_id: str | None,
    now: datetime,
) -> RejectionRecord:
    stream.rejected_count += 1
    stream.last_rejected_at = now
    await _append_rejection_audit(
        session,
        org_id=org_id,
        run_id=run_id,
        reason=reason,
        call_id=call_id,
        rejected_count=stream.rejected_count,
        rejected_at=stream.last_rejected_at,
    )
    transitioned = False
    if stream.rejected_count >= TOOL_EVENT_REJECTION_THRESHOLD:
        transitioned = await _mark_unavailable(
            session,
            stream,
            org_id=org_id,
            run_id=run_id,
            reason=UNAVAILABLE_REASON_REJECTION_THRESHOLD,
            now=now,
        )
    return RejectionRecord(
        reason=reason,
        rejected_count=stream.rejected_count,
        unavailable_transitioned=transitioned,
        unavailable_reason=stream.unavailable_reason,
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _rejected_outcome(
    *,
    http_status: int,
    call_id: str,
    seq: int,
    witnessed_via: str,
    stream_unavailable: bool,
    rejection: RejectionRecord,
) -> ToolEventOutcome:
    return ToolEventOutcome(
        status="rejected",
        call_id=call_id,
        seq=seq,
        provenance=PROVENANCE_REPORTED,
        witnessed_via=witnessed_via,
        stream_unavailable=stream_unavailable,
        http_status=http_status,
        reason=rejection.reason,
        rejected_count=rejection.rejected_count,
        unavailable_transitioned=rejection.unavailable_transitioned,
        unavailable_reason=rejection.unavailable_reason,
    )


async def _duplicate_exists(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    call_id: str,
    direction: str,
) -> bool:
    statement = select(RunToolEvent.id).where(
        RunToolEvent.organisation_id == org_id,
        RunToolEvent.run_id == run_id,
        RunToolEvent.call_id == call_id,
        RunToolEvent.direction == direction,
    )
    return (await session.execute(statement)).scalar_one_or_none() is not None


async def ingest_tool_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    descriptor: ActionDescriptor,
    call_id: str,
    seq: int,
    plugin_hash: str,
    now: datetime | None = None,
) -> ToolEventOutcome:
    """Accept, collapse or reject one reported tool event inside the caller's transaction."""
    current = now if now is not None else datetime.now(UTC)
    witnessed_via = build_witnessed_via(descriptor.runtime, plugin_hash)
    run_status = (await session.execute(select(Run.status).where(Run.id == run_id, Run.organisation_id == org_id))).scalar_one_or_none()
    if run_status is None:
        rejection = RejectionRecord(
            reason=REJECTION_REASON_RUN_NOT_FOUND,
            rejected_count=0,
            unavailable_transitioned=False,
            unavailable_reason=None,
        )
        return _rejected_outcome(
            http_status=404,
            call_id=call_id,
            seq=seq,
            witnessed_via=witnessed_via,
            stream_unavailable=False,
            rejection=rejection,
        )
    stream = await _get_locked_stream(session, org_id=org_id, run_id=run_id)
    if run_status in TERMINAL_STATUSES:
        rejection = await _apply_rejection(
            session,
            stream,
            org_id=org_id,
            run_id=run_id,
            reason=REJECTION_REASON_RUN_TERMINAL,
            call_id=call_id,
            now=current,
        )
        return _rejected_outcome(
            http_status=409,
            call_id=call_id,
            seq=seq,
            witnessed_via=witnessed_via,
            stream_unavailable=stream.unavailable,
            rejection=rejection,
        )
    if await _duplicate_exists(
        session,
        org_id=org_id,
        run_id=run_id,
        call_id=call_id,
        direction=descriptor.direction,
    ):
        return ToolEventOutcome(
            status="duplicate",
            call_id=call_id,
            seq=seq,
            provenance=PROVENANCE_REPORTED,
            witnessed_via=witnessed_via,
            stream_unavailable=stream.unavailable,
            http_status=200,
            reason=None,
            rejected_count=stream.rejected_count,
            unavailable_transitioned=False,
            unavailable_reason=None,
        )
    if seq <= stream.last_seq:
        rejection = await _apply_rejection(
            session,
            stream,
            org_id=org_id,
            run_id=run_id,
            reason=REJECTION_REASON_OUT_OF_ORDER,
            call_id=call_id,
            now=current,
        )
        return _rejected_outcome(
            http_status=409,
            call_id=call_id,
            seq=seq,
            witnessed_via=witnessed_via,
            stream_unavailable=stream.unavailable,
            rejection=rejection,
        )
    event = RunToolEvent(
        organisation_id=org_id,
        run_id=run_id,
        call_id=call_id,
        direction=descriptor.direction,
        seq=seq,
        seam=descriptor.seam,
        runtime=descriptor.runtime,
        tool=descriptor.tool,
        kind=str(descriptor.kind),
        subject=descriptor.subject,
        args_json=dict(descriptor.args),
        provenance=PROVENANCE_REPORTED,
        witnessed_via=witnessed_via,
        received_at=current,
    )
    session.add(event)
    stream.last_seq = seq
    stream.accepted_count += 1
    stream.last_accepted_at = current
    await _mark_recovered(session, stream, org_id=org_id, run_id=run_id, now=current)
    await session.flush()
    return ToolEventOutcome(
        status="accepted",
        call_id=call_id,
        seq=seq,
        provenance=PROVENANCE_REPORTED,
        witnessed_via=witnessed_via,
        stream_unavailable=stream.unavailable,
        http_status=200,
        reason=None,
        rejected_count=stream.rejected_count,
        unavailable_transitioned=False,
        unavailable_reason=None,
    )


async def record_auth_rejection(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str,
    now: datetime | None = None,
) -> RejectionRecord | None:
    """Count and audit one rejected credential attempt against an existing run."""
    current = now if now is not None else datetime.now(UTC)
    run_exists = (await session.execute(select(Run.id).where(Run.id == run_id, Run.organisation_id == org_id))).scalar_one_or_none()
    if run_exists is None:
        return None
    stream = await _get_locked_stream(session, org_id=org_id, run_id=run_id)
    return await _apply_rejection(
        session,
        stream,
        org_id=org_id,
        run_id=run_id,
        reason=reason,
        call_id=None,
        now=current,
    )


async def record_unauthenticated_auth_rejection(
    *,
    run_id: uuid.UUID,
    reason: str,
    now: datetime | None = None,
) -> bool:
    """Persist a throttled system-level record for an unauthenticated/401 attempt.

    No tenant is resolvable on this path, so the record must never write into
    the target run's organisation. It rides the unattributed pre-auth error
    path (``unattributed_error_aggregates``), which is durable, deduplicated
    per (route, status, error class), suppressed in-process for a short window,
    bounded by a global admission window, and capped in row count — so a flood
    cannot grow storage without bound. Best-effort: a persistence failure is
    logged and returns False without changing the 401.
    """
    from farna.core.logging_config import UnattributedErrorPayload, persist_unattributed_error

    observed_at = now if now is not None else datetime.now(UTC)
    try:
        return await persist_unattributed_error(
            logger=_log,
            metric_event="tool_event.auth_rejection_audit_metric_failed",
            failure_event="tool_event.auth_rejection_audit_failed",
            outer_failure_event="tool_event.auth_rejection_audit_outer_failed",
            capacity_event="tool_event.auth_rejection_audit_capacity_exhausted",
            payload=UnattributedErrorPayload(
                route=TOOL_EVENT_AUTH_REJECTION_AUDIT_ROUTE,
                status_code=401,
                error_class=f"ToolEventAuthRejection.{reason}",
                message=f"Tool-event ingest authentication rejected: {reason}",
                method="POST",
                context_json={
                    "reason": reason,
                    "run_id": str(run_id),
                    "observed_at": _aware(observed_at).isoformat(),
                },
                level="warning",
                source="backend",
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("tool_event.auth_rejection_audit_failed", extra={"run_id": str(run_id), "reason": reason}, exc_info=True)
        return False


async def _sweep_org_ids(factory: Any) -> list[uuid.UUID]:
    from farna.db.models.organisation import Organisation

    async with factory() as session, session.begin():
        return list((await session.execute(select(Organisation.id))).scalars())


async def _scan_org_absence(
    factory: Any,
    *,
    org_id: uuid.UUID,
    cutoff: datetime,
    batch_size: int,
    now: datetime,
    deadline: float,
) -> tuple[int, list[tuple[uuid.UUID, int]]]:
    from farna.core.cron_helpers import _bound_org
    from farna.db.rls import set_rls_org

    scanned = 0
    transitioned: list[tuple[uuid.UUID, int]] = []
    async with _bound_org(org_id), factory() as session, session.begin():
        await set_rls_org(session, org_id)
        stale_expression = or_(
            and_(RunToolEventStream.last_accepted_at.is_not(None), RunToolEventStream.last_accepted_at <= cutoff),
            and_(RunToolEventStream.last_accepted_at.is_(None), RunToolEventStream.created_at <= cutoff),
        )
        streams = list(
            (
                await session.execute(
                    select(RunToolEventStream)
                    .join(Run, Run.id == RunToolEventStream.run_id)
                    .where(
                        RunToolEventStream.organisation_id == org_id,
                        RunToolEventStream.unavailable.is_(False),
                        Run.status.not_in(sorted(TERMINAL_STATUSES)),
                        stale_expression,
                    )
                    .order_by(RunToolEventStream.created_at, RunToolEventStream.run_id)
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        for stream in streams:
            if time.monotonic() > deadline:
                break
            scanned += 1
            if await _mark_unavailable(
                session,
                stream,
                org_id=org_id,
                run_id=stream.run_id,
                reason=UNAVAILABLE_REASON_ABSENCE_WINDOW,
                now=now,
            ):
                transitioned.append((stream.run_id, stream.rejected_count))
    return scanned, transitioned


async def _notify_transitioned_streams(
    *,
    engine: AsyncEngine | None,
    org_id: uuid.UUID,
    transitioned: list[tuple[uuid.UUID, int]],
    notifier: Any,
    deadline: float,
    results: dict[str, int],
) -> None:
    for run_id, rejected_count in transitioned:
        if time.monotonic() > deadline:
            results["notify_failed"] += 1
            continue
        alerted = await dispatch_stream_unavailable_alert(
            engine=engine,
            org_id=org_id,
            run_id=run_id,
            reason=UNAVAILABLE_REASON_ABSENCE_WINDOW,
            rejected_count=rejected_count,
            notifier=notifier,
        )
        if alerted:
            results["notified"] += 1
        else:
            results["notify_failed"] += 1


async def sweep_tool_event_stream_absence(
    factory: Any,
    *,
    now: datetime | None = None,
    batch_size: int = TOOL_EVENT_ABSENCE_SWEEP_BATCH_SIZE,
    budget_seconds: float = TOOL_EVENT_ABSENCE_SWEEP_BUDGET_SECONDS,
    notifier: Any = None,
    engine: AsyncEngine | None = None,
) -> dict[str, int]:
    """Mark stale non-terminal tool-event streams unavailable as a reported fact."""
    from farna.settings import get_settings

    current = now if now is not None else datetime.now(UTC)
    absence_window_seconds = get_settings().tool_event_stream_absence_window_seconds
    cutoff = current - timedelta(seconds=absence_window_seconds)
    deadline = time.monotonic() + budget_seconds
    results = {"scanned": 0, "marked": 0, "notified": 0, "notify_failed": 0, "errors": 0}
    try:
        org_ids = await _sweep_org_ids(factory)
        for org_id in org_ids:
            if time.monotonic() > deadline:
                break
            try:
                scanned, transitioned = await _scan_org_absence(
                    factory,
                    org_id=org_id,
                    cutoff=cutoff,
                    batch_size=batch_size,
                    now=current,
                    deadline=deadline,
                )
                results["scanned"] += scanned
                results["marked"] += len(transitioned)
                await _notify_transitioned_streams(
                    engine=engine,
                    org_id=org_id,
                    transitioned=transitioned,
                    notifier=notifier,
                    deadline=deadline,
                    results=results,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                results["errors"] += 1
                _log.warning("guardrail.tool_event_stream_absence_sweep_org_failed", extra={"org_id": str(org_id)}, exc_info=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        results["errors"] += 1
        _log.warning("guardrail.tool_event_stream_absence_sweep_failed", exc_info=True)
    return results


def _build_notifier(engine: AsyncEngine | None) -> Any:
    if engine is None:
        return None
    from farna.core.notifier import Notifier
    from farna.settings import get_settings

    return Notifier(engine, get_settings().fernet_key)


async def dispatch_stream_unavailable_alert(
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str,
    rejected_count: int,
    engine: AsyncEngine | None = None,
    notifier: Any = None,
) -> bool:
    """Best-effort notifier alert for a stream marked unavailable."""
    try:
        target = notifier if notifier is not None else _build_notifier(engine)
        if target is None:
            return False
        payload = {
            "run_id": str(run_id),
            "reason": reason,
            "rejected_count": rejected_count,
            "provenance": PROVENANCE_REPORTED,
        }
        await asyncio.wait_for(
            target.dispatch_event(org_id, EVENT_TOOL_EVENT_STREAM_UNAVAILABLE, payload),
            timeout=TOOL_EVENT_NOTIFY_TIMEOUT_SECONDS,
        )
        return True
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        _log.warning("guardrail.tool_event_stream_unavailable_notify_timeout", extra={"run_id": str(run_id)})
        return False
    except Exception:
        _log.warning("guardrail.tool_event_stream_unavailable_notify_failed", extra={"run_id": str(run_id)}, exc_info=True)
        return False


__all__ = [
    "REJECTION_REASON_OUT_OF_ORDER",
    "REJECTION_REASON_RUN_NOT_FOUND",
    "REJECTION_REASON_RUN_TERMINAL",
    "TOOL_EVENT_ABSENCE_SWEEP_BATCH_SIZE",
    "TOOL_EVENT_ABSENCE_SWEEP_BUDGET_SECONDS",
    "TOOL_EVENT_AUTH_REJECTION_AUDIT_ROUTE",
    "TOOL_EVENT_NOTIFY_TIMEOUT_SECONDS",
    "TOOL_EVENT_REJECTED_AUDIT_EVENT",
    "TOOL_EVENT_REJECTION_THRESHOLD",
    "TOOL_EVENT_STREAM_ABSENCE_WINDOW_SECONDS",
    "TOOL_EVENT_STREAM_RECOVERED_AUDIT_EVENT",
    "TOOL_EVENT_STREAM_UNAVAILABLE_AUDIT_EVENT",
    "UNAVAILABLE_REASON_ABSENCE_WINDOW",
    "UNAVAILABLE_REASON_REJECTION_THRESHOLD",
    "RejectionRecord",
    "ToolEventOutcome",
    "build_witnessed_via",
    "dispatch_stream_unavailable_alert",
    "ingest_tool_event",
    "record_auth_rejection",
    "record_unauthenticated_auth_rejection",
    "sweep_tool_event_stream_absence",
]
