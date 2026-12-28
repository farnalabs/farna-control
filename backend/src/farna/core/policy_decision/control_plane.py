"""Control-plane policy authoring and run-dispatch decision recording.

The policy decision point owns policy authoring as well as decisions and
evidence. This module authors the control-plane floor policy bundle, bakes it
into the read-only artefact the runner enforcement point consumes, and records
a decision for every run minted through the control-plane run-creation path.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.policy_bundle import (
    CONTROL_PLANE_DISPATCH_ACTION,
    CONTROL_PLANE_POLICY_BUNDLE_ID,
    CONTROL_PLANE_POLICY_BUNDLE_VERSION,
    CONTROL_PLANE_POLICY_RULE_DESCRIPTION,
    CONTROL_PLANE_POLICY_RULE_ID,
    PolicyOutcome,
    PolicyRule,
    policy_subject_for_run,
)
from farna.core.policy_decision.authoring import PolicyBundle, author_policy_bundle, bake_policy_bundle
from farna.core.policy_decision.point import (
    PolicyDecisionPoint,
    PolicyEvaluationRequest,
    evaluate_and_record_policy_decision,
)
from farna.db.models.policy_decision import PolicyDecisionRecord


def control_plane_policy_bundle() -> PolicyBundle:
    """Author the control-plane floor policy bundle.

    The authored bundle must bake to the exact bytes of the read-only
    ``BAKED_CONTROL_PLANE_POLICY_BUNDLE`` artefact shipped to the runner; a
    unit test pins that equality.
    """
    return author_policy_bundle(
        bundle_id=CONTROL_PLANE_POLICY_BUNDLE_ID,
        version=CONTROL_PLANE_POLICY_BUNDLE_VERSION,
        rules=(
            PolicyRule(
                rule_id=CONTROL_PLANE_POLICY_RULE_ID,
                action=CONTROL_PLANE_DISPATCH_ACTION,
                effect=PolicyOutcome.ALLOW,
                description=CONTROL_PLANE_POLICY_RULE_DESCRIPTION,
            ),
        ),
    )


def baked_control_plane_policy_bundle() -> bytes:
    """Bake the control-plane floor policy bundle into its read-only artefact."""
    return bake_policy_bundle(control_plane_policy_bundle())


async def record_run_dispatch_policy_decision(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    run_id: uuid.UUID,
) -> PolicyDecisionRecord:
    """Record the control-plane policy decision authorising a run's sandbox dispatch."""
    decision_point = PolicyDecisionPoint(control_plane_policy_bundle())
    request = PolicyEvaluationRequest(
        organisation_id=organisation_id,
        subject=policy_subject_for_run(run_id),
        action=CONTROL_PLANE_DISPATCH_ACTION,
    )
    return await evaluate_and_record_policy_decision(session, decision_point, request)


__all__ = [
    "baked_control_plane_policy_bundle",
    "control_plane_policy_bundle",
    "record_run_dispatch_policy_decision",
]
