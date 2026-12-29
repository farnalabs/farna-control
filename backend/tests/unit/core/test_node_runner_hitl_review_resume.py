"""Unit tests for the HITL gate resume seam (``_hitl_review_resume_result``).

FAR-541: the gate node must fail closed on an action-less decision AND on a
decision not stamped for THIS gate. Only recognized actions stamped with the
gate's own id resume — ``approved`` (the approve-with-modification API
submits ``approved`` plus a ``modified_output`` member, so it is covered by
``approved``), ``rejected``, and ``deliver_manual``. Anything else (an empty
``{}``, an unknown action value, a non-dict decision, a decision stamped for
a DIFFERENT gate) is ignored — the gate falls through to the
condition/check/autonomy path and re-interrupts rather than treating the
malformed or foreign decision as an approval.

All DB-adjacent collaborators are inert here: the approve/reject path calls
``_dispatch_reject_correction_best_effort`` with ``session_factory=None`` /
``org_id=None``, which no-ops.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import farna.core.pipeline_engine.node_runner as nr
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.core.provenance import PROVENANCE_ATTESTED, PROVENANCE_KEY, PROVENANCE_REPORTED
from farna.db.models.pipeline_snapshot import PipelineSnapshot

_REVIEW_ID = "gate_a_b"
_FOREIGN_REVIEW_ID = "gate_c_d"


def _output_provenance_key(review_id: str) -> str:
    """The per-gate state key carrying the AUTHOR of the gate's ``output``."""
    return f"{nr.HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX}{review_id}"


def _resume(decision: Any) -> tuple[bool, dict[str, Any] | None]:
    return nr._hitl_review_resume_result(
        decision,
        _REVIEW_ID,
        state={},
        hitl_review_config={},
        session_factory=None,
        org_id=None,
    )


# --- Fail-closed: malformed decisions must never resume (FAR-541) ---------


async def test_none_decision_does_not_resume() -> None:
    """First invocation (no decision in state) -> fall through, not resumed."""
    resumed, result = await _resume(None)
    assert resumed is False
    assert result is None


async def test_empty_dict_decision_fails_closed() -> None:
    """THE FIX (FAR-541): an empty ``{}`` decision (injected by an
    empty-resume dispatch) is NOT an approval — the gate fails closed."""
    resumed, result = await _resume({})
    assert resumed is False
    assert result is None


async def test_unknown_action_fails_closed() -> None:
    """An unrecognized action value is ignored, never treated as an approval."""
    resumed, result = await _resume({"action": "weird", "review_id": _REVIEW_ID})
    assert resumed is False
    assert result is None


async def test_missing_action_fails_closed() -> None:
    """A dict without an ``action`` member carries no human verdict."""
    resumed, result = await _resume({"notes": "just notes", "review_id": _REVIEW_ID})
    assert resumed is False
    assert result is None


async def test_non_dict_decision_fails_closed() -> None:
    """A non-dict decision (e.g. a bare string) is not a human verdict — the
    old code treated any non-None non-deliver_manual decision as approved."""
    resumed, result = await _resume("approved")
    assert resumed is False
    assert result is None


async def test_malformed_decision_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    """The fail-closed branch emits ``hitl_review.malformed_decision_ignored``
    with the gate id and the decision's type/action (never payload content)."""
    with caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"):
        await _resume({"action": "weird", "review_id": _REVIEW_ID, "secret_payload": "do-not-log"})
    records = [r for r in caplog.records if r.getMessage() == "hitl_review.malformed_decision_ignored"]
    assert len(records) == 1
    assert records[0].review_id == _REVIEW_ID
    assert records[0].decision_type == "dict"
    assert records[0].action == "weird"


# --- Fail-closed: foreign decisions must never resume (FAR-541 iteration 2) --


async def test_foreign_stamped_decision_does_not_resume() -> None:
    """THE C1 REGRESSION (FAR-541 iteration 2): a decision stamped for a
    DIFFERENT gate (decided at gate A, replayed at gate B by a stale-state
    resume) must NOT resolve gate B — decisions are per-RUN but consumers are
    per-gate, and ``_hitl_decision`` is never cleared from state."""
    resumed, result = await _resume({"action": "approved", "review_id": _FOREIGN_REVIEW_ID})
    assert resumed is False
    assert result is None


async def test_foreign_rejected_decision_does_not_resume() -> None:
    """A foreign REJECTION is equally inert — it must not kick gate B to its
    reject target nor dispatch a reject correction for a decision B never
    received."""
    resumed, result = await _resume({"action": "rejected", "review_id": _FOREIGN_REVIEW_ID, "reason": "gate A"})
    assert resumed is False
    assert result is None


async def test_unstamped_decision_does_not_resume() -> None:
    """A missing stamp fails closed: every live writer (API routes, MCP,
    dispatcher reconcile) stamps the gate id — an unstamped decision is not a
    verdict for this gate."""
    resumed, result = await _resume({"action": "approved"})
    assert resumed is False
    assert result is None


async def test_foreign_decision_logs_warning_without_payload(caplog: pytest.LogCaptureFixture) -> None:
    """``hitl_review.foreign_decision_ignored`` carries the gate id and the
    decision's stamped gate id ONLY — never payload content."""
    with caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"):
        await _resume({"action": "approved", "review_id": _FOREIGN_REVIEW_ID, "notes": "do-not-log-me", "output": {"x": 1}})
    records = [r for r in caplog.records if r.getMessage() == "hitl_review.foreign_decision_ignored"]
    assert len(records) == 1
    assert records[0].review_id == _REVIEW_ID
    assert records[0].decision_review_id == _FOREIGN_REVIEW_ID
    assert "do-not-log-me" not in caplog.text
    assert "output" not in caplog.text


# --- Recognized actions resume ---------------------------------------------


async def test_approved_decision_resumes() -> None:
    resumed, result = await _resume({"action": "approved", "review_id": _REVIEW_ID})
    assert resumed is True
    assert result is not None
    artifact = result["artifacts"][0]
    assert artifact["node_id"] == _REVIEW_ID
    assert artifact["result"] == "approved"


async def test_approved_with_modification_resumes_with_output() -> None:
    """The approve-with-modification API submits ``approved`` plus
    ``modified_output`` — the modification flows into the run output."""
    modified = {"pr_title": "human edited"}
    resumed, result = await _resume({"action": "approved", "review_id": _REVIEW_ID, "modified_output": modified})
    assert resumed is True
    assert result is not None
    assert result["output"] == modified


async def test_rejected_decision_resumes() -> None:
    resumed, result = await _resume({"action": "rejected", "review_id": _REVIEW_ID, "reason": "not good enough"})
    assert resumed is True
    assert result is not None
    assert result["artifacts"][0]["result"] == "rejected"


async def test_deliver_manual_decision_resumes() -> None:
    manual_output = {"answer": 42}
    resumed, result = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": manual_output})
    assert resumed is True
    assert result is not None
    assert result["artifacts"][0]["result"] == "delivered_manual"
    assert result["output"] == manual_output


# --- FAR-2489 / FAR-2490: a human-supplied output is LABELLED as human-authored
#
# The provenance override rule (adopted 2026-11-09) requires a human override of
# a computed result to be a distinct, additive fact, labelled wherever it is
# read. Before the fix the gate wrote the human's payload into ``output`` — the
# exact state key a downstream node / prompt template / conditional edge reads
# for an agent's output — with NO marker at all, so a consumer could not tell a
# human-supplied value from agent-generated data.
#
# The marker is a SELF-VERIFYING dict, not a bare string: ``output`` is a single
# shared "current node output" slot that the NEXT node replaces wholesale, so a
# marker that did not carry the digest of the value it describes would happily
# label the following node's agent output as human-attested. These tests pin
# both halves: the shape, and the fact that a marker only matches the value the
# gate actually wrote.


def _canonical_bytes(value: Any) -> bytes:
    """The DOCUMENTED canonicalisation a consumer reproduces to verify a marker.

    Written here from the contract, not imported from the implementation, so
    this test fails if the shipped recipe and the published one diverge.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _consumer_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


async def test_deliver_manual_output_is_stamped_human_provenance() -> None:
    """``deliver_manual`` stamps the human class ADDITIVELY: the payload stays
    byte-identical under ``output`` and the marker rides in a sibling key."""
    manual_output = {"answer": 42}
    resumed, result = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": manual_output})
    assert resumed is True
    assert result is not None
    # ADDITIVE: the human's value is never rewritten to carry the marker.
    assert result["output"] == manual_output
    marker = result[_output_provenance_key(_REVIEW_ID)]
    assert marker[PROVENANCE_KEY] == PROVENANCE_ATTESTED
    assert marker["review_id"] == _REVIEW_ID


async def test_deliver_manual_provenance_is_not_the_agent_report_class() -> None:
    """The stamp must be the natively-recorded governance class (``attested``)
    — never ``reported``, the class a dispatched AGENT's folded-back data
    carries. Conflating the two would let human-supplied data read as an
    agent's report."""
    _resumed, result = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": {"a": 1}})
    assert result is not None
    marker = result[_output_provenance_key(_REVIEW_ID)]
    assert marker[PROVENANCE_KEY] != PROVENANCE_REPORTED
    assert marker[PROVENANCE_KEY] == PROVENANCE_ATTESTED


async def test_marker_digest_is_reproducible_by_a_consumer() -> None:
    """THE SELF-VERIFYING CONTRACT (M1): the marker carries the SHA-256 of the
    canonical serialisation of the value the gate wrote, so a consumer holding
    that value can PROVE the pairing instead of assuming it. The digest is
    computed here from the published recipe, not read from the implementation."""
    manual_output = {"b": [1, 2], "a": {"nested": True}}
    _resumed, result = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": manual_output})
    assert result is not None
    marker = result[_output_provenance_key(_REVIEW_ID)]
    assert marker["output_sha256"] == _consumer_digest(manual_output)


async def test_marker_does_not_describe_a_later_state_output() -> None:
    """THE M1 DEFECT: ``output`` is one shared slot the NEXT node replaces
    wholesale. A marker kept in state must therefore NOT validate against
    whatever ``output`` holds later — only against the value the gate wrote."""
    gate_output = {"answer": "human"}
    _resumed, result = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": gate_output})
    assert result is not None
    marker = result[_output_provenance_key(_REVIEW_ID)]
    # The next agent node overwrites ``output``; the marker survives in state.
    later_agent_output = {"answer": "agent"}
    assert marker["output_sha256"] != _consumer_digest(later_agent_output)
    # ... while still describing the value the gate actually wrote.
    assert marker["output_sha256"] == _consumer_digest(gate_output)


async def test_approved_with_modification_is_stamped_human_provenance() -> None:
    """FAR-2489: approve-with-modification REPLACES the computed output with a
    human-authored one, so it carries the same additive human marker."""
    modified = {"pr_title": "human edited"}
    resumed, result = await _resume({"action": "approved", "review_id": _REVIEW_ID, "modified_output": modified})
    assert resumed is True
    assert result is not None
    assert result["output"] == modified
    marker = result[_output_provenance_key(_REVIEW_ID)]
    assert marker[PROVENANCE_KEY] == PROVENANCE_ATTESTED
    assert marker["output_sha256"] == _consumer_digest(modified)


async def test_plain_approval_retires_any_previous_marker() -> None:
    """A plain approve supplies NO replacement value: the computed output
    survives untouched (never written over) and the marker key is retired with
    an explicit ``None`` tombstone, so no human attestation is claimed."""
    resumed, result = await _resume({"action": "approved", "review_id": _REVIEW_ID})
    assert resumed is True
    assert result is not None
    assert "output" not in result
    assert _output_provenance_key(_REVIEW_ID) in result
    assert result[_output_provenance_key(_REVIEW_ID)] is None


async def test_rejection_retires_any_previous_marker() -> None:
    """A rejection supplies no output, so it must not claim authorship of one."""
    resumed, result = await _resume({"action": "rejected", "review_id": _REVIEW_ID, "reason": "nope"})
    assert resumed is True
    assert result is not None
    assert "output" not in result
    assert result[_output_provenance_key(_REVIEW_ID)] is None


async def test_reentering_a_gate_with_a_plain_approval_clears_the_previous_marker() -> None:
    """THE M1 RE-ENTRY HOLE: a gate can be re-entered (a loop back onto the same
    edge) and decided again. The second decision must leave a marker consistent
    with what IT wrote — a tombstone — so the first decision's human attestation
    cannot outlive the decision that superseded it."""
    _first_resumed, first = await _resume({"action": "deliver_manual", "review_id": _REVIEW_ID, "output": {"a": 1}})
    assert first is not None
    assert first[_output_provenance_key(_REVIEW_ID)][PROVENANCE_KEY] == PROVENANCE_ATTESTED
    _second_resumed, second = await _resume({"action": "approved", "review_id": _REVIEW_ID})
    assert second is not None
    assert second[_output_provenance_key(_REVIEW_ID)] is None


def test_marker_builder_does_not_mutate_the_payload() -> None:
    """Building the marker must never touch the human's payload object (it is
    the same object the gate result and the artifact carry)."""
    payload = {"answer": 42, "nested": {"a": 1}}
    before = json.dumps(payload, sort_keys=True, default=str)
    nr.hitl_output_provenance_marker(_REVIEW_ID, payload)
    assert json.dumps(payload, sort_keys=True, default=str) == before


async def test_marker_reaches_the_state_update_the_gate_node_returns() -> None:
    """M2.1 — THE CONSUMER SURFACE: the marker must be present on the state
    update the GATE NODE returns (what LANGGRAPH merges into run state), not
    only on an internal helper's result. A consumer reads it from exactly
    there; a marker that never leaves ``_hitl_review_resume_result`` would
    label nothing."""
    manual_output = {"answer": 42}
    gate_fn = nr.make_hitl_review_fn({"review_id": _REVIEW_ID, "human_only": True})
    update = await gate_fn(
        {
            "_hitl_decision": {"action": "deliver_manual", "review_id": _REVIEW_ID, "output": manual_output},
            "run_context": {},
        }
    )
    marker = update[_output_provenance_key(_REVIEW_ID)]
    assert marker[PROVENANCE_KEY] == PROVENANCE_ATTESTED
    assert marker["review_id"] == _REVIEW_ID
    assert marker["output_sha256"] == _consumer_digest(manual_output)


async def test_output_provenance_is_scoped_to_the_deciding_gate() -> None:
    """Two gates in one run must not share one marker: each gate's stamp names
    ITS OWN review id, so an earlier gate's human output cannot label a later
    gate's computed one."""
    first_id = "gate_a_b"
    second_id = "gate_c_d"
    _resumed, first = await nr._hitl_review_resume_result(
        {"action": "deliver_manual", "review_id": first_id, "output": {"a": 1}},
        first_id,
        state={},
        hitl_review_config={},
        session_factory=None,
        org_id=None,
    )
    _resumed2, second = await nr._hitl_review_resume_result(
        {"action": "deliver_manual", "review_id": second_id, "output": {"b": 2}},
        second_id,
        state={},
        hitl_review_config={},
        session_factory=None,
        org_id=None,
    )
    assert first is not None
    assert second is not None
    assert _output_provenance_key(first_id) in first
    assert _output_provenance_key(second_id) not in first
    assert _output_provenance_key(second_id) in second
    assert _output_provenance_key(first_id) not in second


# --- M6: one human-decision vocabulary, no dead constant -------------------


def test_human_decision_vocabulary_has_a_single_source() -> None:
    """``_HUMAN_DECISION_ACTIONS`` (the resume path's membership check) must
    be exactly the closed ``HumanDecision.action`` literal the resolver
    consumes — the constant previously had NO call site while the resume path
    inlined the same set, so the two could drift. Pinned in lockstep here."""
    from typing import get_args, get_type_hints

    from farna.core.check_engine.policy_gate import HumanDecision

    resolver_vocabulary = set(get_args(get_type_hints(HumanDecision)["action"]))
    assert set(nr._HUMAN_DECISION_ACTIONS) == resolver_vocabulary
    assert resolver_vocabulary == {"approved", "rejected", "deliver_manual"}


# --- M8 (criterion 12): the grounding fail-open guard covers the WHOLE body -


async def test_grounding_constructor_failure_is_fail_open(caplog: pytest.LogCaptureFixture) -> None:
    """Pre-M8 the lazy imports and ``HumanDecision(...)`` executed BEFORE the
    ``try``, so a failure there escaped ``resume`` after the human's decision
    had already committed — violating §3.4 / criterion 12. The whole
    post-decision body now sits inside the guard: the failure is logged with
    its structured event name and swallowed (only ``CancelledError``
    propagates).
    """
    import uuid

    from farna.core.check_engine import policy_gate as policy_gate_module
    from farna.core.pipeline_engine.check_persist_order import CheckDefDTO

    dto = CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="human-gate-check",
        check_type="regex",
        config={},
        failure_behaviour="block",
        node_id="node-a",
        policy_gate_id=uuid.uuid4(),
        policy_gate_version=1,
        policy_gate_node_id=uuid.uuid4(),
        policy_gate_evaluation_mode="human",
    )

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("resolver construction exploded")

    class _SessionNeverOpens:
        """``session_factory()`` must yield an async CM — never entered here."""

        async def __aenter__(self) -> object:
            raise AssertionError("the session must never open when construction fails")

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    def _session_factory() -> object:
        return _SessionNeverOpens()

    with (
        patch.object(policy_gate_module, "HumanDecision", _boom),
        caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"),
    ):
        # No pytest.raises: the point is that NOTHING escapes.
        await nr._ground_human_gate_evidence(
            {"action": "approved", "review_id": _REVIEW_ID},
            [dto],
            session_factory=_session_factory,
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            review_id=_REVIEW_ID,
        )

    failures = [r for r in caplog.records if r.getMessage() == "hitl_review.human_gate_evidence_grounding_failed"]
    assert failures, "the construction failure must be logged with its structured event name"
    assert failures[0].human_action == "approved"


async def test_grounding_cancelled_error_propagates() -> None:
    """``CancelledError`` is the one exception that must NOT be swallowed by
    the fail-open guard."""
    import asyncio
    import uuid

    from farna.core.pipeline_engine.check_persist_order import CheckDefDTO

    dto = CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="human-gate-check",
        check_type="regex",
        config={},
        failure_behaviour="block",
        node_id="node-a",
        policy_gate_id=uuid.uuid4(),
        policy_gate_version=1,
        policy_gate_node_id=uuid.uuid4(),
        policy_gate_evaluation_mode="human",
    )

    class _CancelledSession:
        async def __aenter__(self) -> object:
            raise asyncio.CancelledError

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    def _session_factory() -> object:
        return _CancelledSession()

    with pytest.raises(asyncio.CancelledError):
        await nr._ground_human_gate_evidence(
            {"action": "approved", "review_id": _REVIEW_ID},
            [dto],
            session_factory=_session_factory,
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            review_id=_REVIEW_ID,
        )


# --- FAR-939 §3.4 grounding happy paths and per-DTO branches ----------------


def _grounding_dto(*, failure_behaviour: str = "block") -> Any:
    """A human-governed DTO as the resume path's DTO universe carries it."""
    from farna.core.pipeline_engine.check_persist_order import CheckDefDTO

    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        name="human-gate-check",
        check_type="regex",
        config={},
        failure_behaviour=failure_behaviour,
        node_id="node-a",
        policy_gate_id=uuid.uuid4(),
        policy_gate_version=1,
        policy_gate_node_id=uuid.uuid4(),
        policy_gate_evaluation_mode="human",
    )


def _open_session() -> MagicMock:
    """A session whose ``begin()`` opens — the grounding write path."""
    session = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    # ADR 070 Phase 1A: grounding resolves the run's owner team before writing the
    # Evidence row; it is plumbing here, so the double answers None.
    session.scalar = AsyncMock(return_value=None)
    return session


def _session_factory_for(session: MagicMock) -> Any:
    @asynccontextmanager
    async def _ctx() -> Any:
        yield session

    return MagicMock(side_effect=lambda: _ctx())


async def test_grounding_skips_when_session_org_or_run_is_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A grounding call that cannot open a DB context (no session_factory /
    org_id / run_id) must log the structured skip and return — never raise
    into the already-committed decision."""
    dto = _grounding_dto()

    with caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"):
        await nr._ground_human_gate_evidence(
            {"action": "approved"},
            [dto],
            session_factory=None,
            org_id=None,
            run_id=None,
            review_id=_REVIEW_ID,
        )

    skips = [r for r in caplog.records if r.getMessage() == "hitl_review.human_gate_evidence_grounding_skipped"]
    assert len(skips) == 1
    assert skips[0].reason == "missing_session_org_or_run"
    assert skips[0].human_action == "approved"


async def test_grounding_appends_one_evidence_row_for_a_resolved_decision() -> None:
    """The happy path: an approved decision on a block-governed human check
    grounds exactly ONE Evidence fact — ``gate_decision_<gate_id>`` on the
    run, value ``True`` (approved), produced by the policy gate."""
    dto = _grounding_dto(failure_behaviour="block")
    session = _open_session()
    captured: dict[str, Any] = {}

    def _append(_db: Any, **kwargs: Any) -> MagicMock:
        captured.update(kwargs)
        return MagicMock()

    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    with (
        patch("farna.core.pipeline_engine.node_hitl.set_rls_org", new=AsyncMock()),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_execution_context", new=AsyncMock()),
        patch("farna.core.check_engine.evidence_layer.append_evidence", side_effect=_append),
    ):
        await nr._ground_human_gate_evidence(
            {"action": "approved", "decided_by": "user-1", "reason": "lgtm"},
            [dto],
            session_factory=_session_factory_for(session),
            org_id=org_id,
            run_id=run_id,
            review_id=_REVIEW_ID,
        )

    assert captured["key"] == f"gate_decision_{dto.policy_gate_id}"
    assert captured["value"] is True
    assert captured["subject_type"] == "run"
    assert captured["subject_id"] == str(run_id)
    assert captured["organisation_id"] == org_id
    assert captured["producer_type"] == "policy_gate"
    assert captured["producer_id"] == dto.policy_gate_id


async def test_grounding_logs_out_of_set_gate_action_and_still_grounds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A live gate row whose ``failure_behaviour`` is outside the Outcome
    vocabulary (``escalate``, FAR-1694/0305) is LOUDLY logged and still
    grounded — the resolver fail-closes the action to ``block``, and a
    rejection must never lose its Evidence row."""
    dto = _grounding_dto(failure_behaviour="escalate")
    session = _open_session()
    append_mock = MagicMock()

    with (
        caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_org", new=AsyncMock()),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_execution_context", new=AsyncMock()),
        patch("farna.core.check_engine.evidence_layer.append_evidence", append_mock),
    ):
        await nr._ground_human_gate_evidence(
            {"action": "rejected"},
            [dto],
            session_factory=_session_factory_for(session),
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            review_id=_REVIEW_ID,
        )

    out_of_set = [r for r in caplog.records if r.getMessage() == "hitl_review.human_gate_action_out_of_set"]
    assert len(out_of_set) == 1
    assert out_of_set[0].action == "escalate"
    assert out_of_set[0].policy_gate_id == str(dto.policy_gate_id)
    append_mock.assert_called_once()
    assert append_mock.call_args.kwargs["value"] is False  # rejected → False


async def test_grounding_skips_an_unrecognised_human_action(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An action the resolver cannot resolve (``result=None``) is not a
    decision — nothing is grounded, and the unresolved case is logged."""
    dto = _grounding_dto()
    session = _open_session()
    append_mock = MagicMock()

    with (
        caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_org", new=AsyncMock()),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_execution_context", new=AsyncMock()),
        patch("farna.core.check_engine.evidence_layer.append_evidence", append_mock),
    ):
        await nr._ground_human_gate_evidence(
            {"action": "not-a-recognised-gate-action"},
            [dto],
            session_factory=_session_factory_for(session),
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            review_id=_REVIEW_ID,
        )

    unresolved = [r for r in caplog.records if r.getMessage() == "hitl_review.human_gate_evidence_unresolved_decision"]
    assert len(unresolved) == 1
    assert unresolved[0].human_action == "not-a-recognised-gate-action"
    append_mock.assert_not_called()


# --- FAR-2837 / FAR-3694: a decision is bound to the composite revision -----
#
# The gate row records the revision it was raised for (hitl_claims.revision =
# the composite digest of the run's input_hash and the governance-content
# fingerprint of its frozen snapshot). On resume the decision is re-validated
# against the run's recomputed composite revision: an approval (approved /
# deliver_manual) bound to a different input or governance configuration is
# STALE — it must not be honoured, and the run requires a fresh human decision.
# A rejection is a refusal, never an unsafe authorisation, so it is honoured
# regardless.

_RUN_ID = uuid.uuid4()
_INPUT_HASH_A = "a" * 64
_INPUT_HASH_B = "b" * 64
_SNAPSHOT_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_SNAPSHOT_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _snapshot_row(*, version: int = 1, **overrides: Any) -> PipelineSnapshot:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": _SNAPSHOT_ORG_ID,
        "pipeline_id": _SNAPSHOT_PIPELINE_ID,
        "snapshot_version": version,
        "graph_json": {"nodes": [{"id": "n1", "agent_prompt": "base"}], "edges": []},
        "connector_bindings_json": [],
        "schema_pins_json": [],
        "prompt_pins_json": [],
        "model_backend_pins_json": [],
        "config_json": {},
        "run_context_defaults": {},
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": "manual_approval",
    }
    values.update(overrides)
    return PipelineSnapshot(**values)


_SNAPSHOT_A = _snapshot_row(version=1)
_SNAPSHOT_B = _snapshot_row(version=2)
_GOVERNANCE_CHANGED_SNAPSHOT = _snapshot_row(
    version=3,
    graph_json={"nodes": [{"id": "n1", "agent_prompt": "changed"}], "edges": []},
)
_REV_A = revision_for_snapshot(_INPUT_HASH_A, _SNAPSHOT_A)
_REV_B = revision_for_snapshot(_INPUT_HASH_B, _SNAPSHOT_A)
_REV_GOVERNANCE_CHANGED = revision_for_snapshot(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT)


def _revision_session(*, approved_revision: str | None, run_row: tuple[str | None, PipelineSnapshot | None] | None) -> MagicMock:
    """A session double answering claim-revision then run-row reads.

    Dispatches on statement shape (``hitl_claims`` vs ``runs``) so the order of
    the helper's two reads is not itself load-bearing.
    """
    session = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)

    claim_result = MagicMock()
    claim_result.scalar_one_or_none.return_value = approved_revision
    run_result = MagicMock()
    run_result.one_or_none.return_value = run_row

    async def _execute(stmt: Any) -> Any:
        if "hitl_claims" in str(stmt):
            return claim_result
        return run_result

    session.execute = _execute
    return session


async def _resume_with_revision(
    decision: dict[str, Any],
    session: MagicMock,
    *,
    run_id: Any = _RUN_ID,
) -> tuple[bool, dict[str, Any] | None]:
    with (
        patch("farna.core.pipeline_engine.node_hitl.set_rls_org", new=AsyncMock()),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_execution_context", new=AsyncMock()),
    ):
        return await nr._hitl_review_resume_result(
            decision,
            _REVIEW_ID,
            state={"_run_id": run_id},
            hitl_review_config={},
            session_factory=_session_factory_for(session),
            org_id=uuid.uuid4(),
        )


async def test_approval_resumes_when_revision_is_unchanged() -> None:
    """An approval whose bound composite revision still matches the run's
    recomputed revision is honoured — including when the run has a distinct
    snapshot row with identical governance content (production mints a fresh
    snapshot row per run)."""
    assert _SNAPSHOT_A.id != _SNAPSHOT_B.id
    assert _SNAPSHOT_A.snapshot_version != _SNAPSHOT_B.snapshot_version
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _SNAPSHOT_B))
    resumed, result = await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert resumed is True
    assert result is not None
    assert result["artifacts"][0]["result"] == "approved"


async def test_approval_is_stale_when_input_hash_changed() -> None:
    """THE FAR-2837 ACCEPTANCE TEST: approve a revision, change the input
    hash, then the approval is stale and the run requires a fresh human
    decision."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_B, _SNAPSHOT_A))
    with pytest.raises(nr.ApprovalRevisionStaleError) as excinfo:
        await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert excinfo.value.review_id == _REVIEW_ID
    assert excinfo.value.approved_revision == _REV_A
    assert excinfo.value.current_revision == _REV_B


async def test_approval_is_stale_when_governance_changed() -> None:
    """THE FAR-3694 ACCEPTANCE TEST: the same input hash under a changed
    governance configuration is a different revision, so the approval is
    stale and the run ends hitl.approval_stale."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT))
    with pytest.raises(nr.ApprovalRevisionStaleError) as excinfo:
        await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert excinfo.value.approved_revision == _REV_A
    assert excinfo.value.current_revision == _REV_GOVERNANCE_CHANGED
    assert excinfo.value.approved_revision != excinfo.value.current_revision


async def test_deliver_manual_is_stale_when_governance_changed() -> None:
    """``deliver_manual`` also lets the run proceed on the reviewed artefact, so
    a stale governance revision binds it exactly as an approval does."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT))
    with pytest.raises(nr.ApprovalRevisionStaleError):
        await _resume_with_revision(
            {"action": "deliver_manual", "review_id": _REVIEW_ID, "output": {"a": 1}},
            session,
        )


async def test_rejection_is_honoured_even_when_revision_changed() -> None:
    """A rejection never authorises progress — refusing it on a moved revision
    would be wrong — so it is honoured and the revision check is never run."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT))
    factory_calls = 0
    original = session.execute

    async def _counting_execute(stmt: Any) -> Any:
        nonlocal factory_calls
        factory_calls += 1
        return await original(stmt)

    session.execute = _counting_execute
    resumed, result = await _resume_with_revision({"action": "rejected", "review_id": _REVIEW_ID}, session)
    assert resumed is True
    assert result is not None
    assert result["artifacts"][0]["result"] == "rejected"
    # No DB read at all for a rejection.
    assert factory_calls == 0


async def test_legacy_gate_with_null_revision_skips_revalidation() -> None:
    """A gate that fired before the revision column existed carries NULL — that
    means "cannot validate", never "stale" — so the approval is still honoured
    (an in-flight gate is not retro-invalidated by the deploy)."""
    session = _revision_session(approved_revision=None, run_row=(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT))
    resumed, result = await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert resumed is True
    assert result is not None


async def test_stale_approval_logs_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """The stale refusal is LOUD: ``hitl_review.stale_approval_rejected`` names
    the gate, run and both revisions (never payload content)."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _GOVERNANCE_CHANGED_SNAPSHOT))
    with (
        caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"),
        pytest.raises(nr.ApprovalRevisionStaleError),
    ):
        await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    records = [r for r in caplog.records if r.getMessage() == "hitl_review.stale_approval_rejected"]
    assert len(records) == 1
    assert records[0].review_id == _REVIEW_ID
    assert records[0].approved_revision == _REV_A
    assert records[0].current_revision == _REV_GOVERNANCE_CHANGED


async def test_revision_read_failure_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    """A failure READING the revision (a transient DB blip) fails OPEN with a
    warning — the human's decision already committed and must not be
    retro-failed by the check itself."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _SNAPSHOT_A))

    async def _boom(_stmt: Any) -> Any:
        raise RuntimeError("db blip")

    session.execute = _boom
    with caplog.at_level(logging.WARNING, logger="farna.core.pipeline_engine.node_runner"):
        resumed, result = await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert resumed is True
    assert result is not None
    assert any(r.getMessage() == "hitl_review.revision_revalidation_failed" for r in caplog.records)


async def test_validate_approved_revision_skips_when_run_id_missing() -> None:
    """No run id in state means the revision check cannot run - it returns
    without touching the database (never fabricates staleness)."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _SNAPSHOT_B))
    execute = AsyncMock(side_effect=AssertionError("must not touch the DB"))
    session.execute = execute

    await nr._validate_approved_revision(
        {"action": "approved"},
        _REVIEW_ID,
        {},
        _session_factory_for(session),
        uuid.uuid4(),
    )

    execute.assert_not_awaited()


async def test_validate_approved_revision_reraises_cancellation() -> None:
    """Cancellation is never swallowed by the revision check's fail-open guard."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, _SNAPSHOT_B))
    session.execute = AsyncMock(side_effect=asyncio.CancelledError())

    with (
        patch("farna.core.pipeline_engine.node_hitl.set_rls_org", new=AsyncMock()),
        patch("farna.core.pipeline_engine.node_hitl.set_rls_execution_context", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await nr._validate_approved_revision(
            {"action": "approved"},
            _REVIEW_ID,
            {"_run_id": _RUN_ID},
            _session_factory_for(session),
            uuid.uuid4(),
        )


async def test_stale_approval_terminalises_as_hitl_approval_stale() -> None:
    """A resume after a governance change raises the stale error, and the
    executor maps it to the terminal ``hitl.approval_stale`` error code."""
    from farna.core.pipeline_engine.executor_parts.streaming import StreamingMixin

    broker = MagicMock()
    outcome = StreamingMixin._stream_policy_outcome(
        MagicMock(),
        nr.ApprovalRevisionStaleError(_RUN_ID, _REVIEW_ID, _REV_A, _REV_GOVERNANCE_CHANGED),
        broker,
        _RUN_ID,
        MagicMock(),
        None,
    )
    assert outcome is not None
    assert outcome[0] == "failed"
    assert outcome[1] == "hitl.approval_stale"
    broker.publish.assert_called_once()
    assert broker.publish.call_args.args[0] == "run_failed"


async def test_approval_is_stale_when_run_row_is_missing() -> None:
    """A missing run row leaves the current revision unresolvable — that is
    STALE, never a silent equality."""
    session = _revision_session(approved_revision=_REV_A, run_row=None)
    with pytest.raises(nr.ApprovalRevisionStaleError) as excinfo:
        await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert excinfo.value.approved_revision == _REV_A
    assert excinfo.value.current_revision is None


async def test_approval_is_stale_when_run_snapshot_is_missing() -> None:
    """A run whose snapshot row cannot be read yields no composite revision —
    STALE, never an input-hash-only comparison that silently matches."""
    session = _revision_session(approved_revision=_REV_A, run_row=(_INPUT_HASH_A, None))
    with pytest.raises(nr.ApprovalRevisionStaleError) as excinfo:
        await _resume_with_revision({"action": "approved", "review_id": _REVIEW_ID}, session)
    assert excinfo.value.approved_revision == _REV_A
    assert excinfo.value.current_revision is None


async def test_ground_one_human_gate_evidence_returns_when_policy_gate_id_is_none() -> None:
    """A DTO with no policy gate id has nothing to ground - it returns without
    invoking the resolver."""
    dto = MagicMock(policy_gate_id=None)
    with patch("farna.core.check_engine.policy_gate.resolve_human_evaluation") as resolve:
        await nr._ground_one_human_gate_evidence(
            None,
            dto,
            human_decision=None,
            gate_actions_in_set=set(),
            org_id=None,
            run_id=None,
            review_id=_REVIEW_ID,
            action="approved",
        )
    resolve.assert_not_called()
