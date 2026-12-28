"""Unit tests for control-plane policy bundle authoring and decision evaluation."""

from __future__ import annotations

import uuid

import pytest

from farna.core.policy_bundle import PolicyOutcome, PolicyRule
from farna.core.policy_decision import (
    DECISION_POINT_CONTROL_PLANE,
    DEFAULT_DENY_REASON,
    PolicyBundleAuthoringError,
    PolicyDecisionPoint,
    PolicyEvaluationRequest,
    author_policy_bundle,
    evaluate_and_record_policy_decision,
    record_policy_decision,
)


def _request(action: str = "sandbox.dispatch") -> PolicyEvaluationRequest:
    return PolicyEvaluationRequest(organisation_id=uuid.uuid4(), subject="run:test", action=action)


def _point() -> PolicyDecisionPoint:
    bundle = author_policy_bundle(
        bundle_id="floor-bundle",
        version="2026.12.1",
        rules=(
            PolicyRule(rule_id="allow-dispatch", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),
            PolicyRule(rule_id="deny-egress", action="model.egress", effect=PolicyOutcome.DENY),
        ),
    )
    return PolicyDecisionPoint(bundle)


def test_evaluate_allow_records_bundle_version_and_digest() -> None:
    point = _point()
    decision = point.evaluate(_request())
    assert decision.outcome is PolicyOutcome.ALLOW
    assert decision.decision_point == DECISION_POINT_CONTROL_PLANE
    assert decision.policy_bundle_id == "floor-bundle"
    assert decision.policy_bundle_version == "2026.12.1"
    assert decision.policy_bundle_digest == point.bundle.digest
    assert decision.matched_rule_ids == ("allow-dispatch",)
    assert decision.evidence["bundle_digest"] == point.bundle.digest


def test_evaluate_denies_when_matched_rule_is_deny() -> None:
    decision = _point().evaluate(_request(action="model.egress"))
    assert decision.outcome is PolicyOutcome.DENY
    assert decision.matched_rule_ids == ("deny-egress",)
    assert decision.reason == "matched_policy_rule:deny-egress"


def test_evaluate_defaults_to_deny_when_no_rule_matches() -> None:
    decision = _point().evaluate(_request(action="unlisted.action"))
    assert decision.outcome is PolicyOutcome.DENY
    assert decision.reason == DEFAULT_DENY_REASON
    assert not decision.matched_rule_ids


def test_evaluate_uses_first_matching_rule() -> None:
    bundle = author_policy_bundle(
        bundle_id="ordered",
        version="1",
        rules=(
            PolicyRule(rule_id="first-deny", action="sandbox.dispatch", effect=PolicyOutcome.DENY),
            PolicyRule(rule_id="second-allow", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW),
        ),
    )
    decision = PolicyDecisionPoint(bundle).evaluate(_request())
    assert decision.outcome is PolicyOutcome.DENY
    assert decision.matched_rule_ids == ("first-deny",)


def test_authoring_rejects_empty_fields_and_duplicate_rule_ids() -> None:
    rule = PolicyRule(rule_id="r1", action="sandbox.dispatch", effect=PolicyOutcome.ALLOW)
    with pytest.raises(PolicyBundleAuthoringError):
        author_policy_bundle(bundle_id="", version="1", rules=(rule,))
    with pytest.raises(PolicyBundleAuthoringError):
        author_policy_bundle(bundle_id="b", version=" ", rules=(rule,))
    with pytest.raises(PolicyBundleAuthoringError):
        author_policy_bundle(bundle_id=None, version="1", rules=(rule,))  # type: ignore[arg-type]
    with pytest.raises(PolicyBundleAuthoringError):
        author_policy_bundle(bundle_id="b", version="1", rules=(rule, rule))
    with pytest.raises(PolicyBundleAuthoringError):
        author_policy_bundle(bundle_id="b", version="1", rules=("not-a-rule",))  # type: ignore[arg-type]


def test_decision_point_requires_authored_bundle() -> None:
    with pytest.raises(TypeError):
        PolicyDecisionPoint(object())  # type: ignore[arg-type]


class _RecordingSession:
    """Minimal async session double capturing persisted policy decision rows."""

    def __init__(self) -> None:
        self.added: list[object] = []
        self.flush_count = 0

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        self.flush_count += 1


async def test_record_policy_decision_persists_bundle_identity_and_evidence() -> None:
    point = _point()
    decision = point.evaluate(_request())
    session = _RecordingSession()
    row = await record_policy_decision(session, decision)  # type: ignore[arg-type]
    assert session.added == [row]
    assert session.flush_count == 1
    assert row.organisation_id == decision.organisation_id
    assert row.decision_point == DECISION_POINT_CONTROL_PLANE
    assert row.subject == "run:test"
    assert row.action == "sandbox.dispatch"
    assert row.outcome == "allow"
    assert row.reason == "matched_policy_rule:allow-dispatch"
    assert row.policy_bundle_id == "floor-bundle"
    assert row.policy_bundle_version == "2026.12.1"
    assert row.policy_bundle_digest == point.bundle.digest
    assert row.evidence_json == dict(decision.evidence)


async def test_evaluate_and_record_persists_decision_on_the_decision_point() -> None:
    point = _point()
    session = _RecordingSession()
    row = await point.evaluate_and_record(session, _request())  # type: ignore[arg-type]
    assert session.added == [row]
    assert row.outcome == "allow"
    assert row.policy_bundle_version == "2026.12.1"


async def test_evaluate_and_record_policy_decision_helper_delegates() -> None:
    point = _point()
    session = _RecordingSession()
    row = await evaluate_and_record_policy_decision(session, point, _request(action="model.egress"))  # type: ignore[arg-type]
    assert session.added == [row]
    assert row.outcome == "deny"
    assert row.action == "model.egress"
