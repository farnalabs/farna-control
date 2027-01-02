"""FAR-3052 — a retry the dispatcher will not honour must not strand the run.

Observed on a real install: a ``sandbox_agent`` node died with
``SandboxNodeFailedError`` (the container never wrote ``/home/user/output.json``).
The attempt row was closed correctly with ``terminal_reason="reset"``, but the run
row was left ``status="pending"`` with ``error_code`` and ``error_detail`` NULL
for ~5 minutes, and was then closed by a background sweep under a code that was
NOT the failure's own. While pending the run appeared in no dashboard bucket.

The mechanism this module pins: every retry the executor grants is honoured by
the SAQ JOB RETRY — ``_fenced_pending_reset`` clears the status/error and the
caller re-raises so the transport re-processes the job, whose claim re-takes the
``pending`` row. The executor's own budget (``settings.saq_run_retries`` clamped
by the pipeline policy) normally agrees with the job's ``retries``, but it is a
DERIVED number: a superseded or watchdog-stalled attempt consumes a job attempt
without an admitted execution, so the transport can be on its last attempt while
the executor still believes attempts remain. There the executor granted a reset
nobody would honour and the run had no owner.

The guard: the job boundary publishes its verdict (``saq_worker._job_will_retry``
-> the executor's ``transport_retry_available``), and BOTH reset-granting paths
refuse the reset when the verdict is "no further attempt", so the normal
terminal write lands immediately WITH the failure's own code.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langgraph.errors import NodeCancelledError

from farna.core import saq_worker as sw
from farna.core.pipeline_engine import PipelineExecutor
from farna.core.pipeline_engine import executor as ex
from farna.core.pipeline_engine import retry_policy as retry_policy_module
from farna.core.pipeline_engine.node_runner import SandboxNodeFailedError
from farna.core.pipeline_engine.retry_policy import (
    _can_fenced_requeue,
    can_retry_after_policy,
    maybe_retry_after_policy,
)

ORG = uuid.uuid4()
RUN = uuid.uuid4()


def _no_output_failure() -> SandboxNodeFailedError:
    """The failure shape the install actually hit (base class, no output.json)."""
    return SandboxNodeFailedError("agent produced no /home/user/output.json", node_id="n1")


# ---------------------------------------------------------------------------
# 1. The job boundary's verdict
# ---------------------------------------------------------------------------


def test_verdict_is_true_while_the_job_has_another_attempt() -> None:
    job = SimpleNamespace(retryable=True)
    assert sw._job_will_retry(job) is True


def test_verdict_is_false_on_the_last_permitted_attempt() -> None:
    """The exact stranding boundary: this attempt is the transport's last."""
    job = SimpleNamespace(retryable=False)
    assert sw._job_will_retry(job) is False


def test_verdict_falls_back_to_retries_over_attempts() -> None:
    """``Job.retryable`` is ``retries > attempts``; read it when the flag is gone."""
    assert sw._job_will_retry(SimpleNamespace(retries=5, attempts=2)) is True
    assert sw._job_will_retry(SimpleNamespace(retries=5, attempts=5)) is False


def test_verdict_is_unknown_without_a_job() -> None:
    assert sw._job_will_retry(None) is None


def test_verdict_is_unknown_without_a_readable_budget() -> None:
    """No verdict — never "no retry": an unknown budget must keep old behaviour."""
    assert sw._job_will_retry(SimpleNamespace()) is None


def test_verdict_does_not_read_a_boolean_flag_as_a_budget() -> None:
    """``bool`` is an ``int``: a stray flag must not answer "retry available"."""
    assert sw._job_will_retry(SimpleNamespace(retries=True, attempts=0)) is None


# ---------------------------------------------------------------------------
# 2. The gate: a transient requeue is refused when nothing will honour it
# ---------------------------------------------------------------------------


def _gate(**overrides: Any) -> bool:
    kwargs: dict[str, Any] = {
        "execution_attempt_count": 1,
        "retries": 5,
        "superseded": False,
        "stalled": False,
        "script_lease_ok": True,
        "graph_idempotent": True,
    }
    kwargs.update(overrides)
    return _can_fenced_requeue(**kwargs)


def test_gate_refuses_the_requeue_when_the_dispatcher_will_not_retry() -> None:
    """PROVE-THE-FIX (gate level): budget remains, but nobody will spend it."""
    assert _gate(transport_retry_available=False) is False


def test_gate_grants_the_requeue_when_the_dispatcher_has_another_attempt() -> None:
    assert _gate(transport_retry_available=True) is True


def test_gate_is_unchanged_when_the_verdict_is_unknown() -> None:
    """No verdict preserves the pre-FAR-3052 decision exactly."""
    assert _gate(transport_retry_available=None) is True
    assert _gate(transport_retry_available=None, execution_attempt_count=5) is False


def test_retry_policy_gate_refuses_the_redispatch_when_nothing_will_honour_it() -> None:
    assert can_retry_after_policy(1, 3, False, True, transport_retry_available=False) is False
    assert can_retry_after_policy(1, 3, False, True, transport_retry_available=True) is True


# ---------------------------------------------------------------------------
# 3. The composed transient decision terminalises at the failure point
# ---------------------------------------------------------------------------


def _transient_executor(*, execution_attempt_count: int, verdict: bool | None) -> Any:
    executor = object.__new__(PipelineExecutor)
    executor._claim_token = "tok"
    executor._load_transient_state = AsyncMock(return_value=(execution_attempt_count, "tok", None, False, "pipeline:1"))
    executor._idempotency_gate_ok = MagicMock(return_value=False)
    executor._script_lease_ok = AsyncMock(return_value=True)
    executor._fenced_pending_reset = AsyncMock(return_value=1)
    executor._cleanup_run_resources = AsyncMock()
    executor._record_attempt_reset = AsyncMock()
    executor.transport_retry_available = verdict
    return executor


async def _transient_decision(executor: Any, *, policy: Any = None) -> dict[str, Any]:
    with patch("farna.settings.get_settings", return_value=SimpleNamespace(saq_run_retries=5)):
        return await executor._decide_transient_failure(
            exc=_no_output_failure(),
            run_id=RUN,
            org_id=ORG,
            graph_json={"nodes": [{"id": "n1"}], "edges": []},
            graph_idempotent=True,
            model_backend_hub=None,
            connector_hub=None,
            broker=MagicMock(),
            stall_requested=None,
            pipeline_retry_policy=policy,
        )


async def test_a_failure_on_the_dispatchers_last_attempt_terminalises_immediately() -> None:
    """PROVE-THE-FIX (composed): the run ends WITH its own code, not pending.

    Pre-change this returned ``{"decision": "requeue"}``: the run was reset to
    ``pending`` with its error code cleared and no owner, and the fix's absence
    is exactly the reported 5-minute limbo.
    """
    executor = _transient_executor(execution_attempt_count=1, verdict=False)

    decision = await _transient_decision(executor)

    assert decision["decision"] == "terminal"
    assert decision["final_status"] == "failed"
    assert decision["error_code"] == "sandbox.no_output_json"
    executor._fenced_pending_reset.assert_not_awaited()
    executor._record_attempt_reset.assert_not_awaited()


async def test_the_same_failure_still_requeues_while_an_attempt_remains() -> None:
    executor = _transient_executor(execution_attempt_count=1, verdict=True)

    decision = await _transient_decision(executor)

    assert decision["decision"] == "requeue"
    executor._fenced_pending_reset.assert_awaited_once()


async def test_an_unknown_verdict_still_requeues() -> None:
    """No verdict (an executor driven outside a SAQ job) keeps the old behaviour."""
    executor = _transient_executor(execution_attempt_count=1, verdict=None)

    decision = await _transient_decision(executor)

    assert decision["decision"] == "requeue"


def _policy_request(*, transport_verdict: bool | None) -> Any:
    return retry_policy_module._RetryPolicyRequest(
        run_id=RUN,
        org_id=ORG,
        pipeline_retry_policy={"on": ["failure"], "max_retries": 2},
        final_status="failed",
        error_code="sandbox.no_output_json",
        error_detail="no output.json",
        is_correction_run=False,
        graph_idempotent=True,
        graph_json={"nodes": [{"id": "n1"}], "edges": []},
        model_backend_hub=None,
        connector_hub=None,
        broker=MagicMock(),
        claim_token="tok",
        fenced_pending_reset_fn=AsyncMock(return_value=1),
        cleanup_run_resources_fn=AsyncMock(),
        record_attempt_reset_fn=AsyncMock(),
        probe_script_lease_fn=AsyncMock(return_value=True),
        read_retry_attempt_state_fn=AsyncMock(return_value=(1, "tok", None)),
        graph_has_script_mode_fn=ex._graph_has_script_mode,
        node_timeouts=(),
        transport_retry_available=transport_verdict,
    )


async def test_the_run_level_policy_does_not_redispatch_on_the_last_attempt() -> None:
    """The retry_policy path re-dispatches through the SAME SAQ retry — same guard."""
    redispatch = AsyncMock()
    with patch.object(retry_policy_module, "_redispatch_after_policy", redispatch):
        decision = await maybe_retry_after_policy(_policy_request(transport_verdict=False))

    assert decision == "none"
    redispatch.assert_not_awaited()


async def test_the_run_level_policy_still_redispatches_while_an_attempt_remains() -> None:
    redispatch = AsyncMock(side_effect=ex.RunRetryPolicyError("failed", 2))
    with (
        patch.object(retry_policy_module, "_redispatch_after_policy", redispatch),
        pytest.raises(ex.RunRetryPolicyError),
    ):
        await maybe_retry_after_policy(_policy_request(transport_verdict=True))

    redispatch.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. The attempt row keeps a CODE, not a raw exception class
# ---------------------------------------------------------------------------


async def test_a_confirmed_reset_records_the_mapped_code_not_the_class_name() -> None:
    """The attempt row is the only record the reset leaves behind.

    It used to carry ``"SandboxNodeFailedError"`` — a raw class name in a
    registry-code column, which no reader can bucket and which disagrees with
    the code the run itself carries. The class name survives in the detail.
    """
    executor = _transient_executor(execution_attempt_count=1, verdict=True)

    await _transient_decision(executor)

    executor._record_attempt_reset.assert_awaited_once()
    assert executor._record_attempt_reset.await_args is not None
    assert executor._record_attempt_reset.await_args.kwargs["error_code"] == "sandbox.no_output_json"


async def test_a_plain_node_cancellation_uses_its_canonical_code() -> None:
    """A bare NodeCancelledError canonicalizes to its registered alias code."""
    executor = _transient_executor(execution_attempt_count=1, verdict=True)

    with patch("farna.settings.get_settings", return_value=SimpleNamespace(saq_run_retries=5)):
        decision = await executor._decide_transient_failure(
            exc=NodeCancelledError("transient sandbox failure"),
            run_id=RUN,
            org_id=ORG,
            graph_json={"nodes": [{"id": "n1"}], "edges": []},
            graph_idempotent=True,
            model_backend_hub=None,
            connector_hub=None,
            broker=MagicMock(),
            stall_requested=None,
            pipeline_retry_policy=None,
        )

    assert decision["decision"] == "requeue"
    assert executor._record_attempt_reset.await_args.kwargs["error_code"] == "harness.sdk_task_cancelled"


# ---------------------------------------------------------------------------
# 5. Wiring: the job boundary publishes its verdict onto the executor
# ---------------------------------------------------------------------------


async def _run_execute_run(job: Any) -> Any:
    async def _pass_through(aeng: Any, **kwargs: Any) -> dict[str, str]:
        await kwargs["execute_fn"]()
        return {"status": "complete"}

    with (
        patch.object(sw, "_get_async_engine", return_value=MagicMock()),
        patch("farna.core.deploy_drain_gate.defer_sandbox_run_by_deploy_drain", new_callable=AsyncMock, return_value=False),
        patch("farna.core.pipeline_execution.claim_run_async", new_callable=AsyncMock, return_value="tok-claim"),
        patch("farna.core.pipeline_execution.load_and_setup", new_callable=AsyncMock) as load,
        patch("farna.core.pipeline_execution.mark_complete", new_callable=AsyncMock),
        patch("farna.core.pipeline_execution.run_executor_with_watchdog", side_effect=_pass_through),
        patch("farna.core.pipeline_execution.DispatchPhaseWriter", return_value=None),
    ):
        run = MagicMock()
        run.input_payload = {}
        executor = MagicMock()
        executor.execute = AsyncMock()
        load.return_value = (run, executor)
        await sw.execute_run({"job": job}, run_id=str(RUN), org_id=str(ORG))
    return executor


async def test_execute_run_publishes_a_last_attempt_verdict_to_the_executor() -> None:
    """PROVE-THE-FIX (wiring): without this the executor never learns the truth."""
    job = MagicMock()
    job.update = AsyncMock()
    job.retryable = False

    executor = await _run_execute_run(job)

    assert executor.transport_retry_available is False


async def test_execute_run_publishes_a_retry_available_verdict() -> None:
    job = MagicMock()
    job.update = AsyncMock()
    job.retryable = True

    executor = await _run_execute_run(job)

    assert executor.transport_retry_available is True


def test_attempt_reset_code_prefers_the_classified_provider_code() -> None:
    """A classified provider refusal wins over the class code.

    Same precedence as the terminal write (``_transient_failure_detail``), so the
    attempt row cannot disagree with the code the run itself would carry.
    """
    from farna.core.pipeline_engine.executor_parts.run_execute import _attempt_reset_error_code

    assert _attempt_reset_error_code(_no_output_failure(), "model.insufficient_funds") == "model.insufficient_funds"


def test_attempt_reset_code_falls_back_to_the_class_code_then_the_class_name() -> None:
    from farna.core.pipeline_engine.executor_parts.run_execute import _attempt_reset_error_code

    assert _attempt_reset_error_code(_no_output_failure(), None) == "sandbox.no_output_json"
    assert _attempt_reset_error_code(ValueError("boom"), None) == "harness.executor_failed"
