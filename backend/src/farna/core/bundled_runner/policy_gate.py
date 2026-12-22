"""Runner-side enforcement of the control-plane policy decision (FLOOR-01).

The runner dispatch path consumes the control-plane decision recorded at run
mint together with the read-only baked policy bundle. The thin
:class:`~farna.core.policy_enforcement.PolicyEnforcementPoint` applies the
outcome only when it is bound to the exact baked bundle version and digest and
agrees with the bundle's rule effect, failing closed otherwise.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any, cast

from sqlalchemy import select

from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_DISPATCH_ACTION,
    PolicyOutcome,
    parse_baked_bundle,
    policy_subject_for_run,
)
from farna.core.policy_enforcement import (
    EnforcementResult,
    PolicyEnforcementError,
    PolicyEnforcementPoint,
    enforce_policy_outcome,
)
from farna.db.background import background_session
from farna.db.models.policy_decision import PolicyDecisionRecord


async def enforce_runner_dispatch_policy(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | str | None,
    run_id: str,
) -> EnforcementResult:
    """Enforce the control-plane policy decision before a runner job starts.

    Reads the control-plane decision recorded for this run, loads the read-only
    baked policy bundle and applies the outcome through the enforcement point.
    Refuses to dispatch when no decision exists, when the outcome disagrees
    with the bundle, or when the control plane denied the dispatch.
    """
    action = CONTROL_PLANE_DISPATCH_ACTION
    if session_factory is None or org_id is None:
        raise PolicyEnforcementError(action=action, reason="missing_control_plane_context")
    org_uuid = org_id if isinstance(org_id, uuid.UUID) else uuid.UUID(str(org_id))
    subject = policy_subject_for_run(run_id)
    async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
        result = await session.execute(
            select(PolicyDecisionRecord)
            .where(
                PolicyDecisionRecord.organisation_id == org_uuid,
                PolicyDecisionRecord.subject == subject,
                PolicyDecisionRecord.action == action,
            )
            .order_by(PolicyDecisionRecord.created_at.desc(), PolicyDecisionRecord.id.desc())
            .limit(1)
        )
        record = result.scalar_one_or_none()
    if record is None:
        raise PolicyEnforcementError(action=action, reason="no_control_plane_decision")
    baked = parse_baked_bundle(BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    point = PolicyEnforcementPoint(baked)
    enforced = enforce_policy_outcome(
        point,
        action=action,
        outcome=PolicyOutcome(record.outcome),
        bundle_version=record.policy_bundle_version,
        bundle_digest=record.policy_bundle_digest,
    )
    if enforced.outcome is not PolicyOutcome.ALLOW:
        raise PolicyEnforcementError(action=action, reason="control_plane_denied")
    return enforced


__all__ = ["enforce_runner_dispatch_policy"]
