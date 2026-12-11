"""FAR-3152: HITL gate decisions are recorded in the run's signed evidence pack.

Before this change every HITL decision was audited only on the ``hitl_claim``
resource (the claim row), so the run-scoped evidence pack -- which collects only
``resource_type="run"`` events -- contained no human approval, rejection, manual
delivery or expiry. These tests pin the new run-scoped ``hitl.gate_decided``
event and the exact facts it carries.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from farna.core.hitl_manager import HITLManager
from farna.core.hitl_manager.evidence import (
    DECISION_EXPIRED_UNDECIDED,
    REQUIRED_APPROVALS,
    RUN_EVIDENCE_EVENT_TYPE,
    build_run_scoped_gate_evidence_payload,
    gate_label_from_config,
)
from farna.db.models.hitl_claim import HitlClaim

from .conftest import _session_decide

_ORG = uuid.uuid4()
_RUN = uuid.uuid4()
_PIPELINE = uuid.uuid4()
_ACTOR = uuid.uuid4()
_GATE = "hitl_review_build_release"


def _decided_gate(*, decision: str, gate_config: dict | None = None, context: dict | None = None) -> MagicMock:
    gate = MagicMock(spec=HitlClaim)
    gate.id = uuid.uuid4()
    gate.run_id = _RUN
    gate.review_id = _GATE
    gate.pipeline_id = _PIPELINE
    gate.organisation_id = _ORG
    gate.decision = decision
    gate.decision_at = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
    gate.gate_config_json = gate_config
    gate.context_json = context
    return gate


def _evidence_calls(mock_audit: AsyncMock) -> list:
    return [c for c in mock_audit.await_args_list if c.kwargs["event_type"] == RUN_EVIDENCE_EVENT_TYPE]


async def test_approve_emits_run_scoped_evidence_with_every_required_fact() -> None:
    """The run-scoped event carries the gate id, node id, label, decision, actor
    (id + display name), timestamp, credential class and required approval count.
    """
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(
        decision="approved",
        gate_config={"label": "Build release", "human_only": True},
        context={"source_node_id": "release-node", "source_node_label": "Release"},
    )
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with (
        patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit,
        patch("farna.core.hitl_manager.resolve_actor_display_name", new=AsyncMock(return_value="Dana Reviewer")),
    ):
        await HITLManager().approve(
            session,
            run_id=_RUN,
            review_id=_GATE,
            org_id=_ORG,
            claim_token="tok",
            actor_id=_ACTOR,
            client_type="browser",
        )

    calls = _evidence_calls(mock_audit)
    assert len(calls) == 1
    kwargs = calls[0].kwargs
    assert kwargs["resource_type"] == "run"
    assert kwargs["resource_id"] == _RUN
    assert kwargs["actor_user_id"] == _ACTOR
    payload = kwargs["payload_json"]
    assert payload["pipeline_run_id"] == str(_RUN)
    assert payload["review_id"] == _GATE
    assert payload["node_id"] == "release-node"
    assert payload["gate_label"] == "Build release"
    assert payload["decision"] == "approved"
    assert payload["actor_account_id"] == str(_ACTOR)
    assert payload["actor_display_name"] == "Dana Reviewer"
    assert payload["decided_at"] == "2026-12-11T09:30:00+00:00"
    assert payload["credential_class"] == "browser"
    assert payload["required_approvals"] == REQUIRED_APPROVALS


async def test_evidence_event_is_emitted_for_a_rejection() -> None:
    """A rejected gate also lands in the run pack, with its own decision value."""
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="rejected")
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit:
        await HITLManager().reject(session, run_id=_RUN, review_id=_GATE, org_id=_ORG, claim_token="tok", actor_id=_ACTOR, reason="no")

    calls = _evidence_calls(mock_audit)
    assert len(calls) == 1
    assert calls[0].kwargs["payload_json"]["decision"] == "rejected"


async def test_actor_display_name_missing_still_records_the_account_id() -> None:
    """A failed/unavailable display-name lookup never blocks the decision."""
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="deliver_manual")
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with (
        patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit,
        patch("farna.core.hitl_manager.resolve_actor_display_name", new=AsyncMock(return_value=None)),
    ):
        await HITLManager().deliver_manual(
            session,
            run_id=_RUN,
            review_id=_GATE,
            org_id=_ORG,
            claim_token="tok",
            output={"value": 1},
            actor_id=_ACTOR,
            client_type="mcp",
        )

    payload = _evidence_calls(mock_audit)[0].kwargs["payload_json"]
    assert payload["actor_account_id"] == str(_ACTOR)
    assert payload["actor_display_name"] is None
    assert payload["credential_class"] == "mcp"
    assert payload["decision"] == "deliver_manual"


async def test_internal_decision_without_credential_class_omits_it_honestly() -> None:
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="approved")
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with (
        patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit,
        patch("farna.core.hitl_manager.resolve_actor_display_name", new=AsyncMock(return_value=None)),
    ):
        await HITLManager().approve(session, run_id=_RUN, review_id=_GATE, org_id=_ORG, claim_token="tok", actor_id=None)

    payload = _evidence_calls(mock_audit)[0].kwargs["payload_json"]
    assert payload["credential_class"] is None
    assert payload["actor_account_id"] is None


def test_payload_builder_defaults_node_id_to_the_gate_id() -> None:
    """No fire-time briefing -> ``node_id`` falls back to the gate id, never null."""
    payload = build_run_scoped_gate_evidence_payload(
        review_id="gate-x",
        run_id="run-x",
        node_id=None,
        gate_label=None,
        decision=DECISION_EXPIRED_UNDECIDED,
        actor_account_id=None,
        actor_display_name=None,
        decided_at=None,
        credential_class=None,
    )
    assert payload["node_id"] == "gate-x"
    assert payload["gate_label"] is None
    assert payload["required_approvals"] == REQUIRED_APPROVALS


def test_gate_label_from_config_ignores_blank_and_missing() -> None:
    assert gate_label_from_config({"label": "  Release  "}) == "Release"
    assert gate_label_from_config({"label": "   "}) is None
    assert gate_label_from_config({}) is None
    assert gate_label_from_config(None) is None
