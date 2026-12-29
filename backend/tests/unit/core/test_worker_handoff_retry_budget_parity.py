"""The worker-shutdown handback must read the ONE retry budget (FAR-2076).

``worker_handoff._node_started_policy_allows`` decides whether a NODE-STARTED
run's pipeline ``retry_policy`` budget permits a re-queue after the worker
executing it was shut down (deploy or restart). ``farna.core.retry_budget`` is
the single authority for "how many execution attempts may this policy
authorise": a non-empty policy is ALWAYS a budget, and ``max_retries: N``
authorises ``1 + N`` executions of the graph.

The sibling zero-node path already honours that authority
(``cron_helpers._policy_allows_nodeless_redispatch``: "ANY non-empty policy is
a budget — its shared ``1 + max_retries`` ceiling is the authority"). The
node-started gate instead returned "allowed" for every policy whose ``on`` list
is absent or empty, BEFORE any budget read — so the GUI's saved "no retries"
panel (``{"on": [], "max_retries": 0}``, the shape ``retry_budget`` documents as
"exactly ONE execution") and any ``{"max_retries": N}`` policy granted an
unbounded number of re-executions, one per worker restart.

These tests pin the parity: the same row + the same policy must get the same
verdict from both paths. FAR-1626 adds the pipeline's explicit lost-run policy
as the first gate: the default ``fail`` never re-executes, and ``requeue``
bounds re-runs by ``lost_run_requeue_limit`` (1..5).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import farna.core.cron_helpers as ch
from farna.core.worker_handoff import _handback_decision, _node_started_policy_allows


def _row(**overrides: object) -> SimpleNamespace:
    """A node-started row-like object carrying every attribute the gate reads."""
    defaults: dict[str, object] = {
        "status": "running",
        "dispatch_phase": "first_node_dispatched",
        "claim_count": 1,
        "node_attempt_count": 1,
        "execution_attempt_count": 1,
        "node_token_usage": None,
        "started_at": datetime.now(UTC) - timedelta(seconds=10),
        "dispatched_at": datetime.now(UTC) - timedelta(seconds=10),
        "sandbox_dispatch_state": None,
        "observed_activity": False,
        "retry_policy": {},
        "lost_run_policy": "requeue",
        "lost_run_requeue_limit": 5,
        "dispatcher": "saq",
        "saq_job_id": "job-1",
        "outputs_absent": True,
        "checkpoints_absent": True,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestExplicitBudgetWithoutEventCoverage:
    """An explicit ``max_retries`` is a budget even with no ``on`` list."""

    def test_zero_retries_refuses_after_the_single_authorised_execution(self) -> None:
        ok, reason = _node_started_policy_allows(_row(retry_policy={"max_retries": 0}, execution_attempt_count=1))

        assert ok is False, "a policy that authorises exactly one execution re-ran after a worker restart"
        assert "budget" in reason

    def test_configured_retries_refuse_at_the_shared_ceiling(self) -> None:
        """``max_retries: 2`` authorises three executions (1 + 2)."""
        within, _ = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=1))
        second, _ = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=2))
        at_ceiling, reason = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=3))

        assert within is True
        assert second is True
        assert at_ceiling is False
        assert "budget" in reason

    def test_gate_requeue_decision_respects_the_explicit_budget(self) -> None:
        """End to end: the requeue decision itself must refuse."""
        decision = _handback_decision(
            _row(retry_policy={"max_retries": 0}, execution_attempt_count=1),
            {"nodes": [{"id": "n1"}]},
        )

        assert decision.may_requeue is False
        assert decision.reason.startswith("retry budget exhausted"), decision.reason
        # A refused re-run must never carry the reset arm's node-started belt.
        assert decision.node_start_safe is False

    def test_first_execution_is_still_permitted(self) -> None:
        ok, reason = _node_started_policy_allows(_row(retry_policy={"max_retries": 0}, execution_attempt_count=0))

        assert ok is True
        assert reason == ""


class TestParityWithTheSiblingBudgetPath:
    """The two requeue gates must agree on the same row and policy."""

    @pytest.mark.parametrize(
        ("policy", "consumed"),
        [
            ({"max_retries": 0}, 0),
            ({"max_retries": 0}, 1),
            ({"max_retries": 2}, 1),
            ({"max_retries": 2}, 3),
            ({"on": []}, 0),
            ({"on": []}, 1),
            ({"on": None}, 0),
            ({"on": None}, 1),
            ({"backoff_schedule": {"initial_seconds": 1}}, 0),
            ({"backoff_schedule": {"initial_seconds": 1}}, 1),
        ],
        ids=[
            "explicit-zero-first-execution",
            "explicit-zero-budget-consumed",
            "two-retries-within-budget",
            "two-retries-budget-exhausted",
            "empty-on-first-execution",
            "empty-on-budget-consumed",
            "null-on-first-execution",
            "null-on-budget-consumed",
            "backoff-only-first-execution",
            "backoff-only-budget-consumed",
        ],
    )
    def test_node_started_gate_agrees_with_the_zero_node_gate(self, policy: dict[str, object], consumed: int) -> None:
        row = _row(retry_policy=policy, execution_attempt_count=consumed)

        handback_ok, _ = _node_started_policy_allows(row)
        nodeless_ok = ch._should_redispatch_nodeless(row)

        assert handback_ok is nodeless_ok, f"the two requeue gates disagree for {policy} at {consumed} executions"


class TestExistingContractsUnchanged:
    """The pinned arms keep their verdicts."""

    def test_empty_on_without_an_explicit_budget_reads_as_one_execution(self) -> None:
        """A non-empty policy with no ``max_retries`` key is still a budget."""
        first, first_reason = _node_started_policy_allows(_row(retry_policy={"on": []}, execution_attempt_count=0))
        second, second_reason = _node_started_policy_allows(_row(retry_policy={"on": []}, execution_attempt_count=1))

        assert first is True
        assert first_reason == ""
        assert second is False
        assert "budget" in second_reason

    def test_no_policy_at_all_is_still_unbounded(self) -> None:
        for policy in (None, {}):
            ok, _ = _node_started_policy_allows(_row(retry_policy=policy))
            assert ok is True

    def test_covered_policy_budget_boundary_is_unchanged(self) -> None:
        covered = {"on": ["failure"], "max_retries": 3}

        within, _ = _node_started_policy_allows(_row(retry_policy=covered, execution_attempt_count=1))
        at_budget, _ = _node_started_policy_allows(_row(retry_policy=covered, execution_attempt_count=3))
        over, reason = _node_started_policy_allows(_row(retry_policy=covered, execution_attempt_count=4))

        assert within is True
        assert at_budget is True
        assert over is False
        assert "budget" in reason


class TestLostRunPolicyGate:
    """FAR-1626: the pipeline's explicit lost-run policy is the lost-run bound."""

    def test_policy_fail_refuses_a_requeue_with_the_policy_reason(self) -> None:
        ok, _ = _node_started_policy_allows(_row(lost_run_policy="fail", claim_count=1))
        assert ok is True
        decision = _handback_decision(_row(lost_run_policy="fail", claim_count=1), {"nodes": [{"id": "n1"}]})
        assert decision.may_requeue is False
        assert "lost-run policy" in decision.reason

    def test_requeue_within_limit_is_allowed(self) -> None:
        decision = _handback_decision(
            _row(lost_run_policy="requeue", lost_run_requeue_limit=1, claim_count=1),
            {"nodes": [{"id": "n1"}]},
        )
        assert decision.may_requeue is True

    def test_requeue_past_limit_is_refused(self) -> None:
        decision = _handback_decision(
            _row(lost_run_policy="requeue", lost_run_requeue_limit=1, claim_count=2),
            {"nodes": [{"id": "n1"}]},
        )
        assert decision.may_requeue is False
        assert "lost-run requeue limit reached" in decision.reason

    def test_missing_policy_defaults_to_fail(self) -> None:
        decision = _handback_decision(
            _row(lost_run_policy=None, lost_run_requeue_limit=None, claim_count=1),
            {"nodes": [{"id": "n1"}]},
        )
        assert decision.may_requeue is False
        assert "lost-run policy" in decision.reason

    def test_policy_requeue_still_honours_the_retry_policy_budget(self) -> None:
        decision = _handback_decision(
            _row(
                lost_run_policy="requeue",
                lost_run_requeue_limit=5,
                retry_policy={"on": ["failure"], "max_retries": 5},
                execution_attempt_count=6,
            ),
            {"nodes": [{"id": "n1"}]},
        )
        assert decision.may_requeue is False
        assert decision.node_start_safe is False
