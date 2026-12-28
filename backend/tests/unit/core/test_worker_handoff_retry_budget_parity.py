"""The worker-shutdown handback must read the ONE retry budget (FAR-2076).

``worker_handoff._node_started_policy_allows`` decides whether a NODE-STARTED
run may be re-queued after the worker executing it was shut down (deploy or
restart). ``farna.core.retry_budget`` is the single authority for "how many
execution attempts may this policy authorise": a non-empty policy is ALWAYS a
budget, and ``max_retries: N`` authorises ``1 + N`` executions of the graph.

The sibling zero-node path already honours that authority
(``cron_helpers._policy_allows_nodeless_redispatch``: "ANY non-empty policy is
a budget — its shared ``1 + max_retries`` ceiling is the authority"). The
node-started gate instead returned "allowed" for every policy whose ``on`` list
is absent or empty, BEFORE any budget read — so the GUI's saved "no retries"
panel (``{"on": [], "max_retries": 0}``, the shape ``retry_budget`` documents as
"exactly ONE execution") and any ``{"max_retries": N}`` policy granted an
unbounded number of re-executions, one per worker restart.

These tests pin the parity: the same row + the same policy must get the same
verdict from both paths while the worker-loss class execution cap is unspent.
The handback additionally refuses once ``harness.worker_lost`` has spent its
two-execution registry cap.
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
        """``max_retries: 2`` authorises three executions (1 + 2); the class cap binds sooner."""
        within, _ = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=1))
        capped, cap_reason = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=2))
        at_ceiling, reason = _node_started_policy_allows(_row(retry_policy={"max_retries": 2}, execution_attempt_count=3))

        assert within is True
        assert capped is False
        assert "attempt cap" in cap_reason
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
        """A non-empty policy with no ``max_retries`` key is still a budget.

        An absent ``max_retries`` normalises to ``0`` (one execution), so the
        first execution is allowed and a second is refused — matching the
        sibling zero-node gate rather than granting unbounded re-execution.
        """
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
        capped, cap_reason = _node_started_policy_allows(_row(retry_policy=covered, execution_attempt_count=3))
        over, reason = _node_started_policy_allows(_row(retry_policy=covered, execution_attempt_count=4))

        assert within is True
        assert capped is False
        assert "attempt cap" in cap_reason
        assert over is False
        assert "budget" in reason


class TestWorkerLostClassAttemptCap:
    """The worker-loss registry cap refuses a re-run once its executions are spent."""

    def test_node_started_gate_refuses_at_the_class_cap_with_budget_left(self) -> None:
        ok, reason = _node_started_policy_allows(
            _row(retry_policy={"on": ["failure"], "max_retries": 5}, execution_attempt_count=2),
        )

        assert ok is False
        assert "attempt cap" in reason

    def test_node_started_gate_allows_within_the_class_cap(self) -> None:
        ok, reason = _node_started_policy_allows(
            _row(retry_policy={"on": ["failure"], "max_retries": 5}, execution_attempt_count=1),
        )

        assert ok is True
        assert reason == ""

    def test_node_started_gate_refuses_at_the_class_cap_without_a_policy(self) -> None:
        ok, reason = _node_started_policy_allows(_row(retry_policy={}, execution_attempt_count=2))

        assert ok is False
        assert "attempt cap" in reason

    def test_handback_decision_terminalises_a_node_started_row_at_the_class_cap(self) -> None:
        decision = _handback_decision(
            _row(retry_policy={"on": ["failure"], "max_retries": 5}, execution_attempt_count=2),
            {"nodes": [{"id": "n1"}]},
        )

        assert decision.may_requeue is False
        assert "attempt cap" in decision.reason
        assert decision.node_start_safe is False

    def test_handback_decision_terminalises_a_zero_node_row_at_the_class_cap(self) -> None:
        decision = _handback_decision(
            _row(dispatch_phase="claimed", retry_policy={}, execution_attempt_count=2),
            {},
        )

        assert decision.may_requeue is False
        assert "attempt cap" in decision.reason
