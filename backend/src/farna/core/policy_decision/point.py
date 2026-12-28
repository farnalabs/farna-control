"""Control-plane policy decision point.

The policy decision point owns policy decisions and their evidence. It
evaluates a request against the authored policy bundle and records the
resulting decision together with the bundle identity, version and canonical
digest. Absence of a matching rule fails closed to deny.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.policy_bundle import PolicyOutcome
from farna.core.policy_decision.authoring import PolicyBundle
from farna.db.models.policy_decision import PolicyDecisionRecord

DECISION_POINT_CONTROL_PLANE: Final[str] = "control_plane"
DEFAULT_DENY_REASON: Final[str] = "no_matching_policy_rule"


@dataclass(frozen=True, slots=True)
class PolicyEvaluationRequest:
    """The control-plane input evaluated by the policy decision point."""

    organisation_id: uuid.UUID
    subject: str
    action: str


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """A policy decision produced and owned by the control plane."""

    organisation_id: uuid.UUID
    decision_point: str
    subject: str
    action: str
    outcome: PolicyOutcome
    reason: str
    policy_bundle_id: str
    policy_bundle_version: str
    policy_bundle_digest: str
    matched_rule_ids: tuple[str, ...]
    evidence: Mapping[str, Any]


class PolicyDecisionPoint:
    """Evaluates requests and records policy decisions and evidence."""

    def __init__(self, bundle: PolicyBundle) -> None:
        if not isinstance(bundle, PolicyBundle):
            raise TypeError("PolicyDecisionPoint requires an authored PolicyBundle")
        self._bundle = bundle

    @property
    def bundle(self) -> PolicyBundle:
        """Return the authored bundle this decision point evaluates against."""
        return self._bundle

    def evaluate(self, request: PolicyEvaluationRequest) -> PolicyDecision:
        """Evaluate a request against the authored bundle, denying when no rule matches."""
        matching = tuple(rule for rule in self._bundle.rules if rule.action == request.action)
        if not matching:
            outcome = PolicyOutcome.DENY
            reason = DEFAULT_DENY_REASON
            matched_rule_ids: tuple[str, ...] = ()
        else:
            rule = matching[0]
            outcome = rule.effect
            reason = f"matched_policy_rule:{rule.rule_id}"
            matched_rule_ids = (rule.rule_id,)
        return PolicyDecision(
            organisation_id=request.organisation_id,
            decision_point=DECISION_POINT_CONTROL_PLANE,
            subject=request.subject,
            action=request.action,
            outcome=outcome,
            reason=reason,
            policy_bundle_id=self._bundle.bundle_id,
            policy_bundle_version=self._bundle.version,
            policy_bundle_digest=self._bundle.digest,
            matched_rule_ids=matched_rule_ids,
            evidence={
                "bundle_id": self._bundle.bundle_id,
                "bundle_version": self._bundle.version,
                "bundle_digest": self._bundle.digest,
                "matched_action": request.action,
                "matched_rule_ids": list(matched_rule_ids),
                "subject": request.subject,
            },
        )

    async def evaluate_and_record(self, session: AsyncSession, request: PolicyEvaluationRequest) -> PolicyDecisionRecord:
        """Evaluate a request and record the decision as control-plane evidence."""
        decision = self.evaluate(request)
        return await record_policy_decision(session, decision)


async def evaluate_and_record_policy_decision(
    session: AsyncSession,
    decision_point: PolicyDecisionPoint,
    request: PolicyEvaluationRequest,
) -> PolicyDecisionRecord:
    """Evaluate a request with the decision point and record the resulting decision."""
    return await decision_point.evaluate_and_record(session, request)


async def record_policy_decision(session: AsyncSession, decision: PolicyDecision) -> PolicyDecisionRecord:
    """Persist a control-plane policy decision with its bundle version and digest."""
    row = PolicyDecisionRecord(
        organisation_id=decision.organisation_id,
        decision_point=decision.decision_point,
        subject=decision.subject,
        action=decision.action,
        outcome=decision.outcome.value,
        reason=decision.reason,
        policy_bundle_id=decision.policy_bundle_id,
        policy_bundle_version=decision.policy_bundle_version,
        policy_bundle_digest=decision.policy_bundle_digest,
        evidence_json=dict(decision.evidence),
    )
    session.add(row)
    await session.flush()
    return row


__all__ = [
    "DECISION_POINT_CONTROL_PLANE",
    "DEFAULT_DENY_REASON",
    "PolicyDecision",
    "PolicyDecisionPoint",
    "PolicyEvaluationRequest",
    "evaluate_and_record_policy_decision",
    "record_policy_decision",
]
