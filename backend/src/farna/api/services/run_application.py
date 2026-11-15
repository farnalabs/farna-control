"""Application services for run admission use cases.

This module is the narrow boundary between run routes and the persistence layer
for run creation.  The route owns HTTP dependencies and response/error mapping;
the service owns the transaction-local orchestration of snapshots, validation,
and run-row creation.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.jwt import TenantPrincipal
from farna.core.trigger_engine import TriggerEngine
from farna.db.crud.pipeline import get_pipeline
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.db.crud.run import create_run
from farna.db.models.agent import Agent
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import TERMINAL_STATUSES, Run


@dataclass(frozen=True)
class ManualRunCommand:
    """Inputs needed to create a manually triggered run."""

    pipeline_id: UUID
    input_payload: dict[str, Any]
    work_item_refs: list[dict[str, Any]] | None


async def _require_valid_entry_agent(session: AsyncSession, entry_node: dict[str, Any]) -> None:
    """Raise 422 when the entry node's agent id is invalid or missing."""
    agent_id_str = entry_node.get("agent_id")
    if agent_id_str is None:
        return
    agent_result = await session.execute(select(Agent).where(Agent.id == UUID(str(agent_id_str))))
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Entry agent {agent_id_str} not found",
        )


async def _validate_run_input_basics(
    session: AsyncSession,
    graph_json: dict[str, Any],
    input_payload: Any,
) -> None:
    """Perform the basic checks required before a run row is inserted."""
    nodes = graph_json.get("nodes", [])
    if not nodes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pipeline graph has no nodes",
        )
    target_ids = {str(target_id) for edge in graph_json.get("edges", []) for target_id in [edge.get("target_node_id", edge.get("target"))] if target_id is not None}
    entry_candidates = [node for node in nodes if str(node.get("id")) not in target_ids]
    if not entry_candidates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pipeline graph has no entry node (cycle detected)",
        )
    await _require_valid_entry_agent(session, entry_candidates[0])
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
    """Return the admission key or raise 429 when the trigger window is full."""
    rate_limit = pipeline.rate_limit_config
    if not rate_limit or not rate_limit.get("max_triggers"):
        return None
    key = TriggerEngine._compute_rate_limit_key(input_payload, rate_limit)
    recent_count = await TriggerEngine._count_recent_rate_limited(
        session,
        pipeline.id,
        key,
        int(rate_limit.get("window_seconds", 3600)),
    )
    if recent_count >= int(rate_limit["max_triggers"]):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded: {rate_limit['max_triggers']} triggers per {rate_limit.get('window_seconds', 3600)}s",
        )
    return key


async def create_manual_run(
    session: AsyncSession,
    principal: TenantPrincipal,
    command: ManualRunCommand,
    *,
    get_pipeline_fn: Callable[..., Awaitable[Pipeline | None]] | None = None,
    create_snapshot_fn: Callable[..., Awaitable[PipelineSnapshot | None]] | None = None,
    create_run_fn: Callable[..., Awaitable[Run]] | None = None,
    validate_input_fn: Callable[..., Awaitable[None]] | None = None,
    rate_limit_fn: Callable[..., Awaitable[str | None]] | None = None,
) -> Run:
    """Create a manual run while preserving the caller's transaction and RLS."""
    pipeline = await (get_pipeline_fn or get_pipeline)(session, command.pipeline_id, organisation_id=principal.organisation_id)
    if pipeline is None:
        raise HTTPException(status_code=404, detail=f"Pipeline {command.pipeline_id} not found")
    snapshot = await (create_snapshot_fn or create_snapshot_from_live_graph)(
        session,
        pipeline_id=command.pipeline_id,
        account_id=principal.account_id,
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"Pipeline {command.pipeline_id} not found")
    await (validate_input_fn or _validate_run_input_basics)(session, snapshot.graph_json, command.input_payload)
    rate_limit_key = await (rate_limit_fn or _enforce_trigger_rate_limit)(session, pipeline, command.input_payload)
    run = await (create_run_fn or create_run)(
        session,
        org_id=principal.organisation_id,
        pipeline_id=command.pipeline_id,
        snapshot_id=snapshot.id,
        trigger_type="manual",
        input_payload=command.input_payload,
        rate_limit_key=rate_limit_key,
        work_item_refs=command.work_item_refs,
        account_id=principal.account_id,
    )
    run.pipeline = pipeline
    run.snapshot = snapshot
    return run


async def create_rerun_run(
    session: AsyncSession,
    principal: TenantPrincipal,
    source_run: Run,
    *,
    get_pipeline_fn: Callable[..., Awaitable[Pipeline | None]] | None = None,
    create_run_fn: Callable[..., Awaitable[Run]] | None = None,
    validate_input_fn: Callable[..., Awaitable[None]] | None = None,
) -> Run:
    """Create a rerun pinned to the source run's immutable snapshot."""
    if source_run.status not in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Run is not in a terminal status: {source_run.status} - only completed or failed runs can be re-run"),
        )
    if source_run.snapshot_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Source run has no snapshot to re-execute")
    pipeline = await (get_pipeline_fn or get_pipeline)(session, source_run.pipeline_id, organisation_id=principal.organisation_id)
    if pipeline is None:
        raise HTTPException(status_code=404, detail=f"Pipeline {source_run.pipeline_id} not found")
    snapshot_result = await session.execute(select(PipelineSnapshot).where(PipelineSnapshot.id == source_run.snapshot_id))
    snapshot = snapshot_result.scalar_one_or_none()
    if snapshot is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Source run's snapshot is missing")
    copied_payload = deepcopy(source_run.input_payload) if isinstance(source_run.input_payload, dict) else {}
    await (validate_input_fn or _validate_run_input_basics)(session, snapshot.graph_json, copied_payload)
    run = await (create_run_fn or create_run)(
        session,
        org_id=principal.organisation_id,
        pipeline_id=pipeline.id,
        snapshot_id=source_run.snapshot_id,
        trigger_type="rerun",
        input_payload=copied_payload,
        account_id=principal.account_id,
        parent_run_id=source_run.id,
    )
    run.pipeline = pipeline
    run.snapshot = snapshot
    return run
