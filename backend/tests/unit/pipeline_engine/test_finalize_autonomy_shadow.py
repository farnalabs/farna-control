"""FAR-1176: the shared finalization tail runs the shadow autonomy evaluator.

Proves the post-terminalization trigger is wired, receives the run's org and
pipeline, and is failure-isolated (a telemetry failure never breaks
terminalization; cancellation still propagates).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.pipeline_engine.executor import PipelineExecutor

_SHADOW_TARGET = "farna.core.pipeline_engine.executor.run_autonomy_shadow_evaluation"


def _executor() -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock(), notifier=None)
    executor._session_factory = MagicMock()  # type: ignore[assignment]
    return executor


async def _drive(executor: PipelineExecutor, *, shadow: Any) -> tuple[uuid.UUID, uuid.UUID]:
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    final_run = MagicMock()
    final_run.status = "complete"
    final_run.error_code = None
    with (
        patch.object(executor, "_alert_provider_failure", new=AsyncMock()),
        patch.object(executor, "_dispatch_terminal_status_notification", new=AsyncMock()),
        patch.object(executor, "_run_post_terminal_evidence_probes", new=AsyncMock()),
        patch.object(executor, "_seal_run_teardown", new=AsyncMock()),
        patch(_SHADOW_TARGET, new=shadow),
    ):
        await executor._run_post_finalize_side_effects(
            run_id=run_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            final_status="complete",
            error_code=None,
            final_run=final_run,
            completed_node_outputs={},
        )
    return org_id, pipeline_id


@pytest.mark.asyncio
async def test_post_finalize_invokes_shadow_evaluator() -> None:
    executor = _executor()
    shadow = AsyncMock()
    org_id, pipeline_id = await _drive(executor, shadow=shadow)
    assert shadow.await_count == 1
    kwargs = shadow.await_args.kwargs
    assert kwargs["org_id"] == org_id
    assert kwargs["pipeline_id"] == pipeline_id
    assert shadow.await_args.args[0] is executor._session_factory


@pytest.mark.asyncio
async def test_shadow_evaluator_failure_is_isolated() -> None:
    executor = _executor()
    shadow = AsyncMock(side_effect=RuntimeError("evaluator boom"))
    org_id, pipeline_id = await _drive(executor, shadow=shadow)
    assert org_id is not None
    assert pipeline_id is not None
    assert shadow.await_count == 1


@pytest.mark.asyncio
async def test_shadow_evaluator_cancellation_propagates() -> None:
    executor = _executor()
    shadow = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await _drive(executor, shadow=shadow)
