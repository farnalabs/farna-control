"""FAR-1694 S5: policy-gate escalation vocabulary, decide seam, recorder, guardrails.

Covers the pure escalation helpers, the check decide seam (``_decide_after_persist``
+ exemption skip + persistence failure), the fail-open Evidence/audit recorder,
the guardrail gate-outcome escalation paths, and the decision-record read
semantics (``escalate`` is a routing transition, never a terminal resolution).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.core.check_engine import CheckBlockedError, CheckEngine
from farna.core.check_engine.policy_gate import Outcome
from farna.core.check_engine.policy_gate_escalation import (
    ESCALATION_ORIGIN_HUMAN_GATE,
    ESCALATION_STAGE_GATE_NODE,
    ESCALATION_STAGE_POST_NODE,
    POLICY_GATE_ESCALATION_HONESTY_BOUNDARY,
    POLICY_GATE_ESCALATION_KIND,
    PolicyGateEscalation,
    PolicyGateEscalationExemption,
    PolicyGateEscalationRequiredError,
    build_policy_gate_escalation,
    escalation_exemption_evidence,
    find_matching_escalation_exemption,
    is_gate_node_policy_gate_escalation_review_id,
    is_post_node_policy_gate_escalation_review_id,
    make_policy_gate_escalation_review_id,
    policy_gate_escalation_description,
    policy_gate_escalation_exemption,
    policy_gate_escalation_interrupt_payload,
    policy_gate_escalation_summary,
)
from farna.core.guardrails import GuardrailBlockedError, _apply_gate_outcome, _detect_block, evaluate_guardrails
from farna.core.pipeline_engine import check_persist_order
from farna.core.pipeline_engine.check_persist_order import (
    CheckDefDTO,
    _decide_after_persist,
    _persist_check_outcome,
    run_checks_persist_before_decide,
)
from farna.core.pipeline_engine.policy_gate_escalation import (
    approved_escalations_from_state,
    record_policy_gate_escalation_resolution,
)
from farna.db.models.policy_gate_decision import (
    RESOLVED_ACTION_VALUES,
    ROUTING_RESOLVED_ACTION_VALUES,
    TERMINAL_RESOLVED_ACTION_VALUES,
    is_routing_resolved_action,
)

_ORG_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")
_RUN_ID = uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa")
_GATE_ID = uuid.UUID("bbbbbbbb-cccc-dddd-eeee-ffffffffffff")
_CHECK_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")


def _escalation(**overrides: object) -> PolicyGateEscalation:
    base: dict[str, object] = {
        "review_id": "policy_gate_escalation_node_n1_abc123",
        "run_id": str(_RUN_ID),
        "node_id": "n1",
        "policy_gate_id": str(_GATE_ID),
        "check_id": str(_CHECK_ID),
        "check_name": "esc-check",
        "check_result_id": str(uuid.uuid4()),
        "stage": ESCALATION_STAGE_GATE_NODE,
        "origin": "policy_gate",
        "reason": "pattern did not match",
    }
    base.update(overrides)
    return PolicyGateEscalation(**base)  # type: ignore[arg-type]


def _check_dto(**overrides: object) -> CheckDefDTO:
    base: dict[str, object] = {
        "id": _CHECK_ID,
        "org_id": _ORG_ID,
        "node_id": "n1",
        "name": "esc-check",
        "check_type": "regex",
        "config": {"pattern": "MISS", "field": "body"},
        "failure_behaviour": "escalate",
        "policy_gate_id": _GATE_ID,
        "policy_gate_version": 1,
        "policy_gate_node_id": uuid.UUID(str(_GATE_ID)),
    }
    base.update(overrides)
    return CheckDefDTO(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Pure vocabulary helpers
# ---------------------------------------------------------------------------


class TestReviewId:
    def test_gate_node_and_post_node_prefixes_are_distinct(self) -> None:
        gate = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_GATE_NODE)
        post = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)

        assert gate.startswith("policy_gate_escalation_node_n1_")
        assert post.startswith("policy_gate_escalation_post_n1_")
        assert is_gate_node_policy_gate_escalation_review_id(gate) is True
        assert is_gate_node_policy_gate_escalation_review_id(post) is False
        assert is_post_node_policy_gate_escalation_review_id(gate) is False
        assert is_post_node_policy_gate_escalation_review_id(post) is True

    def test_non_escalation_review_ids_are_rejected(self) -> None:
        assert is_gate_node_policy_gate_escalation_review_id("hitl_review_a_b") is False
        assert is_gate_node_policy_gate_escalation_review_id("guardrail_escalation_n1_x") is False
        assert is_gate_node_policy_gate_escalation_review_id(None) is False
        assert is_gate_node_policy_gate_escalation_review_id(123) is False
        assert is_post_node_policy_gate_escalation_review_id("hitl_review_a_b") is False
        assert is_post_node_policy_gate_escalation_review_id(None) is False
        assert is_post_node_policy_gate_escalation_review_id(123) is False

    def test_node_id_is_sanitised_and_defaulted(self) -> None:
        review_id = make_policy_gate_escalation_review_id("node/with spaces", ESCALATION_STAGE_GATE_NODE)
        assert review_id.startswith("policy_gate_escalation_node_node_with_spaces_")
        defaulted = make_policy_gate_escalation_review_id("", ESCALATION_STAGE_GATE_NODE)
        assert defaulted.startswith("policy_gate_escalation_node_node_")


class TestEscalationPayload:
    def test_round_trip(self) -> None:
        escalation = _escalation()

        restored = PolicyGateEscalation.from_mapping(escalation.to_payload())

        assert restored == escalation
        assert escalation.to_payload()["kind"] == POLICY_GATE_ESCALATION_KIND

    def test_from_mapping_tolerates_missing_optionals_and_kind(self) -> None:
        restored = PolicyGateEscalation.from_mapping(
            {
                "review_id": "r1",
                "policy_gate_id": "g1",
                "check_id": "c1",
            }
        )

        assert restored is not None
        assert restored.to_payload()["kind"] == POLICY_GATE_ESCALATION_KIND
        assert not restored.run_id
        assert not restored.node_id
        assert not restored.check_name
        assert restored.stage == ESCALATION_STAGE_GATE_NODE
        assert restored.origin == "policy_gate"
        assert not restored.reason

    @pytest.mark.parametrize(
        "value",
        [
            None,
            [],
            "nope",
            {"kind": "other", "review_id": "r", "policy_gate_id": "g", "check_id": "c"},
            {"review_id": "", "policy_gate_id": "g", "check_id": "c"},
            {"review_id": "r", "policy_gate_id": None, "check_id": "c"},
            {"review_id": "r", "policy_gate_id": "g", "check_id": 123},
        ],
    )
    def test_from_mapping_rejects_malformed(self, value: object) -> None:
        assert PolicyGateEscalation.from_mapping(value) is None

    def test_build_from_exception_generates_and_accepts_review_id(self) -> None:
        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="boom",
        )

        generated = build_policy_gate_escalation(exc, run_id=_RUN_ID, stage=ESCALATION_STAGE_GATE_NODE)
        explicit = build_policy_gate_escalation(exc, run_id=None, stage=ESCALATION_STAGE_POST_NODE, origin="human_gate", review_id="explicit-id")

        assert generated.review_id.startswith("policy_gate_escalation_node_n1_")
        assert generated.run_id == str(_RUN_ID)
        assert generated.check_result_id == "result-1"
        assert generated.reason == "boom"
        assert explicit.review_id == "explicit-id"
        assert not explicit.run_id
        assert explicit.origin == "human_gate"

    def test_exception_message_includes_detail_only_when_present(self) -> None:
        with_detail = PolicyGateEscalationRequiredError(node_id="n", policy_gate_id="g", check_id="c", check_name="x", detail="why")
        without = PolicyGateEscalationRequiredError(node_id="n", policy_gate_id="g", check_id="c", check_name="x")

        assert "Policy gate escalation required for check 'x': why" in str(with_detail)
        assert str(without) == "Policy gate escalation required for check 'x'"
        assert with_detail.check_result_id is None

    def test_summary_description_and_interrupt_payload(self) -> None:
        escalation = _escalation()

        summary = policy_gate_escalation_summary(escalation)
        description = policy_gate_escalation_description(escalation)
        payload = policy_gate_escalation_interrupt_payload(escalation)

        assert "policy_gate=" in summary
        assert "check=esc-check" in summary
        assert "node=n1" in summary
        assert "reason=pattern did not match" in summary
        assert POLICY_GATE_ESCALATION_HONESTY_BOUNDARY in description
        assert payload["review_id"] == escalation.review_id
        assert payload["escalation"] == escalation.to_payload()
        assert payload["subject"] == summary
        assert payload["description"] == description

    def test_summary_without_node_or_reason(self) -> None:
        escalation = _escalation(node_id="", reason="")
        summary = policy_gate_escalation_summary(escalation)
        assert "node=" not in summary
        assert "reason=" not in summary
        assert "policy gate requires human approval" in policy_gate_escalation_description(escalation)


class TestExemption:
    def test_matches_on_full_key(self) -> None:
        exemption = policy_gate_escalation_exemption(_escalation())

        assert exemption.matches(run_id=str(_RUN_ID), policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1") is True
        assert exemption.matches(run_id="other", policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1") is False
        assert exemption.matches(run_id=None, policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1") is False
        assert exemption.matches(run_id=str(_RUN_ID), policy_gate_id="g", check_id=str(_CHECK_ID), node_id="n1") is False
        assert exemption.matches(run_id=str(_RUN_ID), policy_gate_id=str(_GATE_ID), check_id="c", node_id="n1") is False
        assert exemption.matches(run_id=str(_RUN_ID), policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n2") is False

    def test_empty_exemption_never_matches(self) -> None:
        empty = PolicyGateEscalationExemption(review_id="", run_id="", node_id="", policy_gate_id="", check_id="")
        assert empty.matches(run_id="", policy_gate_id="", check_id="", node_id="") is False

    def test_evidence_round_trip_and_malformed(self) -> None:
        exemption = policy_gate_escalation_exemption(_escalation())
        evidence = exemption.evidence()

        assert evidence["honesty_boundary"] == POLICY_GATE_ESCALATION_HONESTY_BOUNDARY
        assert PolicyGateEscalationExemption.from_evidence(evidence) == exemption
        assert PolicyGateEscalationExemption.from_evidence(None) is None
        assert PolicyGateEscalationExemption.from_evidence({"kind": "other"}) is None
        assert PolicyGateEscalationExemption.from_evidence({"kind": POLICY_GATE_ESCALATION_KIND, "review_id": "r"}) is None

    def test_find_matching_accepts_instances_and_evidence(self) -> None:
        exemption = policy_gate_escalation_exemption(_escalation())

        found_instance = find_matching_escalation_exemption([exemption], run_id=str(_RUN_ID), policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1")
        found_dict = find_matching_escalation_exemption(
            [{"kind": "other"}, exemption.evidence()],
            run_id=str(_RUN_ID),
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            node_id="n1",
        )

        assert found_instance == exemption
        assert found_dict == exemption
        assert find_matching_escalation_exemption(None, run_id=str(_RUN_ID), policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1") is None
        assert find_matching_escalation_exemption([exemption], run_id="other", policy_gate_id=str(_GATE_ID), check_id=str(_CHECK_ID), node_id="n1") is None

    def test_escalation_exemption_evidence_normalises_and_drops_malformed(self) -> None:
        exemption = policy_gate_escalation_exemption(_escalation())

        normalised = escalation_exemption_evidence([exemption, "junk", {"bad": 1}])

        assert normalised == [exemption.evidence()]
        assert not escalation_exemption_evidence(None)


# ---------------------------------------------------------------------------
# Decide seam + exemption skip + persistence failure
# ---------------------------------------------------------------------------


class TestDecideAfterPersistEscalate:
    def test_failed_escalate_raises_typed_escalation_with_result_id(self) -> None:
        dto = _check_dto()
        result = CheckEngine().evaluate_result({"body": "no match"}, dto)  # type: ignore[arg-type]
        result_id = uuid.uuid4()

        with pytest.raises(PolicyGateEscalationRequiredError) as excinfo:
            _decide_after_persist(dto, result, node_id="review-1", check_result_id=result_id)

        exc = excinfo.value
        assert exc.node_id == "n1"
        assert exc.policy_gate_id == str(_GATE_ID)
        assert exc.check_id == str(_CHECK_ID)
        assert exc.check_name == "esc-check"
        assert exc.check_result_id == str(result_id)

    def test_passing_escalate_does_not_raise(self) -> None:
        dto = _check_dto(config={"pattern": "HIT", "field": "body"})
        result = CheckEngine().evaluate_result({"body": "HIT"}, dto)  # type: ignore[arg-type]

        _decide_after_persist(dto, result, node_id="n1")
        assert result.passed is True

    def test_escalate_without_gate_fails_closed_as_block(self) -> None:
        dto = _check_dto(policy_gate_id=None)
        result = CheckEngine().evaluate_result({"body": "no match"}, dto)  # type: ignore[arg-type]

        with pytest.raises(CheckBlockedError):
            _decide_after_persist(dto, result, node_id="n1")

    def test_escalate_node_id_falls_back_to_the_passed_node(self) -> None:
        dto = _check_dto(node_id=None)
        result = CheckEngine().evaluate_result({"body": "no match"}, dto)  # type: ignore[arg-type]

        with pytest.raises(PolicyGateEscalationRequiredError) as excinfo:
            _decide_after_persist(dto, result, node_id="review-1")

        assert excinfo.value.node_id == "review-1"


class TestRunChecksExemptionSkip:
    @pytest.mark.asyncio
    async def test_approved_exemption_skips_the_escalate_check_before_compute(self) -> None:
        dto = _check_dto()
        exemption = policy_gate_escalation_exemption(_escalation()).evidence()

        results = await run_checks_persist_before_decide(
            check_defs=[dto],
            resolve_check_target=lambda _dto: {"body": "no match"},
            run_id=_RUN_ID,
            resolve_model_judge=lambda _dto: None,
            approved_escalations=[exemption],
        )

        assert not results

    @pytest.mark.asyncio
    async def test_non_matching_exemption_still_raises(self) -> None:
        dto = _check_dto()
        other = policy_gate_escalation_exemption(_escalation(run_id="other-run")).evidence()

        with pytest.raises(PolicyGateEscalationRequiredError):
            await run_checks_persist_before_decide(
                check_defs=[dto],
                resolve_check_target=lambda _dto: {"body": "no match"},
                run_id=_RUN_ID,
                resolve_model_judge=lambda _dto: None,
                approved_escalations=[other],
            )

    @pytest.mark.asyncio
    async def test_approved_exemption_does_not_skip_warn_checks(self) -> None:
        dto = _check_dto(failure_behaviour="warn")
        exemption = policy_gate_escalation_exemption(_escalation()).evidence()

        results = await run_checks_persist_before_decide(
            check_defs=[dto],
            resolve_check_target=lambda _dto: {"body": "no match"},
            run_id=_RUN_ID,
            resolve_model_judge=lambda _dto: None,
            approved_escalations=[exemption],
        )

        assert "esc-check" in results


class TestPersistFailureEscalateFailsClosed:
    @pytest.mark.asyncio
    async def test_escalate_persist_failure_raises_blocked_with_marker(self) -> None:
        dto = _check_dto()
        result = CheckEngine().evaluate_result({"body": "no match"}, dto)  # type: ignore[arg-type]

        @asynccontextmanager
        async def _broken_factory():
            raise RuntimeError("db down")
            yield  # pragma: no cover

        with patch.object(check_persist_order, "set_rls_org", new=AsyncMock()), patch.object(check_persist_order, "set_rls_execution_context", new=AsyncMock()), pytest.raises(CheckBlockedError) as excinfo:
            await _persist_check_outcome(
                dto,
                result,
                session_factory=_broken_factory,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id="n1",
            )

        assert "persistence_failure" in excinfo.value.detail

    @pytest.mark.asyncio
    async def test_warn_persist_failure_remains_fail_open(self) -> None:
        dto = _check_dto(failure_behaviour="warn")
        result = CheckEngine().evaluate_result({"body": "no match"}, dto)  # type: ignore[arg-type]

        @asynccontextmanager
        async def _broken_factory():
            raise RuntimeError("db down")
            yield  # pragma: no cover

        with (
            patch.object(check_persist_order, "set_rls_org", new=AsyncMock()),
            patch.object(check_persist_order, "set_rls_execution_context", new=AsyncMock()),
        ):
            persisted, row_id = await _persist_check_outcome(
                dto,
                result,
                session_factory=_broken_factory,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id="n1",
            )

        assert persisted is False
        assert row_id is None


# ---------------------------------------------------------------------------
# Evidence + audit recorder (fail-open)
# ---------------------------------------------------------------------------


class _RecorderSession:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _RecorderSession:
        return self


def _recorder_factory():
    @asynccontextmanager
    async def _factory():
        yield _RecorderSession()

    return _factory


class TestRecordPolicyGateEscalationResolution:
    @pytest.mark.asyncio
    async def test_approved_records_evidence_and_audit(self) -> None:
        evidence = MagicMock()
        audit = AsyncMock()
        with (
            patch("farna.core.check_engine.evidence_layer.append_evidence", evidence),
            patch("farna.core.audit_logger.append_audit_event", audit),
            patch("farna.db.run_ownership.resolve_run_owner_team_id", AsyncMock(return_value=uuid.uuid4())),
            patch("farna.core.pipeline_engine.policy_gate_escalation.set_rls_org", AsyncMock()),
            patch("farna.core.pipeline_engine.policy_gate_escalation.set_rls_execution_context", AsyncMock()),
        ):
            await record_policy_gate_escalation_resolution(
                _recorder_factory(),
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                escalation=_escalation(),
                approved=True,
            )

        evidence.assert_called_once()
        kwargs = evidence.call_args.kwargs
        assert kwargs["key"] == f"gate_decision_{_GATE_ID}"
        assert kwargs["value"] is True
        assert kwargs["producer_type"] == "policy_gate"
        assert kwargs["producer_id"] == _GATE_ID
        audit.assert_awaited_once()
        audit_kwargs = audit.await_args.kwargs
        assert audit_kwargs["event_type"] == "policy_gate.escalation_approved"
        assert audit_kwargs["resource_id"] == _GATE_ID
        assert audit_kwargs["payload_json"]["origin"] == "policy_gate"

    @pytest.mark.asyncio
    async def test_rejected_records_rejected_audit(self) -> None:
        evidence = MagicMock()
        audit = AsyncMock()
        with (
            patch("farna.core.check_engine.evidence_layer.append_evidence", evidence),
            patch("farna.core.audit_logger.append_audit_event", audit),
            patch("farna.db.run_ownership.resolve_run_owner_team_id", AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.policy_gate_escalation.set_rls_org", AsyncMock()),
            patch("farna.core.pipeline_engine.policy_gate_escalation.set_rls_execution_context", AsyncMock()),
        ):
            await record_policy_gate_escalation_resolution(
                _recorder_factory(),
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                escalation=_escalation(origin=ESCALATION_ORIGIN_HUMAN_GATE),
                approved=False,
            )

        assert evidence.call_args.kwargs["value"] is False
        assert audit.await_args.kwargs["event_type"] == "policy_gate.escalation_rejected"
        assert audit.await_args.kwargs["payload_json"]["origin"] == ESCALATION_ORIGIN_HUMAN_GATE

    @pytest.mark.asyncio
    async def test_missing_context_skips_without_raising(self) -> None:
        result = await record_policy_gate_escalation_resolution(
            None,
            org_id=_ORG_ID,
            run_id=_RUN_ID,
            escalation=_escalation(),
            approved=True,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_recorder_failure_is_fail_open(self) -> None:
        @asynccontextmanager
        async def _broken_factory():
            raise RuntimeError("db down")
            yield  # pragma: no cover

        await record_policy_gate_escalation_resolution(
            _broken_factory,
            org_id=_ORG_ID,
            run_id=_RUN_ID,
            escalation=_escalation(),
            approved=True,
        )

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self) -> None:
        @asynccontextmanager
        async def _cancelled_factory():
            raise asyncio.CancelledError
            yield  # pragma: no cover

        with pytest.raises(asyncio.CancelledError):
            await record_policy_gate_escalation_resolution(
                _cancelled_factory,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                escalation=_escalation(),
                approved=True,
            )

    def test_approved_escalations_from_state_normalises(self) -> None:
        evidence = policy_gate_escalation_exemption(_escalation()).evidence()

        assert not approved_escalations_from_state({"no-key": []})
        assert approved_escalations_from_state({"_policy_gate_escalation_exemptions": [evidence, {"bad": 1}]}) == [evidence]


# ---------------------------------------------------------------------------
# Guardrail gate outcomes (policy-gate path + undefined)
# ---------------------------------------------------------------------------


class _GateStub:
    def __init__(self) -> None:
        self.id = _GATE_ID


def _guardrail_def(action: str) -> object:
    from farna.core.check_engine import CheckDefinition, CheckType

    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        name=f"guardrail-{action}",
        check_type=CheckType.GUARDRAIL,
        config={"type": "regex", "pattern": "SECRET", "field": "body", "action": action},
        failure_behaviour="warn",
    )


def _violation_result(check_def: object) -> object:
    from farna.core.check_engine import CheckType

    mirrored = check_def.model_copy(update={"check_type": CheckType.REGEX, "failure_behaviour": "warn"})  # type: ignore[attr-defined]
    return CheckEngine().evaluate({"body": "SECRET_leaked"}, mirrored)


class TestGuardrailEscalationPaths:
    def test_defined_escalate_outcome_raises_typed_escalation(self) -> None:
        check_def = _guardrail_def("escalate")
        result = _violation_result(check_def)
        outcome = Outcome(result=False, action="escalate", check_result_id=uuid.uuid4(), error=None)

        with pytest.raises(PolicyGateEscalationRequiredError) as excinfo:
            _apply_gate_outcome(outcome, _GateStub(), check_def, result, [])

        assert excinfo.value.policy_gate_id == str(_GATE_ID)
        assert excinfo.value.check_result_id == str(result.id)  # type: ignore[attr-defined]

    def test_undefined_escalate_outcome_fails_closed(self) -> None:
        check_def = _guardrail_def("escalate")
        outcome = Outcome(result=None, action="escalate", check_result_id=None, error="no_check_result")

        with pytest.raises(GuardrailBlockedError):
            _apply_gate_outcome(outcome, _GateStub(), check_def, _violation_result(check_def), [])

    def test_direct_escalate_action_fails_closed_at_sync_seam(self) -> None:
        check_def = _guardrail_def("escalate")
        decision = _detect_block([check_def], [_violation_result(check_def)])

        assert decision.blocked is True
        assert decision.blocking_check_name == "guardrail-escalate"
        assert "failing closed" in decision.block_message

    def test_evaluate_guardrails_raises_for_direct_escalate(self) -> None:
        check_def = _guardrail_def("escalate")
        with pytest.raises(GuardrailBlockedError):
            evaluate_guardrails(CheckEngine(), [check_def], {"body": "SECRET_leaked"}, raise_on_block=True)


# ---------------------------------------------------------------------------
# Decision-record read semantics vocabulary
# ---------------------------------------------------------------------------


class TestResolvedActionReadSemantics:
    def test_vocabulary_partitions_terminal_and_routing(self) -> None:
        assert set(TERMINAL_RESOLVED_ACTION_VALUES) | set(ROUTING_RESOLVED_ACTION_VALUES) == set(RESOLVED_ACTION_VALUES)
        assert not set(TERMINAL_RESOLVED_ACTION_VALUES) & set(ROUTING_RESOLVED_ACTION_VALUES)
        assert is_routing_resolved_action("escalate") is True
        assert is_routing_resolved_action("block") is False
        assert is_routing_resolved_action(None) is False


# ---------------------------------------------------------------------------
# Authoring: policy-gate transition ranks, guardrail vocab, CLI model
# ---------------------------------------------------------------------------


class TestAuthoringEscalate:
    def test_action_ranks_raise_weaken_and_unknown(self) -> None:
        from farna.core.check_engine.policy_gate import (
            POLICY_GATE_ACTION_VALUES,
            is_policy_gate_raising,
            is_policy_gate_weakening,
            policy_gate_action_rank,
        )

        assert POLICY_GATE_ACTION_VALUES == ("warn", "escalate", "block")
        assert policy_gate_action_rank("warn") == 0
        assert policy_gate_action_rank("escalate") == 1
        assert policy_gate_action_rank("block") == 2
        assert policy_gate_action_rank("bogus") is None
        assert is_policy_gate_raising("warn", "escalate") is True
        assert is_policy_gate_raising("warn", "block") is True
        assert is_policy_gate_raising("block", "warn") is False
        assert is_policy_gate_raising("bogus", "warn") is False
        assert is_policy_gate_raising("warn", "bogus") is False
        assert is_policy_gate_weakening("block", "escalate") is True
        assert is_policy_gate_weakening("escalate", "warn") is True
        assert is_policy_gate_weakening("warn", "escalate") is False
        assert is_policy_gate_weakening("bogus", "warn") is False
        assert is_policy_gate_weakening("warn", "bogus") is False

    def test_guardrail_action_validator_accepts_escalate(self) -> None:
        from farna.core.check_engine.check_definition_write import _reject_invalid_action

        _reject_invalid_action({"action": "escalate"})
        with pytest.raises(HTTPException) as excinfo:
            _reject_invalid_action({"action": "bogus"})
        assert "escalate" in str(excinfo.value)

    def test_mcp_transition_scope_handles_escalate(self) -> None:
        from farna.api.mcp_tools import checks as mcp_checks
        from farna.core.mcp.scope_validator import MCPAuthorizationError

        with patch.object(mcp_checks, "_assert_gate_write_scope") as scope:
            assert mcp_checks._assert_gate_transition_scope("warn", "escalate", None) is None
            scope.assert_called_with("gate.enforcement.raise")

        with patch.object(mcp_checks, "_assert_gate_write_scope") as scope:
            assert mcp_checks._assert_gate_transition_scope("escalate", "block", "raised") == "raised"
            scope.assert_called_with("gate.enforcement.raise")

        with patch.object(mcp_checks, "_assert_gate_write_scope") as scope:
            assert mcp_checks._assert_gate_transition_scope("block", "escalate", "lowered") == "lowered"
            scope.assert_called_with("gate.enforcement.weaken")

        with patch.object(mcp_checks, "_assert_gate_write_scope"), pytest.raises(MCPAuthorizationError, match="non-blank reason"):
            mcp_checks._assert_gate_transition_scope("block", "escalate", "  ")

        with patch.object(mcp_checks, "_assert_gate_write_scope") as scope:
            assert mcp_checks._assert_gate_transition_scope(None, "escalate", None) is None
            scope.assert_called_with("gate.enforcement.raise")

        with patch.object(mcp_checks, "_assert_gate_write_scope") as scope:
            assert mcp_checks._assert_gate_transition_scope("escalate", "escalate", "same") == "same"
            scope.assert_not_called()

        with pytest.raises(MCPAuthorizationError, match="warn"):
            mcp_checks._assert_gate_transition_scope("warn", "bogus", None)

    def test_mcp_transition_scope_rejects_unsupported_transition(self) -> None:
        from farna.api.mcp_tools import checks as mcp_checks
        from farna.core.mcp.scope_validator import MCPAuthorizationError

        with (
            patch.object(mcp_checks, "_assert_gate_write_scope"),
            pytest.raises(MCPAuthorizationError, match="Unsupported"),
        ):
            mcp_checks._apply_gate_transition("warn", "warn", None)

    def test_rest_update_reason_enforces_escalate_transitions(self) -> None:
        from types import SimpleNamespace

        from farna.api.routes import checks as checks_routes
        from farna.api.routes.checks import _resolve_gate_update_reason

        principal = MagicMock()
        with patch.object(checks_routes, "_require_gate_action_permission") as permission:
            assert _resolve_gate_update_reason("warn", SimpleNamespace(action="escalate", reason=None), principal) is None
            assert permission.call_args.kwargs["permission"] == "gate.enforcement.raise"

        with patch.object(checks_routes, "_require_gate_action_permission") as permission:
            assert _resolve_gate_update_reason("block", SimpleNamespace(action="escalate", reason="lower"), principal) == "lower"
            assert permission.call_args.kwargs["permission"] == "gate.enforcement.weaken"

        with patch.object(checks_routes, "_require_gate_action_permission"), pytest.raises(HTTPException):
            _resolve_gate_update_reason("block", SimpleNamespace(action="escalate", reason=None), principal)

        with patch.object(checks_routes, "_require_gate_action_permission") as permission:
            assert _resolve_gate_update_reason("escalate", SimpleNamespace(action="escalate", reason="kept"), principal) == "kept"
            permission.assert_not_called()

    def test_cli_apply_model_accepts_escalate(self) -> None:
        from farna.cli.apply.models import ApplyGraphPolicyGate

        gate = ApplyGraphPolicyGate(action="escalate", check_id=_CHECK_ID)

        assert gate.action == "escalate"
