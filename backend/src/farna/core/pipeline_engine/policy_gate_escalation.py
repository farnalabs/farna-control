"""DB-side helpers for policy-gate escalation resolution FAR-1694 S5.

The pure vocabulary lives in :mod:`farna.core.check_engine.policy_gate_escalation`.
This module owns the fail-open evidence + audit write that grounds a human's
escalation decision (approve / reject) on the run's Evidence trail. It is
shared by the gate-node resume path (``node_hitl``) and the post-node resume
path (``executor_parts.hitl``) so both stages record the decision identically.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any

from farna.core.check_engine.policy_gate_escalation import (
    POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY,
    PolicyGateEscalation,
    escalation_exemption_evidence,
)
from farna.db.rls import set_rls_execution_context, set_rls_org

_log = logging.getLogger(__name__)

_EVENT_ESCALATION_APPROVED = "policy_gate.escalation_approved"
_EVENT_ESCALATION_REJECTED = "policy_gate.escalation_rejected"


def approved_escalations_from_state(state: dict[str, Any]) -> list[dict[str, str]]:
    """The stored one-shot escalation exemptions in *state* (malformed dropped)."""
    return escalation_exemption_evidence(state.get(POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY))


async def record_policy_gate_escalation_resolution(
    session_factory: Callable[..., Any] | None,
    *,
    org_id: Any,
    run_id: Any,
    escalation: PolicyGateEscalation,
    approved: bool,
) -> None:
    """Ground a human's escalation decision on Evidence + audit (fail-OPEN).

    The human's decision has already committed before resume runs, so a failure
    to record it must never retro-fail the decision (mirrors the chunk-12
    human-gate Evidence grounding). ``CancelledError`` propagates.
    """
    try:
        if session_factory is None or org_id is None or run_id is None:
            _log.warning(
                "policy_gate.escalation_resolution_skipped",
                extra={
                    "review_id": escalation.review_id,
                    "run_id": str(run_id),
                    "reason": "missing_session_org_or_run",
                },
            )
            return
        from farna.core.audit_logger import append_audit_event
        from farna.core.check_engine.evidence_layer import append_evidence
        from farna.db.run_ownership import resolve_run_owner_team_id

        gate_uuid = uuid.UUID(escalation.policy_gate_id)
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            owner_team_id = await resolve_run_owner_team_id(session, run_id)
            append_evidence(
                session,
                organisation_id=org_id,
                key=f"gate_decision_{escalation.policy_gate_id}",
                subject_type="run",
                subject_id=str(run_id),
                value=bool(approved),
                producer_type="policy_gate",
                producer_id=gate_uuid,
                owner_team_id=owner_team_id,
            )
            await append_audit_event(
                session,
                org_id=org_id,
                event_type=_EVENT_ESCALATION_APPROVED if approved else _EVENT_ESCALATION_REJECTED,
                resource_type="policy_gate",
                resource_id=gate_uuid,
                payload_json={
                    "review_id": escalation.review_id,
                    "run_id": str(run_id),
                    "node_id": escalation.node_id,
                    "check_id": escalation.check_id,
                    "check_name": escalation.check_name,
                    "check_result_id": escalation.check_result_id,
                    "stage": escalation.stage,
                    "origin": escalation.origin,
                    "approved": bool(approved),
                },
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "policy_gate.escalation_resolution_record_failed",
            extra={
                "review_id": escalation.review_id,
                "run_id": str(run_id),
                "organisation_id": str(org_id),
                "approved": bool(approved),
            },
            exc_info=True,
        )
