"""Application services for the run-start use cases.

The run routes are the API's highest-coupling module: the manual-trigger and
rerun handlers had grown the whole admission use case (snapshot creation, graph
and entry-node validation, trigger rate limiting, run-row insertion, relationship
eager-attachment) inline, interleaved with HTTP-specific error mapping. This
module owns that orchestration so the route keeps only the parts that are
genuinely HTTP: authentication/authorisation dependencies, the transaction
boundary, and mapping a refusal to a status code and body.

The service stays inside the caller's transaction and RLS context - it never
opens a session, commits, or starts its own transaction. That matters for
correctness (a rejected trigger must not leave a committed run row) and for
tenancy (``SET LOCAL app.organisation_id`` is applied by the route before this
runs, so every read here is already clamped to the principal's organisation).

Refusals are raised as ``HTTPException`` on purpose: the route's existing
``except`` ladder maps the rest of the run-start refusals (rate-limit conflicts,
snapshot-lock contention, paused triggers, archived pipelines), and a service
that raised a parallel exception taxonomy would have to be mapped a second time
for a second HTTP surface. The status code and detail live next to the check
that produces them, which is what keeps the contract in one place.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.team_scope import enforce_principal_team_scope, evaluate_team_gate
from farna.auth.jwt import TenantPrincipal
from farna.composition_root.execution_environment import execution_environment_refusal_message
from farna.composition_root.installation import AssembledInstallationBindings, mint_installation_bindings
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.core.trigger_engine import TriggerEngine
from farna.db.crud.environment_profile import get_environment_profile
from farna.db.crud.pipeline import get_pipeline
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.db.crud.run import create_run
from farna.db.models.agent import Agent
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import TERMINAL_STATUSES, Run
from farna.ports import BindingRefusedError, UnboundSlotError


@dataclass(frozen=True)
class ManualRunCommand:
    """The inputs a ``POST /api/v1/runs`` request contributes to the use case.

    Deliberately not the route's Pydantic request model: the service must not
    depend on the HTTP wire shape, so the three fields the use case actually
    needs are lifted out at the boundary.
    """

    pipeline_id: uuid.UUID
    input_payload: dict[str, Any]
    work_item_refs: list[dict[str, Any]] | None = None


def _find_entry_candidates(graph_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the graph's entry nodes (those with no incoming edge).

    Raises 422 when the graph is empty or has no entry node (a cycle
    references every node as a target).
    """
    nodes = graph_json.get("nodes", [])
    if not nodes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pipeline graph has no nodes",
        )

    target_ids: set[str] = set()
    for edge in graph_json.get("edges", []):
        target_id = edge.get("target_node_id")
        if target_id is None:
            target_id = edge.get("target")
        if target_id is not None:
            target_ids.add(str(target_id))
    entry_candidates = [n for n in nodes if str(n.get("id")) not in target_ids]
    if not entry_candidates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pipeline graph has no entry node (cycle detected)",
        )
    return entry_candidates


async def _require_valid_entry_agent(session: AsyncSession, entry_node: dict[str, Any]) -> None:
    """Raise 422 when the entry node's agent id is invalid or the agent is missing."""
    agent_id_str = entry_node.get("agent_id")
    if agent_id_str is None:
        return
    agent_result = await session.execute(select(Agent).where(Agent.id == uuid.UUID(str(agent_id_str))))
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Entry agent {agent_id_str} not found",
        )


async def _validate_run_input_basics(
    session: AsyncSession,
    graph_json: dict[str, Any],
    input_payload: dict[str, Any],
) -> None:
    """Basic pre-run input health checks (not full schema validation).

    Verifies the entry node exists, its agent is valid, and input is a dict.
    Full schema-definition validation is delegated to graph_validator at
    run time after snapshot creation.
    """
    entry_candidates = _find_entry_candidates(graph_json)
    entry_node = entry_candidates[0]
    if entry_node.get("agent_id") is None:
        return
    await _require_valid_entry_agent(session, entry_node)

    if not isinstance(input_payload, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Input payload must be a JSON object",
        )


async def _enforce_trigger_rate_limit(
    session: AsyncSession,
    pipeline: Pipeline,
    input_payload: dict[str, Any],
) -> str | None:
    """Enforce the pipeline's max-triggers rate limit; returns the limit key.

    Returns None when no rate limit is configured. Raises 429 when the window
    is exhausted — the caller must not create the run.
    """
    rl = pipeline.rate_limit_config
    if not rl or not rl.get("max_triggers"):
        return None
    key = TriggerEngine._compute_rate_limit_key(input_payload, rl)
    recent_count = await TriggerEngine._count_recent_rate_limited(session, pipeline.id, key, int(rl.get("window_seconds", 3600)))
    if recent_count >= int(rl["max_triggers"]):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded: {rl['max_triggers']} triggers per {rl.get('window_seconds', 3600)}s",
        )
    return key


async def mint_run_installation_bindings(
    session: AsyncSession,
    snapshot: PipelineSnapshot,
) -> AssembledInstallationBindings | None:
    """Validate the snapshot's bound execution-environment slot at run-creation mint.

    Runs inside the caller's transaction before any run row is inserted or job
    starts. A snapshot with no environment-profile binding keeps the legacy
    profile-less route, while a bound profile is selected and assembled by the
    composition root; an unbound required slot or an ineligible binding fails
    closed naming the slot and requirement.
    """
    raw_profile_id = getattr(snapshot, "environment_profile_id", None)
    if not isinstance(raw_profile_id, uuid.UUID):
        return None
    profile = await get_environment_profile(session, raw_profile_id)
    if profile is None:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"bound environment profile {raw_profile_id} was not found",
        )
    return mint_installation_bindings(profile)


def _run_mint_http_error(exc: UnboundSlotError | BindingRefusedError) -> HTTPException:
    """Map a run-creation mint refusal to a fail-closed 409 conflict."""
    detail = execution_environment_refusal_message(exc.decision) if isinstance(exc, BindingRefusedError) else str(exc)
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


async def _require_run_mint_bindings(
    session: AsyncSession,
    snapshot: PipelineSnapshot,
) -> AssembledInstallationBindings | None:
    try:
        return await mint_run_installation_bindings(session, snapshot)
    except (UnboundSlotError, BindingRefusedError) as exc:
        raise _run_mint_http_error(exc) from exc


async def create_manual_run(
    session: AsyncSession,
    principal: TenantPrincipal,
    command: ManualRunCommand,
) -> Run:
    """Create a manually-triggered run: snapshot, validate, rate-limit, insert.

    Runs inside the caller's transaction (RLS already set). Order matters —
    snapshot creation and input validation happen before the rate-limit check
    so a rejected trigger never leaves a dangling snapshot.
    """
    pipeline = await get_pipeline(session, command.pipeline_id, organisation_id=principal.organisation_id)
    if pipeline is None:
        raise HTTPException(status_code=404, detail=f"Pipeline {command.pipeline_id} not found")
    # FAR-2880: a team-scoped credential is confined to its own team on the
    # RESOLVED pipeline owner, before any run row exists. The request-time body
    # resolver (``resolve_trigger_run_team_scope``) only bounds a TEAM-PRIVATE
    # pipeline, so without this a team-A key could trigger runs on a
    # team-B-owned ORG-VISIBLE pipeline.
    enforce_principal_team_scope(principal, pipeline.owner_team_id)
    snapshot = await create_snapshot_from_live_graph(
        session,
        pipeline_id=pipeline.id,
        account_id=principal.account_id,
    )
    if snapshot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pipeline {command.pipeline_id} not found",
        )
    await _validate_run_input_basics(session, snapshot.graph_json, command.input_payload)
    rate_limit_key = await _enforce_trigger_rate_limit(session, pipeline, command.input_payload)
    await _require_run_mint_bindings(session, snapshot)
    run = await create_run(
        session,
        org_id=principal.organisation_id,
        pipeline_id=pipeline.id,
        snapshot_id=snapshot.id,
        trigger_type="manual",
        input_payload=command.input_payload,
        rate_limit_key=rate_limit_key,
        # FAR-794 slice 2a: caller-supplied refs; provenance is engine-assigned
        # (caller) inside create_run — the wire source is never trusted.
        work_item_refs=command.work_item_refs,
        # FAR-620 run attribution: the CALLER's account (the account of the
        # authenticating credential, NOT the human operator behind it). This
        # enables the reject→correction guardrail dispatch for manually
        # triggered runs and closes the MCP/REST stamping asymmetry.
        account_id=principal.account_id,
    )
    # Attach the already-loaded pipeline so _build_run_response can read
    # run.pipeline.name without a lazy load. Otherwise the relationship is
    # lazy-loaded after the transaction has committed, which raises
    # "Autobegin is disabled" on sessions configured with autobegin=False
    # (e.g. the integration-test session) and turns POST /api/v1/runs into a
    # 500 even though the run was created successfully.
    run.pipeline = pipeline
    # FAR-1838: same attach pattern for the snapshot just created, so
    # _build_run_response can surface snapshot_version without a second fetch.
    run.snapshot = snapshot
    return run


async def _require_rerun_team_gate(session: AsyncSession, principal: TenantPrincipal, pipeline: Pipeline) -> None:
    """Apply the new-run team gate to the pipeline a rerun would execute.

    The same ``evaluate_team_gate`` matrix that ``trigger_run`` reaches through
    its team dependency, evaluated on the pipeline's CURRENT owner and
    visibility: the rerun is a new run of that pipeline, so the source run's
    stamped owner does not decide who may start it.

    ``evaluate_team_gate`` bounds a team-scoped credential only on a
    team-private row, so the credential's own team boundary is applied here on
    the resolved owner as well — exactly what ``POST /runs`` does in
    ``create_manual_run``. Without it a team-A key could re-run a run it can
    see on an ORG-VISIBLE pipeline that has since been handed to team B, while
    the same key is refused a fresh run on that pipeline.
    """
    denial = await evaluate_team_gate(
        session,
        owner_team_id=pipeline.owner_team_id,
        visibility=pipeline.visibility,
        account_id=principal.account_id,
        org_role=principal.org_role,
        team_key_id=principal.team_id,
    )
    if denial is not None:
        raise HTTPException(status_code=denial.status_code, detail=denial.detail)
    enforce_principal_team_scope(principal, pipeline.owner_team_id)


async def create_rerun_run(
    session: AsyncSession,
    principal: TenantPrincipal,
    source_run: Run,
) -> Run:
    """Create a rerun of a terminal run: same snapshot, copied input payload.

    Runs inside the caller's transaction (RLS already set). The rerun is
    pinned to the SOURCE run's ``snapshot_id`` — no fresh snapshot is created —
    so it executes exactly what the source run executed, not whatever the live
    graph says today. The input payload is copied server-side from the source
    row (the request body carries no payload, so callers cannot smuggle a
    different one in). Lineage: ``trigger_type='rerun'`` and
    ``parent_run_id=<source run id>``.

    Rate-limit bypass (deliberate): the source run already consumed a trigger
    slot when it was originally created; a rerun is operator-initiated
    recovery/re-execution, not a new trigger, so the pipeline's
    ``max_triggers`` rate limit must not block it.
    """
    if source_run.status not in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Run is not in a terminal status: {source_run.status} - only completed or failed runs can be re-run"),
        )

    # Defence-in-depth: the column is NOT NULL, but a defensive 409 beats a
    # 500 for legacy/pre-migration rows that somehow lack the pin.
    if source_run.snapshot_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Source run has no snapshot to re-execute",
        )

    pipeline = await get_pipeline(session, source_run.pipeline_id, organisation_id=principal.organisation_id)
    if pipeline is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pipeline {source_run.pipeline_id} not found",
        )
    await _require_rerun_team_gate(session, principal, pipeline)

    snapshot_result = await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.id == source_run.snapshot_id))
    snapshot = snapshot_result.scalar_one_or_none()
    if snapshot is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Source run's snapshot is missing",
        )

    # Server-side payload copy: a rerun always re-sends exactly what the
    # source run received. deepcopy so the new run's payload never aliases the
    # ORM instance's loaded dict.
    copied_payload = deepcopy(source_run.input_payload) if isinstance(source_run.input_payload, dict) else {}

    await _validate_run_input_basics(session, snapshot.graph_json, copied_payload)
    await _require_run_mint_bindings(session, snapshot)

    run = await create_run(
        session,
        org_id=principal.organisation_id,
        pipeline_id=pipeline.id,
        snapshot_id=source_run.snapshot_id,
        trigger_type="rerun",
        input_payload=copied_payload,
        # FAR-620 attribution: the rerun belongs to the CALLER's account.
        account_id=principal.account_id,
        parent_run_id=source_run.id,
        # No rate_limit_key — the rerun bypasses the pipeline trigger rate
        # limit (see docstring). No trigger_id — operator-initiated, not
        # trigger-initiated, so the org pause gate treats it as exempt.
    )
    # Attach the already-loaded pipeline so _build_run_response can read
    # run.pipeline.name without a lazy load (same autobegin rationale as the
    # manual trigger path).
    run.pipeline = pipeline
    # FAR-1838: the source snapshot is already in hand from the validation
    # read above — attach it so the response carries snapshot_version without
    # re-querying the same row (a run whose snapshot is loaded must never be
    # fetched twice).
    run.snapshot = snapshot
    return run
