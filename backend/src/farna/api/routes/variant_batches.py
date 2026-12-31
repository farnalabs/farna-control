"""Variant batch API — list, detail, soft-delete, re-fire (FAR-775).

Routes match the TypeScript contract in frontend/src/lib/api/variantBatches.ts.
"""

import logging
import uuid
from collections import defaultdict
from collections.abc import Collection
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission
from farna.api.pagination_params import validate_page
from farna.api.routes.runs import _serialize_node_token_usage
from farna.api.team_scope import enforce_run_start_team_gate
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.node_output_split import node_return
from farna.db.crud.check_run import non_guardrail_check_results_clause
from farna.db.crud.observation_capture import CaptureDegradedSummary, summarize_capture_degradation_for_runs
from farna.db.crud.run_node_outputs import read_run_node_outputs_raw
from farna.db.crud.variant_group import (
    get_all_state_batch_ids,
    get_batch_runs,
    get_batch_state,
    get_variant_group,
    list_batch_runs_for_batch_ids,
    list_batch_states,
    run_variant_batch,
    soft_delete_batch_state,
)
from farna.db.models.check_result import CheckResult
from farna.db.models.run import Run
from farna.db.models.run import Run as RunModel
from farna.db.rls import set_rls_org, set_rls_user_context

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_CREATED_AT = "created_at"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_STATUS = "status"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PIPELINE_NAME = "pipeline_name"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_BATCH_ID = "batch_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_CAPTURE_DEGRADED = "capture_degraded"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_VARIANT_NAME = "variant_name"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PENDING = "pending"

router = APIRouter(prefix="/api/v1/variant-batches", tags=["variant-batches"])

_log = logging.getLogger(__name__)

_CODE_LIST = "variant_batches.list"
_CODE_DETAIL = "variant_batches.detail"
_CODE_DELETE = "variant_batches.delete"
_CODE_RE_FIRE = "variant_batches.refire"

MSG_BATCH_NOT_FOUND = "Variant batch not found"


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class VariantBatchRunCheckResponse(BaseModel):
    check_id: str
    node_id: str | None
    passed: bool
    score: float | None
    detail: str | None


class VariantBatchRunResponse(BaseModel):
    run_id: str
    variant_name: str
    snapshot_label: str | None
    input_label: str | None
    run_status: str
    capture_degraded: bool = False
    degraded_capture_count: int = 0
    degraded_capture_classes: list[str] = Field(default_factory=list)
    pass_rate: float | None
    # ``float``, not ``Decimal``: the wire value is a JSON number, and a
    # ``Decimal`` field would serialise it as a string.
    total_cost_usd: float | None
    total_tokens: int | None
    # Per-node dicts, plus an integer ``node_count`` entry when truncated.
    node_token_usage: dict[str, Any] | None
    check_results: list[VariantBatchRunCheckResponse]
    node_outputs: dict[str, Any] | None


class VariantBatchDetailResponse(BaseModel):
    batch_id: str
    name: str
    # Empty string when neither the state row nor a run names a pipeline.
    pipeline_id: str
    pipeline_name: str | None
    status: str
    created_at: str
    updated_at: str
    runs: list[VariantBatchRunResponse]


# ---------------------------------------------------------------------------
# Status helpers
# ---------------------------------------------------------------------------

# Statuses treated as terminal for batch completion calculation.
_COMPLETE = {"complete"}
_FAILED = {"failed", "check_failed"}
# FAR-1487: a HITL-rejected run is a terminal "stopped, not failed" outcome
# exactly like cancelled for batch aggregation.
_CANCELLED = {"cancelled", "rejected"}


def _compute_batch_status(run_statuses: list[str]) -> str:
    """Derive VariantBatchStatus from the set of run statuses."""
    if not run_statuses:
        return _DUP_PENDING
    statuses = set(run_statuses)
    if statuses <= _COMPLETE:
        return "complete"
    if statuses <= _CANCELLED:
        return "cancelled"
    if statuses & _FAILED:
        return "failed"
    if statuses & _COMPLETE:
        return "partial"
    if statuses <= {_DUP_PENDING}:
        return _DUP_PENDING
    return "running"


async def _load_run_blobs(
    session: Any,
    run: Run,
    *,
    org_id: uuid.UUID,
) -> dict[str, Any] | None:
    """Read per-node return dicts from the node-output blob store.

    Returns ``{node_id: return_value}`` or ``None`` when the run has no
    stored outputs.
    """
    blobs = await read_run_node_outputs_raw(
        session,
        run_id=run.id,
        organisation_id=org_id,
    )
    outputs = blobs.outputs
    if not isinstance(outputs, dict) or not outputs:
        return None
    result: dict[str, Any] = {}
    for node_id in outputs:
        val = node_return(outputs, blobs.telemetry, node_id)
        if val is not None:
            result[node_id] = val
    return result or None


async def _batch_load_check_results(
    session: Any,
    run_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Batch-load check results for multiple runs in ONE query.

    Excludes guardrail rows per the check_results consumer contract.
    Returns ``{run_id: [{check_id, node_id, passed, score, detail}, ...]}``.
    """
    if not run_ids:
        return {}

    er_result = await session.execute(
        select(CheckResult)
        .where(
            CheckResult.run_id.in_(run_ids),
            non_guardrail_check_results_clause(),
        )
        .order_by(CheckResult.run_id, CheckResult.evaluated_at)
    )
    check_results_by_run: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
    for er in er_result.scalars().all():
        run_id = uuid.UUID(str(er.run_id))
        check_results_by_run[run_id].append(
            {
                "check_id": str(er.check_id),
                "node_id": str(er.node_id) if er.node_id is not None else None,
                "passed": er.passed,
                "score": er.score,
                "detail": er.detail,
            }
        )
    return dict(check_results_by_run)


def _run_to_variant_run(
    run: Run,
    *,
    check_stats: dict[uuid.UUID, tuple[int, int]],
    check_results: list[dict[str, Any]],
    node_outputs: dict[str, Any] | None,
    capture_degradation: CaptureDegradedSummary | None = None,
) -> dict[str, Any]:
    """Map a Run ORM object to the frontend VariantBatchRun shape."""
    frozen: dict[str, Any] = {}
    raw = run.variant_config_snapshot
    if isinstance(raw, dict):
        frozen = raw
    snapshot_label = frozen.get("snapshot_id") or frozen.get(_DUP_VARIANT_NAME)
    overrides = frozen.get("run_context_overrides") or {}
    input_label = str(overrides) if overrides else None

    total, passed = check_stats.get(run.id, (0, 0))
    resolved_capture = capture_degradation or CaptureDegradedSummary()

    return {
        "run_id": str(run.id),
        _DUP_VARIANT_NAME: frozen.get(_DUP_VARIANT_NAME) or "unknown",
        "snapshot_label": str(snapshot_label) if snapshot_label else None,
        "input_label": input_label,
        "run_status": run.status,
        _DUP_CAPTURE_DEGRADED: resolved_capture.capture_degraded,
        "degraded_capture_count": resolved_capture.degraded_capture_count,
        "degraded_capture_classes": list(resolved_capture.degraded_capture_classes),
        "pass_rate": round(passed / total, 4) if total else None,
        "total_cost_usd": run.total_cost_usd,
        "total_tokens": run.total_tokens,
        # Per-node token breakdown (feat-variants per-token comparison): the
        # persisted enriched union, serialized through the RunResponse bounds
        # (model_cost_raw_usd display clamp + newest-N node truncation) so the
        # compare surface never echoes a hostile raw cost and stays bounded for
        # huge graphs. Null when the run has no recorded per-node usage.
        "node_token_usage": _serialize_node_token_usage(run.node_token_usage),
        "check_results": check_results,
        "node_outputs": node_outputs,
    }


async def _batch_load_check_stats(
    session: Any,
    run_ids: list[uuid.UUID],
) -> dict[uuid.UUID, tuple[int, int]]:
    """Batch-load check pass-rate stats for multiple runs in ONE query.

    Excludes guardrail rows per the check_results consumer contract.
    Returns ``{run_id: (total, passed)}``.
    """
    if not run_ids:
        return {}

    er_result = await session.execute(
        select(
            CheckResult.run_id,
            func.count(CheckResult.id),
            func.sum(case((CheckResult.passed, 1), else_=0)),
        )
        .where(
            CheckResult.run_id.in_(run_ids),
            non_guardrail_check_results_clause(),
        )
        .group_by(CheckResult.run_id)
    )
    check_stats: dict[uuid.UUID, tuple[int, int]] = {}
    for run_id, total, passed in er_result.all():
        check_stats[uuid.UUID(str(run_id))] = (int(total or 0), int(passed or 0))
    return check_stats


def _resolve_batch_meta(
    state: Any,
    runs: list[Run],
) -> tuple[str, uuid.UUID | None]:
    """Batch name + pipeline_id: state row wins, runs table is the fallback.

    Legacy batches (created before FAR-775) have no state row, so the name is
    synthesised from the first run's variant_name.
    """
    batch_name = ""
    if state and state.name:
        batch_name = state.name
    elif runs:
        frozen = runs[0].variant_config_snapshot or {}
        batch_name = f"{frozen.get(_DUP_VARIANT_NAME, 'unknown')} comparison"

    pipeline_id = state.pipeline_id if state else None
    if pipeline_id is None and runs:
        pipeline_id = runs[0].pipeline_id
    return batch_name, pipeline_id


def _resolve_batch_timestamps(
    state: Any,
    runs: list[Run],
) -> tuple[Any, Any]:
    """Batch-level created/updated timestamps: state row wins, runs table falls back."""
    if state:
        return state.created_at, state.updated_at
    if runs:
        return runs[0].created_at, runs[-1].completed_at or runs[-1].created_at
    return None, None


async def _load_batch_detail(
    session: Any,
    *,
    batch_id: uuid.UUID,
    org_id: uuid.UUID,
) -> dict[str, Any]:
    """Load batch detail from the variant_batch_state row + runs table.

    Falls back to synthesizing from runs when no state row exists (legacy
    batches created before FAR-775).
    """
    state = await get_batch_state(session, batch_id=batch_id, org_id=org_id)
    runs = await get_batch_runs(session, org_id=org_id, batch_id=batch_id)

    if not runs and state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_BATCH_NOT_FOUND)

    run_statuses = [r.status for r in runs]
    batch_name, pipeline_id = _resolve_batch_meta(state, runs)
    created_at, updated_at = _resolve_batch_timestamps(state, runs)

    # Check stats: one grouped query across the whole batch (no N+1).
    run_ids = [r.id for r in runs]
    check_stats = await _batch_load_check_stats(session, run_ids)

    # Batch-load check results for all runs in one query (no N+1).
    check_results_by_run = await _batch_load_check_results(session, run_ids)
    capture_by_run = await summarize_capture_degradation_for_runs(session, run_ids=run_ids)

    # Load node outputs for each run (N queries but each is a simple blob read).
    variant_runs: list[dict[str, Any]] = []
    for run in runs:
        node_outputs = await _load_run_blobs(session, run, org_id=org_id)
        variant_runs.append(
            _run_to_variant_run(
                run,
                check_stats=check_stats,
                check_results=check_results_by_run.get(run.id, []),
                node_outputs=node_outputs,
                capture_degradation=capture_by_run.get(run.id, CaptureDegradedSummary()),
            )
        )

    return {
        _DUP_BATCH_ID: str(batch_id),
        "name": batch_name,
        "pipeline_id": str(pipeline_id) if pipeline_id else "",
        _DUP_PIPELINE_NAME: None,
        _DUP_STATUS: _compute_batch_status(run_statuses),
        _DUP_CREATED_AT: created_at.isoformat() if created_at else "",
        "updated_at": updated_at.isoformat() if updated_at else "",
        "runs": variant_runs,
    }


def _summarise_batch_runs(
    run_statuses: list[str],
    *,
    runs: list[Run],
    run_count: int | None = None,
) -> tuple[str, int]:
    """Derive batch status and run_count from run data."""
    return _compute_batch_status(run_statuses), run_count if run_count is not None else len(runs)


# ---------------------------------------------------------------------------
# GET /api/v1/variant-batches — paginated list
# ---------------------------------------------------------------------------


def _legacy_batch_id_filter(
    all_state_ids: Collection[uuid.UUID],
) -> Any:
    """Exclude state-table batch_ids from the legacy scan.

    Excluding ALL org-wide state ids (not just the current page) stops state
    batches being double-counted on pages 2+ (FAR-775). When there are no state
    rows the filter degenerates to ``batch_id IS NOT NULL``.
    """
    if all_state_ids:
        return RunModel.batch_id.notin_(all_state_ids)
    return RunModel.batch_id.isnot(None)


def _build_state_summaries(
    states_items: list[Any],
    all_runs_by_batch: dict[uuid.UUID, list[Run]],
) -> list[dict[str, Any]]:
    """Summaries for FAR-775 state-table batches on the current page."""
    summaries: list[dict[str, Any]] = []
    for st in states_items:
        batch_runs = all_runs_by_batch.get(st.batch_id, [])
        run_statuses = [r.status for r in batch_runs]

        batch_name = st.name or ""

        batch_status, run_count = _summarise_batch_runs(run_statuses, runs=batch_runs)
        summaries.append(
            {
                _DUP_BATCH_ID: str(st.batch_id),
                "name": batch_name,
                _DUP_PIPELINE_NAME: None,
                _DUP_STATUS: batch_status,
                "run_count": run_count,
                _DUP_CAPTURE_DEGRADED: False,
                _DUP_CREATED_AT: st.created_at.isoformat() if st.created_at else "",
            }
        )
    return summaries


async def _build_legacy_summaries(
    session: Any,
    *,
    org_id: uuid.UUID,
    all_state_ids: Collection[uuid.UUID],
    existing_count: int,
    page_size: int,
) -> tuple[int, list[dict[str, Any]], dict[uuid.UUID, list[Run]]]:
    """Synthesised summaries for legacy (pre-FAR-775) batches, plus their total.

    Only fills the remainder of the page after the state-table summaries. Also
    returns the loaded runs per batch so the caller can mark capture-degraded
    summaries from one batched lookup.
    """
    legacy_count_result = await session.execute(
        select(func.count(func.distinct(RunModel.batch_id))).where(
            RunModel.organisation_id == org_id,
            RunModel.batch_id.isnot(None),
            _legacy_batch_id_filter(all_state_ids),
        )
    )
    legacy_total_count = legacy_count_result.scalar_one() or 0

    limit = page_size - existing_count
    if limit <= 0:
        return legacy_total_count, [], {}

    legacy_result = await session.execute(
        select(RunModel.batch_id, func.count(RunModel.id))
        .where(
            RunModel.organisation_id == org_id,
            RunModel.batch_id.isnot(None),
            _legacy_batch_id_filter(all_state_ids),
        )
        .group_by(RunModel.batch_id)
        .order_by(func.min(RunModel.created_at).desc())
        .limit(limit)
    )
    legacy_batch_ids = [uuid.UUID(str(bid)) for bid, _ in legacy_result.all()]

    legacy_runs_by_batch = await list_batch_runs_for_batch_ids(session, org_id=org_id, batch_ids=legacy_batch_ids)

    summaries: list[dict[str, Any]] = []
    for bid in legacy_batch_ids:
        if bid in all_state_ids:
            continue
        legacy_runs = legacy_runs_by_batch.get(bid, [])
        run_statuses = [r.status for r in legacy_runs]
        frozen_first: dict[str, Any] = {}
        if legacy_runs:
            raw = legacy_runs[0].variant_config_snapshot
            if isinstance(raw, dict):
                frozen_first = raw
        batch_name = f"{frozen_first.get(_DUP_VARIANT_NAME, 'unknown')} comparison"
        created_at = legacy_runs[0].created_at if legacy_runs else None
        batch_status, run_count = _summarise_batch_runs(run_statuses, runs=legacy_runs)
        summaries.append(
            {
                _DUP_BATCH_ID: str(bid),
                "name": batch_name,
                _DUP_PIPELINE_NAME: None,
                _DUP_STATUS: batch_status,
                "run_count": run_count,
                _DUP_CAPTURE_DEGRADED: False,
                _DUP_CREATED_AT: created_at.isoformat() if created_at else "",
            }
        )
    return legacy_total_count, summaries, legacy_runs_by_batch


@router.get("", response_model=None)
@handle_db_errors(_CODE_LIST)
async def list_batches(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _session: Any = Depends(get_db_session),
    _principal: TenantPrincipal = require_permission("variant.list"),
) -> dict[str, Any]:
    """List variant batches for the current org ("My comparisons").

    Items come from variant_batch_state rows (FAR-775) when present, and
    legacy batches are synthesised from the runs table. The response shape
    matches the frontend VariantBatchListResponse.
    """
    validate_page(page)
    async with _session.begin():
        await set_rls_org(_session, _principal.organisation_id)
        await set_rls_user_context(_session, _principal.account_id, _principal.org_role)
        org_id = _principal.organisation_id

        # Phase 1: known batches from the state table.
        states_items, states_total = await list_batch_states(_session, org_id=org_id, page=page, page_size=page_size)

        # Collect batch_ids from ALL state rows (org-wide) for legacy exclusion.
        # Using only the current page's IDs would double-count state batches
        # on pages 2+ in the legacy scan (FAR-775).
        all_state_ids = await get_all_state_batch_ids(_session, org_id=org_id)

        # Batch-load runs for the current page's state-row batch_ids (M7).
        known_ids: list[uuid.UUID] = [st.batch_id for st in states_items]
        all_runs_by_batch = await list_batch_runs_for_batch_ids(_session, org_id=org_id, batch_ids=known_ids)

        summaries = _build_state_summaries(states_items, all_runs_by_batch)

        # Phase 2: legacy batches not in the state table (fills the page).
        legacy_total_count, legacy_summaries, legacy_runs_by_batch = await _build_legacy_summaries(
            _session,
            org_id=org_id,
            all_state_ids=all_state_ids,
            existing_count=len(summaries),
            page_size=page_size,
        )
        summaries.extend(legacy_summaries)

        # OBS-07: a capture-degraded batch must not read as plain Complete in
        # "My comparisons". One batched lookup over every run on the page; a
        # batch is degraded when any of its runs has a degraded capture row.
        runs_by_batch = {**all_runs_by_batch, **legacy_runs_by_batch}
        page_run_ids = [run.id for runs in runs_by_batch.values() for run in runs]
        capture_by_run = await summarize_capture_degradation_for_runs(_session, run_ids=page_run_ids) if page_run_ids else {}
        for summary in summaries:
            batch_runs = runs_by_batch.get(uuid.UUID(summary[_DUP_BATCH_ID]), [])
            summary[_DUP_CAPTURE_DEGRADED] = any(capture_by_run.get(run.id, CaptureDegradedSummary()).capture_degraded for run in batch_runs)

        return {
            "items": summaries,
            "total": states_total + legacy_total_count,
        }


# ---------------------------------------------------------------------------
# GET /api/v1/variant-batches/{batch_id} — full detail + runs
# ---------------------------------------------------------------------------


@router.get("/{batch_id}", response_model=None)
@handle_db_errors(_CODE_DETAIL)
async def get_batch(
    batch_id: uuid.UUID,
    _session: Any = Depends(get_db_session),
    _principal: TenantPrincipal = require_permission("variant.list"),
) -> dict[str, Any]:
    """Fetch a single batch's detail + runs by batch_id."""
    async with _session.begin():
        await set_rls_org(_session, _principal.organisation_id)
        await set_rls_user_context(_session, _principal.account_id, _principal.org_role)
        return await _load_batch_detail(
            _session,
            batch_id=batch_id,
            org_id=_principal.organisation_id,
        )


# ---------------------------------------------------------------------------
# DELETE /api/v1/variant-batches/{batch_id} — soft-delete
# ---------------------------------------------------------------------------


@router.delete(
    "/{batch_id}",
    response_model=None,
    dependencies=[
        Depends(
            audited("variant_batch_deleted", "variant_batch", principal_dep=get_current_tenant_user, fail_closed=True),
            scope="function",  # NOSONAR python:S930 - valid FastAPI Depends() kwarg; bundled signature is stale
        )
    ],
)
@handle_db_errors(_CODE_DELETE)
async def delete_batch(
    batch_id: uuid.UUID,
    _session: Any = Depends(get_db_session),
    _principal: TenantPrincipal = require_permission("variant.delete"),
) -> dict[str, str]:
    """Soft-delete a batch: hides it from 'My comparisons' but keeps
    the compare URL + run links working.
    """
    async with _session.begin():
        await set_rls_org(_session, _principal.organisation_id)
        await set_rls_user_context(_session, _principal.account_id, _principal.org_role)
        org_id = _principal.organisation_id
        found = await soft_delete_batch_state(_session, batch_id=batch_id, org_id=org_id)
        if not found:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_BATCH_NOT_FOUND)
        return {}


# ---------------------------------------------------------------------------
# POST /api/v1/variant-batches/{batch_id}/re-fire — re-fire batch
# ---------------------------------------------------------------------------


@router.post(
    "/{batch_id}/re-fire",
    response_model=VariantBatchDetailResponse,
    dependencies=[Depends(audited("variant_batch_refired", "variant_batch", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_RE_FIRE)
async def re_fire_batch(
    batch_id: uuid.UUID,
    _session: Any = Depends(get_db_session),
    _principal: TenantPrincipal = require_permission("variant.run"),
) -> dict[str, Any]:
    """Re-fire a batch from its frozen definition.

    Loads the original batch state, resolves the variant group + pipeline,
    and fires a fresh batch with the same input payload. Returns the new
    batch detail (with new batch_id).
    """
    async with _session.begin():
        await set_rls_org(_session, _principal.organisation_id)
        await set_rls_user_context(_session, _principal.account_id, _principal.org_role)
        org_id = _principal.organisation_id

        state = await get_batch_state(_session, batch_id=batch_id, org_id=org_id)
        if state is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_BATCH_NOT_FOUND)

        # Re-resolve the variant group from the original snapshot.
        group_id = state.variant_group_id
        if group_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Batch has no source variant group — cannot re-fire",
            )

        group = await get_variant_group(_session, group_id=group_id)
        if group is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Source variant group no longer exists",
            )

        # M9: org defense-in-depth — verify group belongs to this org.
        if group.organisation_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=MSG_BATCH_NOT_FOUND,
            )

        await enforce_run_start_team_gate(_session, _principal, group.pipeline_id)

        results = await run_variant_batch(
            _session,
            org_id=org_id,
            group=group,
            input_payload=state.input_payload or {},
            account_id=_principal.account_id,
            trigger_type="manual",
        )

        if results is None or not results:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="variant_group_quota_exceeded",
            )

        # C2: Extract new batch_id from the first run's snapshot — hard fail
        # if extraction fails (never fall back to old batch_id).
        first_run_snap: dict[str, Any] = {}
        raw_first = results[0].get("frozen_snapshot") or results[0].get("variant")
        if isinstance(raw_first, dict):
            first_run_snap = raw_first
        new_batch_id_raw = first_run_snap.get(_DUP_BATCH_ID)
        if not new_batch_id_raw:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="re-fire could not determine the new batch id",
            )
        new_batch_id = uuid.UUID(str(new_batch_id_raw))

        return await _load_batch_detail(
            _session,
            batch_id=new_batch_id,
            org_id=org_id,
        )
