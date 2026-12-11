"""FAR-3152: HITL gate decisions are recorded in the run's signed evidence pack.

Before this change every HITL decision was audited only on the ``hitl_claim``
resource (the claim row), so the run-scoped evidence pack -- which collects only
``resource_type="run"`` events -- contained no human approval, rejection, manual
delivery or expiry. These tests pin the new run-scoped ``hitl.gate_decided``
event and the exact facts it carries, including the split between the claim
row's ``decision`` and the terminal ``outcome``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.hitl_manager import HITLManager
from farna.core.hitl_manager.evidence import (
    OUTCOME_APPROVED,
    OUTCOME_EXPIRED_UNDECIDED,
    OUTCOME_MANUAL_OUTPUT_SUBMITTED,
    OUTCOME_REJECTED,
    REQUIRED_APPROVALS,
    RUN_EVIDENCE_EVENT_TYPE,
    build_run_scoped_gate_evidence_payload,
    gate_decision_evidence_payload,
    gate_label_from_config,
    node_id_from_context,
    resolve_actor_display_name,
    revision_from_gate,
)
from farna.db.models.hitl_claim import HitlClaim

from .conftest import _session_decide

_ORG = uuid.uuid4()
_RUN = uuid.uuid4()
_PIPELINE = uuid.uuid4()
_ACTOR = uuid.uuid4()
_GATE = "hitl_review_build_release"


def _decided_gate(
    *,
    decision: str,
    gate_config: dict | None = None,
    context: dict | None = None,
    revision: str | None = None,
) -> MagicMock:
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
    gate.revision = revision
    return gate


def _evidence_calls(mock_audit: AsyncMock) -> list:
    return [c for c in mock_audit.await_args_list if c.kwargs["event_type"] == RUN_EVIDENCE_EVENT_TYPE]


def _resolver_session(*, result_value: Any = None, raise_error: BaseException | None = None) -> tuple[MagicMock, dict[str, Any]]:
    """A session whose ``execute`` drives the REAL ``resolve_actor_display_name``."""
    session = MagicMock()
    nested_cm = MagicMock()
    nested_cm.__aenter__ = AsyncMock(return_value=None)
    nested_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested = MagicMock(return_value=nested_cm)
    captured: dict[str, Any] = {}

    async def _execute(stmt: Any) -> Any:
        captured["stmt"] = stmt
        if raise_error is not None:
            raise raise_error
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=result_value)
        return result

    session.execute = _execute
    return session, captured


def _session_decide_with_resolver_error(*, update_returns_id: uuid.UUID, session_get_gate: HitlClaim) -> Any:
    """A ``_session_decide`` mock where the REAL display-name lookup raises."""
    session = _session_decide(update_returns_id=update_returns_id, session_get_gate=session_get_gate)
    base_execute = session.execute

    async def _execute(stmt: Any) -> Any:
        if "accounts.display_name" in str(stmt):
            raise RuntimeError("actor lookup down")
        return await base_execute(stmt)

    session.execute = _execute
    return session


async def test_approve_emits_run_scoped_evidence_with_every_required_fact() -> None:
    """The run-scoped event carries gate id, node id, label, decision vs outcome,
    actor (id + display name), timestamp, credential class, revision and the
    required approval count -- and flags a plain approve as unmodified."""
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(
        decision="approved",
        gate_config={"label": "Build release", "human_only": True},
        context={"source_node_id": "release-node", "source_node_label": "Release"},
        revision="abc123",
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
    assert payload["outcome"] == OUTCOME_APPROVED
    assert payload["reason"] is None
    assert payload["output_modified"] is False
    assert payload["revision"] == "abc123"
    assert payload["actor_account_id"] == str(_ACTOR)
    assert payload["actor_display_name"] == "Dana Reviewer"
    assert payload["decided_at"] == "2026-12-11T09:30:00+00:00"
    assert payload["credential_class"] == "browser"
    assert payload["required_approvals"] == REQUIRED_APPROVALS


async def test_modified_approve_records_output_modified_true() -> None:
    """An approve-with-modification is an approval whose output the human changed."""
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="approved")
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with (
        patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit,
        patch("farna.core.hitl_manager.resolve_actor_display_name", new=AsyncMock(return_value=None)),
    ):
        await HITLManager().approve_with_modification(
            session,
            run_id=_RUN,
            review_id=_GATE,
            org_id=_ORG,
            claim_token="tok",
            modified_output={"value": 42},
            actor_id=_ACTOR,
            client_type="browser",
        )

    payload = _evidence_calls(mock_audit)[0].kwargs["payload_json"]
    assert payload["outcome"] == OUTCOME_APPROVED
    assert payload["decision"] == "approved"
    assert payload["output_modified"] is True


async def test_evidence_event_is_emitted_for_a_rejection() -> None:
    """A rejected gate also lands in the run pack, with its own decision value."""
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="rejected")
    session = _session_decide(update_returns_id=pending.id, session_get_gate=decided)

    with (
        patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit,
        patch("farna.core.hitl_manager.resolve_actor_display_name", new=AsyncMock(return_value=None)),
    ):
        await HITLManager().reject(session, run_id=_RUN, review_id=_GATE, org_id=_ORG, claim_token="tok", actor_id=_ACTOR, reason="no")

    calls = _evidence_calls(mock_audit)
    assert len(calls) == 1
    payload = calls[0].kwargs["payload_json"]
    assert payload["decision"] == "rejected"
    assert payload["outcome"] == OUTCOME_REJECTED


async def test_manual_output_submission_records_its_own_outcome_and_no_approval_count() -> None:
    """FIX 3: the submit path shares ``approve`` but is NOT a gate approval.

    The claim row's decision column still says ``approved`` (the shared write
    path), but the terminal outcome is ``manual_output_submitted`` and there is
    no approval count -- the human authored the output at a manual node.
    """
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="approved")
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
            manual_output=True,
        )

    payload = _evidence_calls(mock_audit)[0].kwargs["payload_json"]
    assert payload["decision"] == "approved"
    assert payload["outcome"] == OUTCOME_MANUAL_OUTPUT_SUBMITTED
    assert payload["required_approvals"] is None


async def test_decision_succeeds_when_actor_lookup_raises() -> None:
    """FIX 9: the REAL resolver swallows a lookup failure; the decision stands.

    The evidence event still records the account id, with a null display name --
    a broken display-name lookup must never block (or roll back) the decision.
    """
    pending = MagicMock(spec=HitlClaim)
    pending.id = uuid.uuid4()
    decided = _decided_gate(decision="deliver_manual")
    session = _session_decide_with_resolver_error(update_returns_id=pending.id, session_get_gate=decided)

    with patch("farna.core.hitl_manager.append_audit_event", new_callable=AsyncMock) as mock_audit:
        result = await HITLManager().deliver_manual(
            session,
            run_id=_RUN,
            review_id=_GATE,
            org_id=_ORG,
            claim_token="tok",
            output={"value": 1},
            actor_id=_ACTOR,
            client_type="mcp",
        )

    assert result is decided
    payload = _evidence_calls(mock_audit)[0].kwargs["payload_json"]
    assert payload["actor_account_id"] == str(_ACTOR)
    assert payload["actor_display_name"] is None
    assert payload["credential_class"] == "mcp"
    assert payload["decision"] == "deliver_manual"
    assert payload["outcome"] == "deliver_manual"


async def test_resolve_actor_display_name_swallows_a_lookup_failure() -> None:
    """FIX 9: the savepoint-wrapped lookup returns None instead of raising."""
    session, _captured = _resolver_session(raise_error=RuntimeError("db down"))
    assert await resolve_actor_display_name(session, _ACTOR) is None


async def test_resolve_actor_display_name_propagates_cancellation() -> None:
    """Cancellation is never swallowed as a best-effort lookup failure.

    The lookup is best-effort for ordinary failures, but ``CancelledError``
    must tear the tick down rather than yielding a null display name and
    letting the decision continue.
    """
    session, _captured = _resolver_session(raise_error=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await resolve_actor_display_name(session, _ACTOR)


async def test_resolve_actor_display_name_returns_none_without_an_account() -> None:
    """No actor -> no lookup, no name (the expiry/supersede shape)."""
    session, captured = _resolver_session(result_value="unused")
    assert await resolve_actor_display_name(session, None) is None
    assert "stmt" not in captured


async def test_resolve_actor_display_name_returns_none_for_a_blank_result() -> None:
    """A null/empty coalesce result yields None, not an empty string."""
    blank, _captured_blank = _resolver_session(result_value="")
    assert await resolve_actor_display_name(blank, _ACTOR) is None
    null, _captured_null = _resolver_session(result_value=None)
    assert await resolve_actor_display_name(null, _ACTOR) is None


def test_revision_from_gate_handles_empty_and_non_string() -> None:
    """A revision is only reported when it is a non-empty string."""
    gate = _decided_gate(decision="approved", revision="")
    assert revision_from_gate(gate) is None
    gate.revision = None
    assert revision_from_gate(gate) is None
    gate.revision = "abc123"
    assert revision_from_gate(gate) == "abc123"


def test_node_id_from_context_rejects_missing_and_non_string_sources() -> None:
    """FIX 5: a missing or non-string source node is unknown, never fabricated."""
    assert node_id_from_context(None) is None
    assert node_id_from_context({}) is None
    assert node_id_from_context({"source_node_id": 123}) is None
    assert node_id_from_context({"source_node_id": ""}) is None
    assert node_id_from_context({"source_node_id": "release-node"}) == "release-node"


async def test_resolve_actor_display_name_falls_back_to_email() -> None:
    """FIX 9: a blank display name resolves to the email.

    The DB returns the coalesced value; the query itself must use
    ``coalesce(nullif(display_name, ''), email)`` -- ``display_name`` is NOT NULL,
    so a plain ``coalesce`` would never fall through to the email.
    """
    session, captured = _resolver_session(result_value="dana@example.com")
    assert await resolve_actor_display_name(session, _ACTOR) == "dana@example.com"
    sql = str(captured["stmt"]).lower()
    assert "coalesce" in sql
    assert "nullif" in sql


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


def test_payload_builder_keeps_unknown_node_id_null() -> None:
    """FIX 5: an unknown node is reported as null -- the gate id is not a node."""
    payload = build_run_scoped_gate_evidence_payload(
        review_id="gate-x",
        run_id="run-x",
        node_id=None,
        gate_label=None,
        decision=None,
        outcome=OUTCOME_EXPIRED_UNDECIDED,
        actor_account_id=None,
        actor_display_name=None,
        decided_at=None,
        credential_class=None,
    )
    assert payload["node_id"] is None
    assert payload["gate_label"] is None
    assert payload["decision"] is None
    assert payload["outcome"] == OUTCOME_EXPIRED_UNDECIDED
    assert payload["required_approvals"] == REQUIRED_APPROVALS


def test_decision_payload_from_seeded_context_uses_the_source_node() -> None:
    """FIX 5: the node id is derived from the fire-time briefing."""
    gate = _decided_gate(decision="approved", context={"source_node_id": "release-node"})
    payload = gate_decision_evidence_payload(
        gate,
        outcome=OUTCOME_APPROVED,
        actor_account_id=None,
        actor_display_name=None,
        credential_class=None,
    )
    assert payload["node_id"] == "release-node"


def test_decision_payload_without_context_leaves_node_id_null() -> None:
    """FIX 5: no briefing -> no node id (never the synthetic gate id)."""
    gate = _decided_gate(decision="approved", context=None)
    payload = gate_decision_evidence_payload(
        gate,
        outcome=OUTCOME_APPROVED,
        actor_account_id=None,
        actor_display_name=None,
        credential_class=None,
    )
    assert payload["node_id"] is None
    assert payload["review_id"] == _GATE


def test_decision_payload_refuses_a_null_decision() -> None:
    """FIX 10: a decision-path payload is never built from a null decision."""
    gate = _decided_gate(decision=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="requires a recorded decision"):
        gate_decision_evidence_payload(
            gate,
            outcome=OUTCOME_APPROVED,
            actor_account_id=_ACTOR,
            actor_display_name=None,
            credential_class=None,
        )


def test_gate_label_from_config_ignores_blank_and_missing() -> None:
    assert gate_label_from_config({"label": "  Release  "}) == "Release"
    assert gate_label_from_config({"label": "   "}) is None
    assert gate_label_from_config({}) is None
    assert gate_label_from_config(None) is None
