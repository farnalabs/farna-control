"""Policy decision and enforcement for governed ticket-to-PR writes (TRK-02).

The control-plane policy decision point authors a closed write-policy bundle
for the governed ticket-to-PR loop. Every external write the loop performs
(create the branch, open the pull request, link the ticket) passes through
:class:`TicketToPrPolicyGate`: the decision point evaluates the action against
the authored bundle, records the decision and its evidence, and the thin
enforcement point verifies the recorded outcome is bound to the exact baked
bundle version and digest. Only an ``allow`` outcome authorises the write; no
matching rule fails closed to deny.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.policy_bundle import PolicyOutcome, PolicyRule, parse_baked_bundle
from farna.core.policy_decision import (
    PolicyBundle,
    PolicyDecisionPoint,
    PolicyEvaluationRequest,
    author_policy_bundle,
    bake_policy_bundle,
    record_policy_decision,
)
from farna.core.policy_enforcement import (
    EnforcementResult,
    PolicyEnforcementError,
    PolicyEnforcementPoint,
)

TICKET_TO_PR_POLICY_BUNDLE_ID: Final[str] = "farna-control-ticket-to-pr-writes"
TICKET_TO_PR_POLICY_BUNDLE_VERSION: Final[str] = "2026.12.1"

TICKET_TO_PR_BRANCH_CREATE_ACTION: Final[str] = "source_host.branch.create"
TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION: Final[str] = "source_host.pull_request.create"
TICKET_TO_PR_TICKET_LINK_ACTION: Final[str] = "tracker.ticket.link"

TICKET_TO_PR_WRITE_ACTIONS: Final[tuple[str, ...]] = (
    TICKET_TO_PR_BRANCH_CREATE_ACTION,
    TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION,
    TICKET_TO_PR_TICKET_LINK_ACTION,
)


class PolicyWriteRefusedError(RuntimeError):
    """Named fail-closed refusal for a ticket-to-PR write with no allowing decision."""

    error_code: str = "ticket_to_pr.write_policy_refused"

    def __init__(self, *, action: str, reason: str, decision_id: uuid.UUID | None = None) -> None:
        self.action = action
        self.reason = reason
        self.decision_id = decision_id
        super().__init__(f"ticket-to-PR write {action!r} refused without an allowing policy decision: {reason}")


@dataclass(frozen=True, slots=True)
class WritePolicyAuthorization:
    """The recorded, enforced allowing decision for one governed write."""

    action: str
    outcome: PolicyOutcome
    reason: str
    policy_bundle_id: str
    policy_bundle_version: str
    policy_bundle_digest: str
    decision_id: uuid.UUID
    enforcement: EnforcementResult


def ticket_to_pr_policy_bundle() -> PolicyBundle:
    """Author the closed ticket-to-PR write-policy bundle for the control plane."""
    return author_policy_bundle(
        bundle_id=TICKET_TO_PR_POLICY_BUNDLE_ID,
        version=TICKET_TO_PR_POLICY_BUNDLE_VERSION,
        rules=(
            PolicyRule(
                rule_id="allow-source-host-branch-create",
                action=TICKET_TO_PR_BRANCH_CREATE_ACTION,
                effect=PolicyOutcome.ALLOW,
                description="Allow the governed ticket-to-PR loop to create its branch through the bound source host.",
            ),
            PolicyRule(
                rule_id="allow-source-host-pull-request-create",
                action=TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION,
                effect=PolicyOutcome.ALLOW,
                description="Allow the governed ticket-to-PR loop to open its pull request through the bound source host.",
            ),
            PolicyRule(
                rule_id="allow-tracker-ticket-link",
                action=TICKET_TO_PR_TICKET_LINK_ACTION,
                effect=PolicyOutcome.ALLOW,
                description="Allow the governed ticket-to-PR loop to record pull-request linkage on the bound tracker.",
            ),
        ),
    )


def baked_ticket_to_pr_policy_bundle() -> bytes:
    """Bake the authored ticket-to-PR write-policy bundle into its read-only artefact."""
    return bake_policy_bundle(ticket_to_pr_policy_bundle())


class TicketToPrPolicyGate:
    """Decision-then-enforcement gate for the ticket-to-PR loop's external writes."""

    def __init__(self, bundle: PolicyBundle) -> None:
        if not isinstance(bundle, PolicyBundle):
            raise TypeError("TicketToPrPolicyGate requires an authored PolicyBundle")
        self._bundle = bundle
        self._decision_point = PolicyDecisionPoint(bundle)
        self._enforcement_point = PolicyEnforcementPoint(
            parse_baked_bundle(bake_policy_bundle(bundle), expected_digest=bundle.digest),
        )

    @classmethod
    def default(cls) -> TicketToPrPolicyGate:
        """Return the gate bound to the authored ticket-to-PR write-policy bundle."""
        return cls(ticket_to_pr_policy_bundle())

    @property
    def bundle(self) -> PolicyBundle:
        """Return the authored policy bundle this gate evaluates and enforces."""
        return self._bundle

    async def authorize(
        self,
        session: AsyncSession,
        *,
        organisation_id: uuid.UUID,
        subject: str,
        action: str,
    ) -> WritePolicyAuthorization:
        """Evaluate, record and enforce an allowing decision for *action* or refuse.

        The decision point records the decision (allow or deny) with the bundle
        identity, version and digest. The enforcement point then verifies the
        outcome agrees with the exact baked bundle it loaded. A deny outcome, a
        bundle mismatch or any enforcement refusal raises
        :class:`PolicyWriteRefusedError` before the caller performs the write.
        """
        request = PolicyEvaluationRequest(
            organisation_id=organisation_id,
            subject=subject,
            action=action,
        )
        decision = self._decision_point.evaluate(request)
        record = await record_policy_decision(session, decision)
        try:
            enforcement = self._enforcement_point.enforce(
                action=action,
                outcome=decision.outcome,
                bundle_version=decision.policy_bundle_version,
                bundle_digest=decision.policy_bundle_digest,
            )
        except PolicyEnforcementError as exc:
            raise PolicyWriteRefusedError(
                action=action,
                reason=exc.reason,
                decision_id=record.id,
            ) from exc
        if enforcement.outcome is not PolicyOutcome.ALLOW:
            raise PolicyWriteRefusedError(
                action=action,
                reason=decision.reason,
                decision_id=record.id,
            )
        return WritePolicyAuthorization(
            action=action,
            outcome=decision.outcome,
            reason=decision.reason,
            policy_bundle_id=decision.policy_bundle_id,
            policy_bundle_version=decision.policy_bundle_version,
            policy_bundle_digest=decision.policy_bundle_digest,
            decision_id=record.id,
            enforcement=enforcement,
        )


__all__ = [
    "TICKET_TO_PR_BRANCH_CREATE_ACTION",
    "TICKET_TO_PR_POLICY_BUNDLE_ID",
    "TICKET_TO_PR_POLICY_BUNDLE_VERSION",
    "TICKET_TO_PR_PULL_REQUEST_CREATE_ACTION",
    "TICKET_TO_PR_TICKET_LINK_ACTION",
    "TICKET_TO_PR_WRITE_ACTIONS",
    "PolicyWriteRefusedError",
    "TicketToPrPolicyGate",
    "WritePolicyAuthorization",
    "baked_ticket_to_pr_policy_bundle",
    "ticket_to_pr_policy_bundle",
]
