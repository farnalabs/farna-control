"""Runner-side enforcement of the control-plane policy decision (FLOOR-01).

The runner dispatch path consumes the control-plane decision recorded at run
mint together with the read-only baked policy bundle. The thin
:class:`~farna.core.policy_enforcement.PolicyEnforcementPoint` applies the
outcome only when it is bound to the exact baked bundle version and digest and
agrees with the bundle's rule effect, failing closed otherwise.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any, cast

from sqlalchemy import select

from farna.binding_snapshot.historical import load_run_binding_snapshot_in_session
from farna.binding_snapshot.runtime import snapshot_by_slot
from farna.binding_snapshot.schema import BindingSnapshotError
from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_DISPATCH_ACTION,
    PolicyBundleError,
    PolicyBundlePin,
    PolicyBundlePinError,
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
from farna.policy_bundle_pin import PolicyBundleNotReadOnlyError


def _policy_bundle_pin_from_snapshot(snapshots: Any, *, action: str) -> PolicyBundlePin:
    """Read the read-only policy bundle pin from the run's immutable snapshot."""
    if not snapshots:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_missing")
    slots = snapshot_by_slot(snapshots)
    enforcement_slot = slots.get("policy_enforcement")
    if enforcement_slot is None:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_missing")
    binding_config = enforcement_slot.binding_config if isinstance(enforcement_slot.binding_config, Mapping) else {}
    raw_pin = binding_config.get("policy_bundle")
    try:
        pin = PolicyBundlePin.from_dict(raw_pin if isinstance(raw_pin, Mapping) else {})
    except PolicyBundleNotReadOnlyError as exc:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_not_read_only") from exc
    except (PolicyBundleError, PolicyBundlePinError) as exc:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_invalid") from exc
    if binding_config.get("read_only") is not True:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_not_read_only")
    if enforcement_slot.adapter_identifier != pin.bundle_id or enforcement_slot.adapter_version != pin.version or enforcement_slot.adapter_digest != pin.adapter_digest:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_invalid")
    decision_slot = slots.get("policy_decision")
    if decision_slot is None:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_missing")
    decision_config = decision_slot.binding_config if isinstance(decision_slot.binding_config, Mapping) else {}
    raw_decision_pin = decision_config.get("policy_bundle")
    try:
        decision_pin = PolicyBundlePin.from_dict(raw_decision_pin if isinstance(raw_decision_pin, Mapping) else {})
    except PolicyBundleNotReadOnlyError as exc:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_not_read_only") from exc
    except (PolicyBundleError, PolicyBundlePinError) as exc:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_invalid") from exc
    if decision_pin.to_dict() != pin.to_dict() or decision_config.get("read_only") is not True or decision_slot.adapter_identifier != pin.bundle_id or decision_slot.adapter_version != pin.version or decision_slot.adapter_digest != pin.adapter_digest:
        raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_invalid")
    return pin


async def enforce_runner_dispatch_policy(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | str | None,
    run_id: str,
) -> EnforcementResult:
    """Enforce the control-plane policy decision before a runner job starts.

    Reads the control-plane decision recorded for this run and the policy bundle
    pin recorded in the run's immutable binding snapshot, loads the read-only
    baked policy bundle and verifies the snapshot pin against it. Refuses to
    dispatch when no decision or snapshot pin exists, when the pin is not
    read-only or disagrees with the baked bundle, or when the recorded outcome
    disagrees with the bundle. The decision and snapshot rows are historical
    records: changing the baked bundle later cannot rewrite them, and
    enforcement fails closed against the changed bundle.
    """
    action = CONTROL_PLANE_DISPATCH_ACTION
    if session_factory is None or org_id is None:
        raise PolicyEnforcementError(action=action, reason="missing_control_plane_context")
    org_uuid = org_id if isinstance(org_id, uuid.UUID) else uuid.UUID(str(org_id))
    try:
        run_uuid = run_id if isinstance(run_id, uuid.UUID) else uuid.UUID(str(run_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise PolicyEnforcementError(action=action, reason="invalid_run_id") from exc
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
        try:
            snapshots = await load_run_binding_snapshot_in_session(session, org_id=org_uuid, run_id=run_uuid)
        except BindingSnapshotError as exc:
            raise PolicyEnforcementError(action=action, reason="snapshot_policy_bundle_invalid") from exc
    if record is None:
        raise PolicyEnforcementError(action=action, reason="no_control_plane_decision")
    pin = _policy_bundle_pin_from_snapshot(snapshots, action=action)
    try:
        baked = parse_baked_bundle(BAKED_CONTROL_PLANE_POLICY_BUNDLE, expected_digest=pin.digest)
    except PolicyBundleError as exc:
        raise PolicyEnforcementError(action=action, reason="policy_bundle_pin_mismatch") from exc
    if baked.bundle_id != pin.bundle_id or baked.version != pin.version:
        raise PolicyEnforcementError(action=action, reason="policy_bundle_pin_mismatch")
    if record.policy_bundle_id != pin.bundle_id:
        raise PolicyEnforcementError(action=action, reason="outcome_bundle_mismatch")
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
