"""Health check HTTP endpoints — liveness and readiness.

The readiness evaluation itself (the sub-checks and their aggregation) lives in
``farna.core.health`` so core callers — the in-app readiness alert
cron — can evaluate the SAME implementation without a core -> api import. This
module is the thin HTTP wrapper: it coalesces concurrent probes, maps the
aggregate status onto the HTTP status code, and gates Ready on the API contract
index warm-up.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Request, Response

from farna.api.db_error_handling import handle_db_errors
from farna.api.middleware.query_param_strictness import _contracts_for
from farna.api.models.problem import ProblemException, ProblemType
from farna.core import boot_timing
from farna.core.health import (
    _CODE_HEALTH_CHECK_CHECKPOINTER,
    _CRON_STALE_SECONDS,
    _DB_HYGIENE_FREEZE_AT_CEILING,
    _DB_HYGIENE_FREEZE_WARN_FRACTION,
    _DB_HYGIENE_FREEZE_WARN_TIER,
    _DB_HYGIENE_SQL,
    _DECISION_RECORD_RECONCILE_STALE_SECONDS,
    _DECISION_RECORD_RECONCILE_STATS_KEY,
    _DEPLOY_RUN_URL_CACHE_TTL_SECONDS,
    _DEPLOY_RUN_URL_FAILURE_TTL_SECONDS,
    _DEPLOY_RUN_URL_FETCH_TIMEOUT_SECONDS,
    _FIRE_DUE_CRON_CADENCE_SECONDS,
    _FLEET_BOOT_GRACE_SECONDS,
    _HITL_PARK_SWEEP_STALE_SECONDS,
    _HITL_PARK_SWEEP_STATS_KEY,
    _LEGACY_AGENT_RETURN_SWEEP_STALE_SECONDS,
    _LEGACY_AGENT_RETURN_SWEEP_STATS_KEY,
    _LOOP_LAG_DEGRADED_MS,
    _LOOP_LAG_TICK_SECONDS,
    _QUEUE_CONFIG_SENTINEL,
    _RECONCILE_STALE_SECONDS,
    _RECONCILE_UNAVAILABLE_SECONDS,
    _REDIS_RESTART_GRACE_SECONDS,
    _REPO_HEADS_LOCK,
    _RUNNER_HEALTH_PROBE_STALE_SECONDS,
    _RUNNER_HEALTH_PROBE_STATS_KEY,
    _RUNNER_MARKER_SWEEP_STALE_SECONDS,
    _RUNNER_MARKER_SWEEP_STATS_KEY,
    _RUNNER_WORKSPACE_RECONCILE_STALE_SECONDS,
    _RUNNER_WORKSPACE_RECONCILE_STATS_KEY,
    _SCHEMA_ALIGNMENT_PROBE_LIMIT,
    _SLOT_RECONCILIATION_STALE_SECONDS,
    _SLOT_RECONCILIATION_STATS_KEY,
    _STALE_PROBE_LIMIT,
    _STALE_RUN_RECOVERY_STALE_SECONDS,
    _STALE_RUN_RECOVERY_STATS_KEY,
    _START_TIME,
    _UNDETERMINABLE_STORE_OUTAGE_SECONDS,
    VERSION,
    CheckResult,
    DbHygieneReading,
    ReadinessResponse,
    _check_break_glass,
    _check_checkpointer,
    _check_database,
    _check_db_hygiene,
    _check_decision_record_reconcile,
    _check_dispatcher_reconcile,
    _check_fleet_saq_workers,
    _check_fleet_system_crons,
    _check_hitl_park_sweep,
    _check_legacy_agent_return_sweep,
    _check_migrations,
    _check_redis,
    _check_runner_health_probe,
    _check_runner_marker_sweep,
    _check_runner_workspace_reconcile,
    _check_saq_workers,
    _check_schema_alignment,
    _check_slot_reconciliation,
    _check_stale_run_recovery,
    _check_sweep_stats_advisory,
    _check_system_crons,
    _close_health_redis,
    _collect_fleet_queues,
    _configured_queues,
    _deploy_run_url_cache_ttl,
    _fetch_latest_deploy_run_url,
    _format_reconcile_detail,
    _get_engine,
    _grade_checkpointer_version,
    _grade_db_hygiene,
    _health_redis,
    _hostname_from_worker_blob,
    _hostnames_from_worker_blobs,
    _image_head_revision,
    _in_fleet_boot_grace,
    _live_worker_hostnames,
    _load_repo_heads,
    _log_service_unavailable,
    _migration_detail_parts,
    _new_health_redis,
    _per_check_timeout,
    _read_cron_heartbeat_freshness,
    _read_runtime_release_identity,
    _readiness_redis_holder,
    _ReadinessRedisHolder,
    _redis_restart_grace_result,
    _redis_uptime_seconds,
    _redis_within_restart_grace,
    _resolve_alembic_ini,
    _saq_fleet_problem,
    _saq_relaxed_result,
    _schema_alignment_skew_detail,
    _schema_alignment_unreadable_result,
    _stale_probe_result,
    _sweep_deferred_note,
    _sweep_missing_key_result,
    _timeout_result,
    _track_event_loop_lag,
    _undeterminable_store_result,
    _uptime_seconds,
    evaluate_readiness,
    get_or_create_engine,
    set_break_glass_watchdog,
    set_checkpointer_boot_state,
)

# Backwards-compatible re-exports: the readiness symbols moved to
# farna.core.health; Importers of farna.api.routes.health keep
# resolving them here.
__all__ = [
    "VERSION",
    "_CODE_HEALTH_CHECK_CHECKPOINTER",
    "_CRON_STALE_SECONDS",
    "_DB_HYGIENE_FREEZE_AT_CEILING",
    "_DB_HYGIENE_FREEZE_WARN_FRACTION",
    "_DB_HYGIENE_FREEZE_WARN_TIER",
    "_DB_HYGIENE_SQL",
    "_DECISION_RECORD_RECONCILE_STALE_SECONDS",
    "_DECISION_RECORD_RECONCILE_STATS_KEY",
    "_DEPLOY_RUN_URL_CACHE_TTL_SECONDS",
    "_DEPLOY_RUN_URL_FAILURE_TTL_SECONDS",
    "_DEPLOY_RUN_URL_FETCH_TIMEOUT_SECONDS",
    "_FIRE_DUE_CRON_CADENCE_SECONDS",
    "_FLEET_BOOT_GRACE_SECONDS",
    "_HITL_PARK_SWEEP_STALE_SECONDS",
    "_HITL_PARK_SWEEP_STATS_KEY",
    "_LEGACY_AGENT_RETURN_SWEEP_STALE_SECONDS",
    "_LEGACY_AGENT_RETURN_SWEEP_STATS_KEY",
    "_LOOP_LAG_DEGRADED_MS",
    "_LOOP_LAG_TICK_SECONDS",
    "_QUEUE_CONFIG_SENTINEL",
    "_RECONCILE_STALE_SECONDS",
    "_RECONCILE_UNAVAILABLE_SECONDS",
    "_REDIS_RESTART_GRACE_SECONDS",
    "_REPO_HEADS_LOCK",
    "_RUNNER_HEALTH_PROBE_STALE_SECONDS",
    "_RUNNER_HEALTH_PROBE_STATS_KEY",
    "_RUNNER_MARKER_SWEEP_STALE_SECONDS",
    "_RUNNER_MARKER_SWEEP_STATS_KEY",
    "_RUNNER_WORKSPACE_RECONCILE_STALE_SECONDS",
    "_RUNNER_WORKSPACE_RECONCILE_STATS_KEY",
    "_SCHEMA_ALIGNMENT_PROBE_LIMIT",
    "_SLOT_RECONCILIATION_STALE_SECONDS",
    "_SLOT_RECONCILIATION_STATS_KEY",
    "_STALE_PROBE_LIMIT",
    "_STALE_RUN_RECOVERY_STALE_SECONDS",
    "_STALE_RUN_RECOVERY_STATS_KEY",
    "_START_TIME",
    "_UNDETERMINABLE_STORE_OUTAGE_SECONDS",
    "CheckResult",
    "DbHygieneReading",
    "ReadinessResponse",
    "_ReadinessRedisHolder",
    "_api_contract_warm_ready",
    "_check_break_glass",
    "_check_checkpointer",
    "_check_database",
    "_check_db_hygiene",
    "_check_decision_record_reconcile",
    "_check_dispatcher_reconcile",
    "_check_fleet_saq_workers",
    "_check_fleet_system_crons",
    "_check_hitl_park_sweep",
    "_check_legacy_agent_return_sweep",
    "_check_migrations",
    "_check_redis",
    "_check_runner_health_probe",
    "_check_runner_marker_sweep",
    "_check_runner_workspace_reconcile",
    "_check_saq_workers",
    "_check_schema_alignment",
    "_check_slot_reconciliation",
    "_check_stale_run_recovery",
    "_check_sweep_stats_advisory",
    "_check_system_crons",
    "_clear_readiness_inflight",
    "_close_health_redis",
    "_coalesced_readiness",
    "_collect_fleet_queues",
    "_configured_queues",
    "_deploy_run_url_cache_ttl",
    "_evaluate_readiness_with_budget",
    "_fetch_latest_deploy_run_url",
    "_format_reconcile_detail",
    "_get_engine",
    "_grade_checkpointer_version",
    "_grade_db_hygiene",
    "_health_redis",
    "_hostname_from_worker_blob",
    "_hostnames_from_worker_blobs",
    "_image_head_revision",
    "_in_fleet_boot_grace",
    "_live_worker_hostnames",
    "_load_repo_heads",
    "_log_service_unavailable",
    "_migration_detail_parts",
    "_new_health_redis",
    "_per_check_timeout",
    "_read_cron_heartbeat_freshness",
    "_read_runtime_release_identity",
    "_readiness_inflight",
    "_readiness_redis_holder",
    "_redis_restart_grace_result",
    "_redis_uptime_seconds",
    "_redis_within_restart_grace",
    "_resolve_alembic_ini",
    "_saq_fleet_problem",
    "_saq_relaxed_result",
    "_schema_alignment_skew_detail",
    "_schema_alignment_unreadable_result",
    "_stale_probe_result",
    "_sweep_deferred_note",
    "_sweep_missing_key_result",
    "_timeout_result",
    "_track_event_loop_lag",
    "_undeterminable_store_result",
    "_uptime_seconds",
    "evaluate_readiness",
    "get_or_create_engine",
    "liveness",
    "readiness",
    "router",
    "set_break_glass_watchdog",
    "set_checkpointer_boot_state",
]

_log = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

# FAR-3483: coalesce concurrent /healthz/ready evaluations.
# Pollers (the desktop launcher polls every 1s with a 2s timeout) can overlap
# an in-flight evaluation; each evaluation runs 17 sub-checks and creates ~13
# fresh Redis clients, so uncoalesced retries pile up connection churn and
# event-loop pressure. Concurrent callers share ONE in-flight evaluation and
# there is deliberately no result cache: a request arriving after the previous
# evaluation completed runs a fresh one, so the consecutive-probe escalation
# counters advance on every probe. The shared evaluation is bounded below the
# 15s readiness middleware timeout so a stalled check can never wedge later
# polls. In-flight state is keyed per event loop (a process serves one loop;
# tests and TestClient apps use separate loops) so a task bound to one loop is
# never awaited on another.
_READINESS_EVALUATION_BUDGET_SECONDS = 10.0
_readiness_inflight: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[ReadinessResponse]] = WeakKeyDictionary()


#: FAR-3492: the API's closed-query-parameter contract index is built from
#: ``app.openapi()`` on the FIRST ``/api/v1/...`` request. Building the full
#: OpenAPI document is synchronous CPU work (measured 8-18s on a cold API
#: process) and the middleware ran it on the event loop, stalling every request
#: for seconds — the first API request to a freshly Ready pod timed out the 5s
#: client in the node-drain rehearsal. Warm the index once in a worker thread
#: before readiness reports Ready, so traffic never hits the cold build.
class _ApiContractWarmState:
    """Per-app background warm-up state for the API contract index."""

    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = threading.Event()


_api_contract_warm_lock = threading.Lock()
_api_contract_warm_states: WeakKeyDictionary[Any, _ApiContractWarmState] = WeakKeyDictionary()


def _build_api_contract_index(app: Any) -> None:
    """Populate the OpenAPI document and query-contract index (BLOCKING)."""
    with _api_contract_warm_lock:
        _contracts_for(app)


def _start_api_contract_warm_thread(app: Any, state: _ApiContractWarmState) -> threading.Thread:
    def _run() -> None:
        try:
            _build_api_contract_index(app)
        except Exception:
            _log.warning("health.api_contract_warm_failed", exc_info=True)
        finally:
            state.done.set()

    thread = threading.Thread(target=_run, name="api-contract-warm", daemon=True)
    thread.start()
    return thread


def _api_contract_warm_ready(app: Any) -> bool:
    """Whether *app*'s API contract index is built; starts one background build.

    Returns immediately (never blocks the event loop or the readiness request):
    the first readiness probe starts the build in a daemon thread and answers
    503 until the thread completes, so the pod is not Ready until its first
    ``/api/v1/...`` request can run without the synchronous schema build.
    """
    if app is None:
        return True
    state = _api_contract_warm_states.get(app)
    if state is None:
        state = _ApiContractWarmState()
        _api_contract_warm_states[app] = state
        _start_api_contract_warm_thread(app, state)
    return state.done.is_set()


@router.get("/healthz")
@handle_db_errors("health.liveness")
async def liveness() -> dict[str, str]:
    return {"status": "ok"}


def _clear_readiness_inflight(
    loop: asyncio.AbstractEventLoop,
    finished: asyncio.Future[ReadinessResponse],
) -> None:
    """Drop the finished shared evaluation for *loop* if it is still current.

    Identity-checked so a stale task callback can never remove a newer
    in-flight evaluation for the same loop.
    """
    if _readiness_inflight.get(loop) is finished:
        del _readiness_inflight[loop]


async def _evaluate_readiness_with_budget() -> ReadinessResponse:
    return await asyncio.wait_for(
        evaluate_readiness(),
        timeout=_READINESS_EVALUATION_BUDGET_SECONDS,
    )


async def _coalesced_readiness() -> ReadinessResponse:
    """Return readiness, coalescing concurrent /healthz/ready evaluations.

    FAR-3483: overlapping pollers each run 17 sub-checks and ~13 fresh Redis
    clients, so concurrent callers share ONE in-flight evaluation (never a
    cached result — sequential probes must each evaluate so the
    consecutive-probe escalation counters advance). Waiters await the shared
    task through ``asyncio.shield`` so one cancelled waiter (client timeout)
    never cancels the evaluation for the others; the done callback clears the
    per-loop entry however the evaluation ends, so a failed or timed-out
    evaluation is never reused and a later caller retries. The shared
    evaluation is bounded by ``_READINESS_EVALUATION_BUDGET_SECONDS`` (below
    the middleware timeout) and raises ``TimeoutError`` on exhaustion.
    """
    loop = asyncio.get_running_loop()
    task = _readiness_inflight.get(loop)
    if task is None or task.done():
        task = asyncio.create_task(_evaluate_readiness_with_budget())
        _readiness_inflight[loop] = task
        task.add_done_callback(lambda _finished: _clear_readiness_inflight(loop, _finished))
    return await asyncio.shield(task)


@router.get("/healthz/ready")
@handle_db_errors("health.readiness")
async def readiness(response: Response, request: Request) -> ReadinessResponse:
    # Thin HTTP wrapper over core.health.evaluate_readiness:
    # the degradation semantics live in the shared core implementation (also
    # called by the health_readiness_alert system cron); this wrapper only maps
    # the aggregate status onto the HTTP status code the Fly service check and
    # every deploy gate key on. Deliberately NO docstring — FastAPI would
    # publish it as the OpenAPI operation description and stale
    # frontend/src/lib/api/schema.ts.
    try:
        result = await _coalesced_readiness()
    except TimeoutError:
        _log.warning(
            "health.readiness.evaluation_timeout",
            extra={"budget_seconds": _READINESS_EVALUATION_BUDGET_SECONDS},
        )
        raise ProblemException(
            ProblemType.GATEWAY_TIMEOUT,
            detail=f"Readiness evaluation exceeded {_READINESS_EVALUATION_BUDGET_SECONDS:g}s budget",
        ) from None
    if result.status != "unavailable":
        # FAR-3492: the first /api/v1/... request on a fresh process builds
        # the OpenAPI query-contract index; keep the pod not-Ready (503) until
        # that one-time background build has completed, so traffic never
        # hits the synchronous build on the event loop.
        if not _api_contract_warm_ready(getattr(request, "app", None)):
            checks = dict(result.checks)
            checks["api_contract_warm"] = CheckResult(
                status="unavailable",
                detail="API contract index is still building; this pod is not ready for its first API request",
            )
            result = result.model_copy(update={"status": "unavailable", "checks": checks})
        else:
            # FAR-3028: record the boot-to-first-ready span once the process
            # first answers readiness 200 (idempotent per process).
            boot_timing.emit_total(trigger="first_readiness")
    if result.status == "unavailable":
        response.status_code = 503
    return result
