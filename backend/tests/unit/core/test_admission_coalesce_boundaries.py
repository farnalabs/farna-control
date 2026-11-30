"""Admission / coalescing boundaries that are correct — pinned.

Candidates inspected during a scheduling-and-dispatch defect hunt that behaved
correctly. Pure functions only (no DB, no clock), so these run instantly and
turn the review into an executable contract.
"""

from __future__ import annotations

import pytest

from farna.core.run_admission import (
    GATE_ACTION_CLAIM,
    GATE_ACTION_RESUME,
    _gate_action_acquires_slot,
    _park_margin_seconds,
    coalesce_enabled,
    derive_ci_failure_coalesce_key,
    derive_webhook_coalesce_key,
)


class TestWebhookCoalesceKey:
    """Stable per-work-item identity for the 15-minute re-dispatch churn."""

    def test_pull_request_deliveries_coalesce_on_the_pr_number(self) -> None:
        payload = {"repository": {"full_name": "farnalabs/farna-control"}, "pull_request": {"number": 7}}
        assert derive_webhook_coalesce_key(payload) == "github:farnalabs/farna-control:pr:7"

    def test_issue_deliveries_coalesce_on_the_issue_number(self) -> None:
        payload = {"repository": {"full_name": "farnalabs/farna-control"}, "issue": {"number": 8}}
        assert derive_webhook_coalesce_key(payload) == "github:farnalabs/farna-control:issue:8"

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            {},
            {"repository": {}},
            {"repository": {"full_name": ""}, "pull_request": {"number": 1}},
            {"pull_request": {"number": 1}},
            {"repository": {"full_name": "a/b"}, "pull_request": {}},
            {"repository": {"full_name": "a/b"}},
        ],
    )
    def test_unidentifiable_deliveries_are_never_coalesced(self, payload: object) -> None:
        assert derive_webhook_coalesce_key(payload) is None  # type: ignore[arg-type]


class TestCiFailureCoalesceKey:
    """PR + head SHA is the identity of one CI-failure work unit."""

    def test_pr_and_head_sha_form_the_key(self) -> None:
        assert derive_ci_failure_coalesce_key({"prNumber": 3, "headSha": "abc123"}) == "ci-failure:pr:3:sha:abc123"

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            {},
            {"prNumber": 3},  # no head SHA: never coalesced (force / unresolved)
            {"prNumber": 3, "headSha": ""},
            {"headSha": "abc"},  # no PR number: a different payload family
            {"prNumber": True, "headSha": "abc"},  # bool is not a PR number
            {"prNumber": "3", "headSha": "abc"},
        ],
    )
    def test_incomplete_payloads_are_never_coalesced(self, payload: object) -> None:
        assert derive_ci_failure_coalesce_key(payload) is None  # type: ignore[arg-type]

    def test_a_new_commit_changes_the_key(self) -> None:
        first = derive_ci_failure_coalesce_key({"prNumber": 3, "headSha": "aaa"})
        second = derive_ci_failure_coalesce_key({"prNumber": 3, "headSha": "bbb"})
        assert first != second


class TestCoalesceFlag:
    def test_default_is_on(self) -> None:
        assert coalesce_enabled(None) is True
        assert coalesce_enabled({}) is True

    def test_only_an_explicit_false_disables_it(self) -> None:
        assert coalesce_enabled({"coalesce_pending": False}) is False
        assert coalesce_enabled({"coalesce_pending": True}) is True
        assert coalesce_enabled({"coalesce_pending": 0}) is True


class TestParkMargin:
    """The park sweep must always land AFTER the terminalizing deadline."""

    @pytest.mark.parametrize("grace", [60, 299, 300])
    def test_margin_is_floored_at_five_reconcile_ticks(self, grace: int) -> None:
        assert _park_margin_seconds(grace) == 300

    def test_a_larger_grace_is_honoured_unchanged(self) -> None:
        assert _park_margin_seconds(3600) == 3600


class TestGateActionSlots:
    """Which HITL gate action takes a NEW pipeline slot."""

    def test_claiming_an_awaiting_human_run_takes_a_slot(self) -> None:
        assert _gate_action_acquires_slot("awaiting_human", GATE_ACTION_CLAIM) is True

    def test_claiming_a_parked_run_takes_no_slot(self) -> None:
        """A claim is not a decision: the run stays parked, holding no slot."""
        assert _gate_action_acquires_slot("hitl_parked", GATE_ACTION_CLAIM) is False

    @pytest.mark.parametrize("status", ["claimed", "running", "unknown"])
    def test_resuming_a_slot_holding_run_takes_nothing_new(self, status: str) -> None:
        assert _gate_action_acquires_slot(status, GATE_ACTION_RESUME) is False

    @pytest.mark.parametrize("status", ["awaiting_human", "hitl_parked", "pending"])
    def test_resuming_a_non_holding_run_is_an_admission(self, status: str) -> None:
        assert _gate_action_acquires_slot(status, GATE_ACTION_RESUME) is True

    def test_an_unknown_action_raises_rather_than_admitting(self) -> None:
        with pytest.raises(ValueError, match="unknown HITL gate admission action"):
            _gate_action_acquires_slot("awaiting_human", "approve")
