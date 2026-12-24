"""Audit-chain continuity evaluation and alerting — FAR-1465.

The chain can already be verified on demand (``verify_chain``), but nothing
watched that it STAYED continuous - the first question an auditor asks ("was
the log unbroken for the period?"). This module is the single server-side
evaluator used by the Audit Log read surface (``GET /api/v1/admin/audit/verify``
includes the continuity block), the operational alert sweep and the compliance
evidence index, so all three cannot drift.

Status vocabulary (deterministic, testable):

* ``verified`` - ``verify_chain`` reported a valid, untruncated chain AND no
  expected-activity lapse was detected.
* ``lapse_detected`` - the organisation has active (non-terminal) runs and the
  newest audit event is older than the expected activity threshold. Recency is
  checked independently of full-chain truncation, so a chain longer than the
  verification window still reports a recency lapse.
* ``broken_chain`` - ``verify_chain`` reported a chain break / tampered event /
  chain-head mismatch (or failed in an unclassified way - fail closed).
* ``unverified`` - no honest verdict is available: no audit events recorded
  yet, the chain exceeds the bounded verification window (truncated), or
  concurrent appends changed the observed snapshot across every retry
  (``inconclusive``), with no detected break or recency lapse. A chain that has
  not been verified is NEVER reported as ``verified``, and an inconclusive
  verification is never reported as ``broken_chain``. A head/count mismatch
  that is IDENTICAL across every fresh retry is a persistent integrity failure
  and remains ``broken_chain`` only when the checked event window is
  untruncated; a truncated chain reports ``unverified`` (the window itself is
  incomplete, so a break cannot be attributed).

Honesty rules:

* ``last_verified_at`` is stamped only when verification produced a verdict
  (this evaluation is computed on read; nothing is persisted), so the field is
  the time of the evaluation that produced the result and is ``None`` for an
  ``unverified`` chain.
* ``continuous_since`` is the earliest event timestamp ONLY when the chain
  verified intact and untruncated; otherwise it is ``None`` rather than a
  claim of continuity from the origin.

Expected-activity threshold: a module constant
:data:`DEFAULT_GAP_THRESHOLD_MINUTES` (60 minutes), overridable through
``FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES`` for a deployment that wants a
different bound, or through the explicit ``gap_threshold_minutes`` argument
(tests and callers). An invalid environment value is logged and ignored
(best-effort configuration, never a crash in a reconcile sweep).

Alert sweep: :func:`evaluate_audit_chain_continuity_alerts` runs from the
``dispatcher_reconcile`` cron (every 60s), discovering every organisation that
has an audit chain head OR audit events, one open alert per organisation in
Redis (7-day TTL backstop) so a persistent lapse notifies once per incident and
a recovery clears the state. Open alert state is cleared only when the chain
verifies ``verified``; an ``unverified`` result leaves any open alert in place
(it never claims recovery without a verdict). A failed notifier dispatch never
writes the state (so the next tick retries); a notifier/Redis failure is a
WARNING and a counter, never a raised exception into the reconcile tick, and a
Redis state write that fails after a successful dispatch applies a bounded
in-process cooldown so the same worker does not re-notify every tick.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from farna.core.alert_dispatch import build_notifier, read_alert_state
from farna.db.crud.token_family import _as_utc_aware
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.run import ONGOING_ACTIVE_STATUSES, Run
from farna.db.rls import set_rls_org
from farna.settings import Settings, get_settings

_log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_GAP_THRESHOLD_MINUTES",
    "GAP_STATUSES",
    "STATUS_BROKEN_CHAIN",
    "STATUS_LAPSE_DETECTED",
    "STATUS_UNVERIFIED",
    "STATUS_VERIFIED",
    "audit_chain_state_key",
    "build_lapse_payload",
    "evaluate_audit_chain_continuity_alerts",
    "evaluate_chain_continuity",
    "resolve_gap_threshold_minutes",
]

STATUS_VERIFIED: Final[str] = "verified"
STATUS_LAPSE_DETECTED: Final[str] = "lapse_detected"
STATUS_BROKEN_CHAIN: Final[str] = "broken_chain"
STATUS_UNVERIFIED: Final[str] = "unverified"
GAP_STATUSES: Final[frozenset[str]] = frozenset({STATUS_LAPSE_DETECTED, STATUS_BROKEN_CHAIN})

DEFAULT_GAP_THRESHOLD_MINUTES: Final[int] = 60
_GAP_ENV_VAR: Final[str] = "FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES"
_STATE_KEY_PREFIX: Final[str] = "farna:audit_chain_continuity"
_STATE_TTL_SECONDS: Final[int] = 7 * 24 * 60 * 60
_NOTIFY_TIMEOUT_SECONDS: Final[float] = 10.0
_DEFAULT_BUDGET_SECONDS: Final[float] = 30.0
_HARD_TIMEOUT_SLACK_SECONDS: Final[float] = 15.0
_STATE_WRITE_RETRY_COOLDOWN_SECONDS: Final[float] = 300.0
_STATE_WRITE_COOLDOWN_MAX_ORGS: Final[int] = 1024
_state_write_cooldowns: dict[uuid.UUID, float] = {}


def resolve_gap_threshold_minutes(explicit: int | None = None) -> int:
    """Resolve the expected-activity threshold in minutes.

    An explicit argument wins (and must be positive). Otherwise the
    environment override is used when it parses to a positive integer; an
    invalid value is logged and the module default applies, so a typo cannot
    crash the API read or the reconcile sweep.
    """
    if explicit is not None:
        if explicit < 1:
            raise ValueError("gap_threshold_minutes must be at least 1")
        return explicit
    raw = os.environ.get(_GAP_ENV_VAR)
    if raw is None or not raw.strip():
        return DEFAULT_GAP_THRESHOLD_MINUTES
    try:
        value = int(raw.strip())
    except ValueError:
        _log.warning(
            "audit_chain_continuity.invalid_gap_threshold_env",
            extra={"env_var": _GAP_ENV_VAR},
        )
        return DEFAULT_GAP_THRESHOLD_MINUTES
    if value < 1:
        _log.warning(
            "audit_chain_continuity.invalid_gap_threshold_env",
            extra={"env_var": _GAP_ENV_VAR},
        )
        return DEFAULT_GAP_THRESHOLD_MINUTES
    return value


def _iso(value: datetime | None) -> str | None:
    """Render a timestamp as UTC ISO-8601, or None."""
    aware = _as_utc_aware(value)
    return aware.isoformat() if aware is not None else None


def _utc_now(now: datetime | None) -> datetime:
    resolved = _as_utc_aware(now) if now is not None else None
    return resolved if resolved is not None else datetime.now(UTC)


def _event_bounds(row: Any) -> tuple[datetime | None, datetime | None]:
    """Read (earliest, latest) from a 2-column aggregate row, tolerating doubles."""
    first_raw, last_raw = row[0], row[1]
    first_at = _as_utc_aware(first_raw) if isinstance(first_raw, datetime) else None
    last_at = _as_utc_aware(last_raw) if isinstance(last_raw, datetime) else None
    return first_at, last_at


async def _read_event_bounds(session: AsyncSession, org_id: uuid.UUID) -> tuple[datetime | None, datetime | None]:
    result = await session.execute(select(func.min(AuditEvent.created_at), func.max(AuditEvent.created_at)).where(AuditEvent.organisation_id == org_id))
    row = result.one()
    return _event_bounds(row)


async def _read_active_run_count(session: AsyncSession, org_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.count(Run.id)).where(
            Run.organisation_id == org_id,
            Run.status.in_(tuple(ONGOING_ACTIVE_STATUSES)),
        )
    )
    return int(result.scalar() or 0)


def _break_detected(verify_result: dict[str, Any], *, truncated: bool) -> bool:
    """Whether a not-valid verify result names an actual integrity break.

    The first-gap case is handled by the caller before this helper; this names
    the head/count mismatch evidence that remains when the event window itself
    is untruncated and internally intact.
    """
    if truncated:
        return False
    return verify_result.get("chain_head_match") is False or verify_result.get("chain_count_mismatch") is True


def _lapse_gap(
    *,
    last_event_at: datetime,
    now: datetime,
    active_runs: int,
    threshold_minutes: int,
) -> dict[str, Any]:
    elapsed_minutes = int((now - last_event_at).total_seconds() // 60)
    return {
        "started_at": _iso(last_event_at),
        "ended_at": _iso(now),
        "reason": (f"no new audit events for {elapsed_minutes} minutes while {active_runs} run(s) are active (expected at least one every {threshold_minutes} minutes)"),
    }


def _broken_result(reason: str, last_event_at: datetime | None) -> tuple[str, str, dict[str, Any]]:
    """Build a broken-chain verdict and its gap record."""
    return (
        STATUS_BROKEN_CHAIN,
        reason,
        {"started_at": None, "ended_at": _iso(last_event_at), "reason": reason},
    )


def _break_outcome(
    *,
    valid: bool,
    truncated: bool,
    inconclusive: bool,
    first_gap_observed: bool,
    detail: Any,
    verify_result: dict[str, Any],
    last_event_at: datetime | None,
) -> tuple[str, str, dict[str, Any]] | None:
    """Classify an invalid verify result as a break, or return None."""
    if valid:
        return None
    if first_gap_observed or (not inconclusive and _break_detected(verify_result, truncated=truncated)):
        reason = str(detail) if detail else "audit chain verification reported an integrity failure"
        return _broken_result(reason, last_event_at)
    if not truncated and not inconclusive:
        reason = str(detail) if detail else "audit chain verification failed without a classified break"
        return _broken_result(reason, last_event_at)
    return None


def _status_for_verify_result(
    *,
    verify_result: dict[str, Any],
    last_event_at: datetime | None,
    now: datetime,
    active_runs: int,
    threshold_minutes: int,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Return (status, reason, gap) from a verify result and recency context."""
    valid = bool(verify_result.get("valid"))
    truncated = bool(verify_result.get("truncated", False))
    inconclusive = bool(verify_result.get("inconclusive", False))
    total_events = int(verify_result.get("total_events") or 0)

    broken = _break_outcome(
        valid=valid,
        truncated=truncated,
        inconclusive=inconclusive,
        first_gap_observed=verify_result.get("first_gap_index") is not None,
        detail=verify_result.get("detail"),
        verify_result=verify_result,
        last_event_at=last_event_at,
    )
    if broken is not None:
        return broken

    if total_events == 0:
        return STATUS_UNVERIFIED, "no audit events have been recorded for this organisation yet", None

    if active_runs > 0 and last_event_at is not None and (now - last_event_at) > timedelta(minutes=threshold_minutes):
        gap = _lapse_gap(last_event_at=last_event_at, now=now, active_runs=active_runs, threshold_minutes=threshold_minutes)
        return STATUS_LAPSE_DETECTED, str(gap["reason"]), gap

    if inconclusive and not valid:
        return (
            STATUS_UNVERIFIED,
            "chain verification was inconclusive: the chain head did not stabilise across verification retries (concurrent appends)",
            None,
        )

    if not valid:
        return (
            STATUS_UNVERIFIED,
            "chain verification is incomplete: the chain exceeds the bounded verification window (truncated)",
            None,
        )

    return STATUS_VERIFIED, None, None


async def evaluate_chain_continuity(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    now: datetime | None = None,
    max_events: int | None = None,
    gap_threshold_minutes: int | None = None,
    verify_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate the organisation's audit-chain continuity.

    One reusable evaluator for the API/UI read, the alert sweep and the
    compliance evidence marker. ``verify_result`` may be supplied by a caller
    that already ran ``verify_chain`` in the same transaction (the verify
    endpoint does this so the chain is recomputed once); otherwise
    ``verify_chain`` runs here.
    """
    resolved_now = _utc_now(now)
    threshold = resolve_gap_threshold_minutes(gap_threshold_minutes)
    if verify_result is None:
        from farna.core.audit_logger import VERIFY_MAX_EVENTS, verify_chain

        verify_result = await verify_chain(
            session,
            org_id,
            max_events=max_events if max_events is not None else VERIFY_MAX_EVENTS,
        )
    first_event_at, last_event_at = await _read_event_bounds(session, org_id)
    active_runs = await _read_active_run_count(session, org_id)

    status, reason, gap = _status_for_verify_result(
        verify_result=verify_result,
        last_event_at=last_event_at,
        now=resolved_now,
        active_runs=active_runs,
        threshold_minutes=threshold,
    )
    continuous_since = _iso(first_event_at) if status == STATUS_VERIFIED else None
    last_verified_at = _iso(resolved_now) if status != STATUS_UNVERIFIED else None
    return {
        "status": status,
        "reason": reason,
        "last_verified_at": last_verified_at,
        "last_event_at": _iso(last_event_at),
        "continuous_since": continuous_since,
        "gap": gap,
        "expected_activity": {
            "active_runs": active_runs,
            "gap_threshold_minutes": threshold,
        },
    }


def audit_chain_state_key(org_id: uuid.UUID) -> str:
    """The Redis open-alert state key for one organisation."""
    return f"{_STATE_KEY_PREFIX}:{org_id}"


def build_lapse_payload(continuity: dict[str, Any]) -> dict[str, Any]:
    """Payload for the ``audit_chain_lapse`` alert (every template key present)."""
    raw_gap = continuity.get("gap")
    gap: dict[str, Any] = raw_gap if isinstance(raw_gap, dict) else {}
    raw_expected = continuity.get("expected_activity")
    expected: dict[str, Any] = raw_expected if isinstance(raw_expected, dict) else {}
    return {
        "status": continuity.get("status") or STATUS_BROKEN_CHAIN,
        "reason": continuity.get("reason") or "audit chain continuity could not be confirmed",
        "last_verified_at": continuity.get("last_verified_at") or "unknown",
        "last_event_at": continuity.get("last_event_at") or "never",
        "gap_started_at": gap.get("started_at") or "unknown",
        "gap_ended_at": gap.get("ended_at") or "unknown",
        "active_runs": expected.get("active_runs", 0),
        "gap_threshold_minutes": expected.get("gap_threshold_minutes", DEFAULT_GAP_THRESHOLD_MINUTES),
    }


async def _discover_orgs(factory: async_sessionmaker[AsyncSession]) -> list[uuid.UUID]:
    async with factory() as session, session.begin():
        result = await session.execute(select(AuditChainHead.organisation_id).union(select(AuditEvent.organisation_id)))
        rows = result.all()
    return [row[0] for row in rows if isinstance(row[0], uuid.UUID)]


async def _dispatch_lapse(
    notifier: Any,
    *,
    org_id: uuid.UUID,
    payload: dict[str, Any],
    summary: dict[str, Any],
) -> bool:
    from farna.core.notifier import EVENT_AUDIT_CHAIN_LAPSE

    try:
        await asyncio.wait_for(
            notifier.dispatch_event(org_id, EVENT_AUDIT_CHAIN_LAPSE, payload),
            timeout=_NOTIFY_TIMEOUT_SECONDS,
        )
        summary["dispatched"] += 1
        return True
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        summary["notify_failed"] += 1
        _log.warning(
            "audit_chain_continuity_alerts.notify_timeout",
            extra={"event_type": EVENT_AUDIT_CHAIN_LAPSE, "org_id": str(org_id)},
        )
        return False
    except Exception:
        summary["notify_failed"] += 1
        _log.warning(
            "audit_chain_continuity_alerts.notify_failed",
            extra={"event_type": EVENT_AUDIT_CHAIN_LAPSE, "org_id": str(org_id)},
            exc_info=True,
        )
        return False


def _cooldown_active(org_id: uuid.UUID, mono_now: float) -> bool:
    """Whether a post-dispatch Redis write failure still suppresses re-notify."""
    expires_at = _state_write_cooldowns.get(org_id)
    if expires_at is None:
        return False
    if mono_now >= expires_at:
        _state_write_cooldowns.pop(org_id, None)
        return False
    return True


def _record_state_write_failure(org_id: uuid.UUID, mono_now: float) -> None:
    """Bound and record a cooldown after a successful dispatch whose state write failed."""
    elapsed = [key for key, expires_at in _state_write_cooldowns.items() if expires_at <= mono_now]
    for key in elapsed:
        del _state_write_cooldowns[key]
    while len(_state_write_cooldowns) >= _STATE_WRITE_COOLDOWN_MAX_ORGS:
        oldest = min(_state_write_cooldowns, key=_state_write_cooldowns.__getitem__)
        del _state_write_cooldowns[oldest]
    _state_write_cooldowns[org_id] = mono_now + _STATE_WRITE_RETRY_COOLDOWN_SECONDS


async def _write_open_alert(
    redis_client: AsyncRedis,
    *,
    key: str,
    org_id: uuid.UUID,
    status: str,
    payload: dict[str, Any],
    now: datetime,
    summary: dict[str, Any],
    mono_now: float,
) -> None:
    """Persist the open alert state after a successful dispatch."""
    try:
        await redis_client.set(
            key,
            json.dumps(
                {
                    "status": status,
                    "reason": payload["reason"],
                    "detected_at": now.isoformat(),
                }
            ),
            ex=_STATE_TTL_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        summary["state_unavailable"] += 1
        _record_state_write_failure(org_id, mono_now)
        _log.warning("audit_chain_continuity_alerts.state_write_failed", exc_info=True)
    else:
        _state_write_cooldowns.pop(org_id, None)


async def _raise_lapse_alert(
    redis_client: AsyncRedis,
    notifier: Any,
    *,
    org_id: uuid.UUID,
    key: str,
    status: str,
    continuity: dict[str, Any],
    summary: dict[str, Any],
    now: datetime,
    has_open_state: bool,
) -> str:
    """Notify a new lapse/broken chain and persist the open alert state."""
    if has_open_state:
        return "hold"
    mono_now = time.monotonic()
    if _cooldown_active(org_id, mono_now):
        summary["cooldown_suppressed"] += 1
        _log.info("audit_chain_continuity_alerts.state_write_cooldown", extra={"org_id": str(org_id)})
        return "hold"
    summary["alerts"] += 1
    payload = build_lapse_payload(continuity)
    delivered = await _dispatch_lapse(notifier, org_id=org_id, payload=payload, summary=summary)
    if not delivered:
        return "notify_failed"
    await _write_open_alert(
        redis_client,
        key=key,
        org_id=org_id,
        status=status,
        payload=payload,
        now=now,
        summary=summary,
        mono_now=mono_now,
    )
    _log.warning(
        "audit_chain_continuity_alerts.lapse_detected",
        extra={"org_id": str(org_id), "status": status, "reason": payload["reason"]},
    )
    return "notify"


async def _clear_open_alert(
    redis_client: AsyncRedis,
    *,
    key: str,
    org_id: uuid.UUID,
    summary: dict[str, Any],
) -> str:
    """Clear the open alert state after a verified recovery."""
    try:
        await redis_client.delete(key)
    except asyncio.CancelledError:
        raise
    except Exception:
        summary["state_unavailable"] += 1
        _log.warning("audit_chain_continuity_alerts.state_delete_failed", exc_info=True)
        return "hold"
    summary["cleared"] += 1
    _log.info("audit_chain_continuity_alerts.cleared", extra={"org_id": str(org_id)})
    return "clear"


async def _apply_org(
    redis_client: AsyncRedis,
    notifier: Any,
    *,
    org_id: uuid.UUID,
    continuity: dict[str, Any],
    summary: dict[str, Any],
    now: datetime,
) -> str:
    status = str(continuity.get("status") or STATUS_UNVERIFIED)
    key = audit_chain_state_key(org_id)
    try:
        state = await read_alert_state(redis_client, key, logger=_log, event="audit_chain_continuity_alerts")
    except asyncio.CancelledError:
        raise
    except Exception:
        summary["state_unavailable"] += 1
        _log.warning("audit_chain_continuity_alerts.state_read_failed", exc_info=True)
        return "state_unavailable"

    if status in GAP_STATUSES:
        return await _raise_lapse_alert(
            redis_client,
            notifier,
            org_id=org_id,
            key=key,
            status=status,
            continuity=continuity,
            summary=summary,
            now=now,
            has_open_state=state is not None,
        )

    if status == STATUS_VERIFIED and state is not None:
        return await _clear_open_alert(redis_client, key=key, org_id=org_id, summary=summary)

    return "hold"


async def evaluate_audit_chain_continuity_alerts(
    *,
    factory: async_sessionmaker[AsyncSession],
    redis_client: AsyncRedis | None,
    settings: Settings | None = None,
    notifier: Any | None = None,
    now: datetime | None = None,
    org_ids: list[uuid.UUID] | None = None,
    gap_threshold_minutes: int | None = None,
    budget_seconds: float = _DEFAULT_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Run the audit-chain continuity alert sweep. NEVER raises.

    Wired into ``dispatcher_reconcile``; wall-clock bounded and per-org
    isolated. Dedup is the noise guard: without Redis the sweep skips dispatch
    (reported as ``state_unavailable``) rather than risking a per-tick storm.
    """
    summary: dict[str, Any] = {
        "orgs_evaluated": 0,
        "alerts": 0,
        "cleared": 0,
        "dispatched": 0,
        "notify_failed": 0,
        "org_errors": 0,
        "read_failed": 0,
        "state_unavailable": 0,
        "cooldown_suppressed": 0,
        "budget_exhausted": False,
    }
    if redis_client is None:
        summary["state_unavailable"] = 1
        _log.warning("audit_chain_continuity_alerts.skipped_no_redis (dedup state unavailable)")
        return summary

    resolved_now = _utc_now(now)
    resolved_settings = settings or get_settings()
    resolved_notifier = notifier or build_notifier(resolved_settings)

    try:
        await asyncio.wait_for(
            _run_sweep(
                org_ids=org_ids,
                factory=factory,
                redis_client=redis_client,
                notifier=resolved_notifier,
                now=resolved_now,
                gap_threshold_minutes=gap_threshold_minutes,
                budget_seconds=budget_seconds,
                summary=summary,
            ),
            timeout=budget_seconds + _HARD_TIMEOUT_SLACK_SECONDS,
        )
    except TimeoutError:
        summary["budget_exhausted"] = True
        _log.warning(
            "audit_chain_continuity_alerts.hard_timeout",
            extra={"bound_seconds": budget_seconds + _HARD_TIMEOUT_SLACK_SECONDS},
        )

    if summary["alerts"] or summary["cleared"] or summary["org_errors"] or summary["budget_exhausted"]:
        _log.info("audit_chain_continuity_alerts.sweep", extra=dict(summary))
    return summary


async def _run_sweep(
    *,
    org_ids: list[uuid.UUID] | None,
    factory: async_sessionmaker[AsyncSession],
    redis_client: AsyncRedis,
    notifier: Any,
    now: datetime,
    gap_threshold_minutes: int | None,
    budget_seconds: float,
    summary: dict[str, Any],
) -> None:
    started = time.monotonic()
    if org_ids is None:
        try:
            candidate_orgs = await _discover_orgs(factory)
        except asyncio.CancelledError:
            raise
        except Exception:
            summary["read_failed"] += 1
            _log.warning("audit_chain_continuity_alerts.discovery_failed", exc_info=True)
            return
    else:
        candidate_orgs = list(org_ids)

    for org_id in candidate_orgs:
        if time.monotonic() - started >= budget_seconds:
            summary["budget_exhausted"] = True
            _log.warning(
                "audit_chain_continuity_alerts.budget_exhausted",
                extra={
                    "orgs_evaluated": summary["orgs_evaluated"],
                    "orgs_remaining": len(candidate_orgs) - summary["orgs_evaluated"],
                },
            )
            break
        try:
            async with factory() as session, session.begin():
                await set_rls_org(session, org_id)
                continuity = await evaluate_chain_continuity(
                    session,
                    org_id,
                    now=now,
                    gap_threshold_minutes=gap_threshold_minutes,
                )
            summary["orgs_evaluated"] += 1
            await _apply_org(
                redis_client,
                notifier,
                org_id=org_id,
                continuity=continuity,
                summary=summary,
                now=now,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            summary["org_errors"] += 1
            _log.warning(
                "audit_chain_continuity_alerts.evaluate_failed",
                extra={"org_id": str(org_id)},
                exc_info=True,
            )
            continue
