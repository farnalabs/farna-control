"""FAR-1694 S5: policy-gate escalation suspension + resume through the shared HITL path.

Covers:
  * gate-node failed escalate check suspends via ``interrupt()`` and stamps
    pending state;
  * gate-node approval records the decision, clears pending, grants a one-shot
    exemption (so the re-check is skipped) and continues to the gate;
  * gate-node rejection fails closed (``CheckBlockedError``);
  * corrupt / foreign / unknown decisions re-interrupt or fail closed;
  * human-mode escalate parity: a rejected human-mode escalate gate suspends a
    second human review; approval returns an approved gate artifact;
  * post-node escalation is routed through ``_handle_graph_interrupt`` (post
    review-id prefix) and ``_handle_stream_event`` propagates the outcome;
  * ``resolve_post_node_policy_gate_escalation`` resolves approve/reject/missing
    /lookup-failure/unknown-action and returns the exemption state update;
  * ``_create_interrupt_gate_row`` stamps a policy-gate escalation onto
    ``gate_config_json`` (and leaves other escalations untouched);
  * ``_resume_stream_and_handle_errors`` terminalises a rejected post-node
    escalation and merges an approved exemption state update.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Annotated, Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import StateGraph
from langgraph.types import Interrupt

from farna.core.check_engine import CheckBlockedError
from farna.core.check_engine.policy_gate_escalation import (
    ESCALATION_ORIGIN_HUMAN_GATE,
    ESCALATION_STAGE_GATE_NODE,
    ESCALATION_STAGE_POST_NODE,
    POLICY_GATE_ESCALATION_CONFIG_KEY,
    POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY,
    PolicyGateEscalation,
    PolicyGateEscalationRequiredError,
    make_policy_gate_escalation_review_id,
)
from farna.core.guardrails.loop_intercept import GUARDRAIL_ESCALATION_CONFIG_KEY, GUARDRAIL_ESCALATION_KIND
from farna.core.pipeline_engine import escalation_claims, node_hitl
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.hitl import resolve_post_node_policy_gate_escalation
from farna.core.pipeline_engine.executor_parts.support import _StreamContext, _StreamState
from farna.core.pipeline_engine.graph_cache import _pipeline_state_reducer
from farna.core.pipeline_engine.node_hitl import (
    _rejected_human_mode_escalation_dto,
    make_hitl_review_fn,
)

_ORG_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")
_RUN_ID = uuid.UUID("66666666-7777-8888-9999-aaaaaaaaaaaa")
_GATE_ID = uuid.UUID("bbbbbbbb-cccc-dddd-eeee-ffffffffffff")
_CHECK_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")


@pytest.fixture(autouse=True)
def _autonomy_gating_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = MagicMock()
    registry.resolve_flag = AsyncMock(return_value=False)
    monkeypatch.setattr("farna.core.feature_flags.get_registry", lambda: registry)


def _escalate_dto(**overrides: object) -> CheckDefDTO:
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


def _escalation(
    *,
    review_id: str | None = None,
    run_id: uuid.UUID = _RUN_ID,
    origin: str = "policy_gate",
    stage: str = ESCALATION_STAGE_GATE_NODE,
) -> PolicyGateEscalation:
    return PolicyGateEscalation(
        review_id=review_id or make_policy_gate_escalation_review_id("n1", stage),
        run_id=str(run_id),
        node_id="n1",
        policy_gate_id=str(_GATE_ID),
        check_id=str(_CHECK_ID),
        check_name="esc-check",
        check_result_id="result-1",
        stage=stage,
        origin=origin,
        reason="pattern did not match",
    )


def _raising_interrupt(captured: list[dict[str, object]]):
    def _raise(payload: dict[str, object]) -> None:
        captured.append(payload)
        raise GraphInterrupt((Interrupt(value=payload),))

    return _raise


def _claim_config(escalation: PolicyGateEscalation) -> dict[str, Any]:
    return {POLICY_GATE_ESCALATION_CONFIG_KEY: escalation.to_payload()}


def _install_claim_loader(monkeypatch: pytest.MonkeyPatch, gate_config: dict[str, Any] | None) -> AsyncMock:
    loader = AsyncMock(return_value=gate_config)
    monkeypatch.setattr(escalation_claims, "load_escalation_gate_config", loader)
    return loader


# ---------------------------------------------------------------------------
# Gate-node suspension + resume
# ---------------------------------------------------------------------------


class TestGateNodeEscalation:
    @pytest.mark.asyncio
    async def test_failed_escalate_check_suspends_gate_node(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[dict[str, object]] = []
        monkeypatch.setattr(node_hitl, "interrupt", _raising_interrupt(captured))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        state: dict[str, object] = {"artifacts": [], "body": "no match"}

        with pytest.raises(GraphInterrupt):
            await node_fn(state)

        assert len(captured) == 1
        payload = captured[0]
        review_id = payload["review_id"]
        assert isinstance(review_id, str)
        assert review_id.startswith("policy_gate_escalation_node_n1_")
        escalation = payload["escalation"]
        assert isinstance(escalation, dict)
        assert escalation["kind"] == "policy_gate"
        assert escalation["policy_gate_id"] == str(_GATE_ID)
        assert escalation["check_name"] == "esc-check"
        assert "Policy gate escalation" in str(payload["description"])
        assert "_policy_gate_escalation_pending" not in state

    @pytest.mark.asyncio
    async def test_mocked_interrupt_returning_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(return_value=None))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        state: dict[str, object] = {"artifacts": [], "body": "no match"}

        with pytest.raises(CheckBlockedError):
            await node_fn(state)

    @pytest.mark.asyncio
    async def test_approved_resume_records_exemption_and_fires_the_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_approved"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        captured: list[dict[str, object]] = []
        monkeypatch.setattr(node_hitl, "interrupt", _raising_interrupt(captured))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        decision = {"action": "approved", "review_id": review_id}
        state: dict[str, object] = {
            "artifacts": [],
            "body": "no match",
            "_run_id": str(_RUN_ID),
            "_hitl_decision": decision,
        }

        with pytest.raises(GraphInterrupt):
            await node_fn(state)

        record.assert_awaited_once()
        assert record.await_args.kwargs["approved"] is True
        assert "_policy_gate_escalation_pending" not in state
        assert state["_hitl_decision"] is decision
        assert len(captured) == 1
        assert captured[0]["review_id"] == "gate-edge"

    @pytest.mark.asyncio
    async def test_rejected_resume_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_rejected"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        state: dict[str, object] = {
            "artifacts": [],
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "rejected", "review_id": review_id},
        }

        with pytest.raises(CheckBlockedError):
            await node_fn(state)

        record.assert_awaited_once()
        assert record.await_args.kwargs["approved"] is False
        assert "_policy_gate_escalation_pending" not in state

    @pytest.mark.asyncio
    async def test_missing_or_malformed_claim_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_missing"
        mismatched = _escalation(review_id="policy_gate_escalation_node_n1_other")
        post_stage = _escalation(review_id=review_id, stage=ESCALATION_STAGE_POST_NODE)
        malformed_configs: list[dict[str, Any] | None] = [
            None,
            {},
            {POLICY_GATE_ESCALATION_CONFIG_KEY: {"kind": "policy_gate"}},
            _claim_config(mismatched),
            _claim_config(post_stage),
        ]
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", AsyncMock())
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        for gate_config in malformed_configs:
            _install_claim_loader(monkeypatch, gate_config)
            state: dict[str, object] = {
                "artifacts": [],
                "_run_id": str(_RUN_ID),
                "_hitl_decision": {"action": "approved", "review_id": review_id},
            }
            with pytest.raises(CheckBlockedError):
                await node_fn(state)

    @pytest.mark.asyncio
    async def test_unknown_action_and_foreign_replay_reinterrupt_then_resolve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_unknown"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        calls: list[dict[str, object]] = []

        def _interrupt(payload: dict[str, object]) -> dict[str, object]:
            calls.append(payload)
            if len(calls) == 1:
                return {"action": "approved", "review_id": "someone-else"}
            if len(calls) == 2:
                return {"action": "approved", "review_id": review_id}
            raise GraphInterrupt((Interrupt(value=payload),))

        monkeypatch.setattr(node_hitl, "interrupt", _interrupt)
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        state: dict[str, object] = {
            "artifacts": [],
            "body": "no match",
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "manual_output", "review_id": review_id},
        }

        with pytest.raises(GraphInterrupt):
            await node_fn(state)

        assert len(calls) == 3
        assert calls[0]["review_id"] == review_id
        assert calls[1]["review_id"] == review_id
        assert calls[2]["review_id"] == "gate-edge"
        record.assert_awaited_once()
        assert record.await_args.kwargs["approved"] is True

    @pytest.mark.asyncio
    async def test_non_dict_replay_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_nondict"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(return_value=None))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[_escalate_dto()])
        state: dict[str, object] = {
            "artifacts": [],
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "manual_output", "review_id": review_id},
        }

        with pytest.raises(CheckBlockedError):
            await node_fn(state)

    @pytest.mark.asyncio
    async def test_resolver_ignores_absent_non_dict_and_other_gate_decisions(self) -> None:
        state: dict[str, Any] = {"artifacts": []}
        assert await node_hitl._resolve_pending_gate_node_escalation(state, gate_review_id="gate-edge", session_factory=None, org_id=_ORG_ID) is None
        state["_hitl_decision"] = "not-a-dict"
        assert await node_hitl._resolve_pending_gate_node_escalation(state, gate_review_id="gate-edge", session_factory=None, org_id=_ORG_ID) is None
        state["_hitl_decision"] = {"action": "approved", "review_id": "hitl_review_a_b"}
        assert await node_hitl._resolve_pending_gate_node_escalation(state, gate_review_id="gate-edge", session_factory=None, org_id=_ORG_ID) is None
        state["_hitl_decision"] = {"action": "approved", "review_id": "policy_gate_escalation_post_n1_x"}
        assert await node_hitl._resolve_pending_gate_node_escalation(state, gate_review_id="gate-edge", session_factory=None, org_id=_ORG_ID) is None

    @pytest.mark.asyncio
    async def test_no_escalation_early_returns_leave_result_unchanged(self) -> None:
        condition_node = make_hitl_review_fn({"review_id": "gate-edge", "condition": "run_gate"})
        condition_result = await condition_node({"artifacts": [], "run_gate": False})
        assert condition_result["artifacts"][0]["status"] == "condition_skipped"
        assert POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY not in condition_result
        assert "_hitl_decision" not in condition_result

        resume_node = make_hitl_review_fn({"review_id": "gate-edge"})
        resume_result = await resume_node(
            {
                "artifacts": [],
                "_hitl_decision": {"action": "approved", "review_id": "gate-edge"},
            }
        )
        assert resume_result["artifacts"][0]["result"] == "approved"
        assert POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY not in resume_result
        assert "_hitl_decision" not in resume_result

    @pytest.mark.asyncio
    async def test_approved_gate_node_escalation_exemption_attached_on_condition_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_skip"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge", "condition": "run_gate"})
        state: dict[str, object] = {
            "artifacts": [],
            "run_gate": False,
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "approved", "review_id": review_id},
        }

        result = await node_fn(state)

        assert result["artifacts"][0]["status"] == "condition_skipped"
        exemptions = result[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY]
        assert isinstance(exemptions, list)
        assert exemptions[0]["review_id"] == review_id
        assert result["_hitl_decision"] is None
        record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_approved_gate_node_escalation_exemption_attached_on_check_condition_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_check_cond"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        check_def = CheckDefDTO(
            id=_CHECK_ID,
            org_id=_ORG_ID,
            node_id="n1",
            name="quality-check",
            check_type="regex",
            config={"pattern": "pass", "field": "level"},
            failure_behaviour="warn",
        )
        node_fn = make_hitl_review_fn(
            {
                "review_id": "gate-edge",
                "check_condition": {"check_name": "quality-check", "threshold": 0.8, "operator": "lt"},
            },
            check_definitions=[check_def],
        )
        state: dict[str, object] = {
            "artifacts": [],
            "level": "pass",
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "approved", "review_id": review_id},
        }

        result = await node_fn(state)

        assert result["artifacts"][0]["status"] == "condition_skipped"
        exemptions = result[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY]
        assert isinstance(exemptions, list)
        assert exemptions[0]["review_id"] == review_id
        assert result["_hitl_decision"] is None
        record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_approved_gate_node_escalation_exemption_attached_on_autonomy_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_autonomy"
        escalation = _escalation(review_id=review_id)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        node_fn = make_hitl_review_fn({"review_id": "gate-edge", "human_only": False})
        state: dict[str, object] = {
            "artifacts": [],
            "_run_id": str(_RUN_ID),
            "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
            "_hitl_decision": {"action": "approved", "review_id": review_id},
        }

        result = await node_fn(state)

        assert result["artifacts"][0]["status"] == "skipped"
        exemptions = result[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY]
        assert isinstance(exemptions, list)
        assert exemptions[0]["review_id"] == review_id
        assert result["_hitl_decision"] is None
        record.assert_awaited_once()


class TestGateNodeEscalationRealGraph:
    @pytest.mark.asyncio
    async def test_real_graph_approval_grants_exemption_without_second_interrupt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", AsyncMock())
        loader = _install_claim_loader(monkeypatch, None)
        node_fn = make_hitl_review_fn(
            {"review_id": "gate-edge", "human_only": False},
            check_definitions=[_escalate_dto()],
        )
        graph: StateGraph[Any] = StateGraph(Annotated[dict[str, Any], _pipeline_state_reducer])
        graph.add_node("gate", node_fn)
        graph.set_entry_point("gate")
        graph.add_edge("gate", "__end__")
        compiled = graph.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": str(uuid.uuid4())}}
        prior_exemption = {"review_id": "prior-review", "run_id": str(_RUN_ID)}

        first = await compiled.ainvoke(
            {
                "artifacts": [],
                "body": "no match",
                "_run_id": str(_RUN_ID),
                "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
                POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [prior_exemption],
            },
            config,
        )
        interrupts = first.get("__interrupt__") or ()
        assert len(interrupts) == 1
        payload = interrupts[0].value
        escalation = PolicyGateEscalation.from_mapping(payload["escalation"])
        assert escalation is not None
        review_id = escalation.review_id
        loader.return_value = _claim_config(escalation)
        await compiled.aupdate_state(
            config,
            {"_hitl_decision": {"action": "approved", "review_id": review_id}},
        )

        async for _event in compiled.astream_events(None, config, version="v2"):
            pass

        snapshot = await compiled.aget_state(config)
        values = snapshot.values
        assert values["_hitl_decision"] is None
        assert values["artifacts"][0]["status"] == "skipped"
        exemptions = values[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY]
        assert [entry["review_id"] for entry in exemptions] == ["prior-review", review_id]

    @pytest.mark.asyncio
    async def test_real_graph_rejection_raises_check_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", AsyncMock())
        loader = _install_claim_loader(monkeypatch, None)
        node_fn = make_hitl_review_fn(
            {"review_id": "gate-edge", "human_only": False},
            check_definitions=[_escalate_dto()],
        )
        graph: StateGraph[Any] = StateGraph(Annotated[dict[str, Any], _pipeline_state_reducer])
        graph.add_node("gate", node_fn)
        graph.set_entry_point("gate")
        graph.add_edge("gate", "__end__")
        compiled = graph.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": str(uuid.uuid4())}}
        first = await compiled.ainvoke(
            {
                "artifacts": [],
                "body": "no match",
                "_run_id": str(_RUN_ID),
                "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
            },
            config,
        )
        payload = first["__interrupt__"][0].value
        escalation = PolicyGateEscalation.from_mapping(payload["escalation"])
        assert escalation is not None
        loader.return_value = _claim_config(escalation)
        await compiled.aupdate_state(
            config,
            {"_hitl_decision": {"action": "rejected", "review_id": escalation.review_id}},
        )

        with pytest.raises(CheckBlockedError):
            async for _event in compiled.astream_events(None, config, version="v2"):
                pass

    @pytest.mark.asyncio
    async def test_real_graph_missing_or_malformed_claim_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", AsyncMock())
        loader = _install_claim_loader(monkeypatch, None)
        node_fn = make_hitl_review_fn(
            {"review_id": "gate-edge", "human_only": False},
            check_definitions=[_escalate_dto()],
        )
        for gate_config in (None, {}, {POLICY_GATE_ESCALATION_CONFIG_KEY: {"bad": 1}}):
            graph: StateGraph[Any] = StateGraph(Annotated[dict[str, Any], _pipeline_state_reducer])
            graph.add_node("gate", node_fn)
            graph.set_entry_point("gate")
            graph.add_edge("gate", "__end__")
            compiled = graph.compile(checkpointer=InMemorySaver())
            config = {"configurable": {"thread_id": str(uuid.uuid4())}}
            first = await compiled.ainvoke(
                {
                    "artifacts": [],
                    "body": "no match",
                    "_run_id": str(_RUN_ID),
                    "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
                },
                config,
            )
            payload = first["__interrupt__"][0].value
            review_id = payload["review_id"]
            loader.return_value = gate_config
            await compiled.aupdate_state(
                config,
                {"_hitl_decision": {"action": "approved", "review_id": review_id}},
            )
            with pytest.raises(CheckBlockedError):
                async for _event in compiled.astream_events(None, config, version="v2"):
                    pass


class TestHumanModeEscalateParity:
    @pytest.mark.asyncio
    async def test_rejected_human_mode_escalate_suspends_escalation_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[dict[str, object]] = []
        monkeypatch.setattr(node_hitl, "interrupt", _raising_interrupt(captured))
        dto = _escalate_dto(policy_gate_evaluation_mode="human")
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[dto])
        state: dict[str, object] = {
            "artifacts": [],
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "rejected", "review_id": "gate-edge", "reason": "not yet"},
        }

        with pytest.raises(GraphInterrupt):
            await node_fn(state)

        payload = captured[0]
        assert isinstance(payload["review_id"], str)
        assert payload["review_id"].startswith("policy_gate_escalation_node_n1_")
        escalation = payload["escalation"]
        assert isinstance(escalation, dict)
        assert escalation["origin"] == ESCALATION_ORIGIN_HUMAN_GATE
        assert escalation["reason"] == "not yet"
        assert "_policy_gate_escalation_pending" not in state

    @pytest.mark.asyncio
    async def test_approved_human_gate_escalation_returns_approved_artifact(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = "policy_gate_escalation_node_n1_human_ok"
        escalation = _escalation(review_id=review_id, origin=ESCALATION_ORIGIN_HUMAN_GATE)
        _install_claim_loader(monkeypatch, _claim_config(escalation))
        record = AsyncMock()
        monkeypatch.setattr(node_hitl, "record_policy_gate_escalation_resolution", record)
        monkeypatch.setattr(node_hitl, "interrupt", MagicMock(side_effect=AssertionError("must not interrupt")))
        dto = _escalate_dto(policy_gate_evaluation_mode="human")
        node_fn = make_hitl_review_fn({"review_id": "gate-edge"}, check_definitions=[dto])
        state: dict[str, object] = {
            "artifacts": [],
            "_run_id": str(_RUN_ID),
            "_hitl_decision": {"action": "approved", "review_id": review_id},
        }

        result = await node_fn(state)

        assert result["artifacts"][0]["result"] == "approved"
        assert result["artifacts"][0]["node_id"] == "gate-edge"
        assert result["_hitl_decision"] is None
        record.assert_awaited_once()
        assert record.await_args.kwargs["approved"] is True
        assert "_policy_gate_escalation_pending" not in state
        assert POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY not in result

    def test_rejected_human_mode_dto_selection(self) -> None:
        dto = _escalate_dto(policy_gate_evaluation_mode="human")
        approved = {"action": "approved", "review_id": "gate-edge"}
        rejected = {"action": "rejected", "review_id": "gate-edge"}

        assert _rejected_human_mode_escalation_dto(approved, [dto]) is None
        assert _rejected_human_mode_escalation_dto(rejected, None) is None
        assert _rejected_human_mode_escalation_dto(rejected, [_escalate_dto(policy_gate_evaluation_mode="automatic")]) is None
        assert _rejected_human_mode_escalation_dto(rejected, [dto]) is dto

    def test_human_gate_escalation_defaults_node_and_reason(self) -> None:
        from farna.core.pipeline_engine.node_hitl import _human_gate_escalation

        dto = _escalate_dto(policy_gate_evaluation_mode="human", node_id=None)
        escalation = _human_gate_escalation(
            dto,
            gate_review_id="gate-edge",
            run_id=_RUN_ID,
            decision={"action": "rejected"},
        )

        assert escalation.node_id == "gate-edge"
        assert escalation.reason == "human-mode policy gate rejected"
        assert escalation.origin == ESCALATION_ORIGIN_HUMAN_GATE
        assert escalation.stage == ESCALATION_STAGE_GATE_NODE


# ---------------------------------------------------------------------------
# Post-node escalation suspension in the stream handler
# ---------------------------------------------------------------------------


def _stream_ctx(
    check_defs_by_node: dict[str, list[CheckDefDTO]] | None = None,
    checkpoint_post_node: Any = None,
) -> _StreamContext:
    return _StreamContext(
        node_ids={"n1"},
        guard=None,
        completed_node_outputs={},
        run_trace_id=None,
        broker=MagicMock(),
        run_id=_RUN_ID,
        pipeline_id=uuid.uuid4(),
        org_id=_ORG_ID,
        node_token_budgets=None,
        check_definitions_by_node=check_defs_by_node or {"n1": [_escalate_dto()]},
        node_type_map=None,
        checkpoint_post_node=checkpoint_post_node,
    )


class TestPostNodeEscalationStream:
    @pytest.mark.asyncio
    async def test_chain_end_suspends_post_node_escalation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = PipelineExecutor(MagicMock())
        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )
        executor._intercept_node_output_and_run_checks = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
        order: list[str] = []

        async def _checkpoint(node_name: str, node_output: dict[str, Any]) -> None:
            order.append(f"checkpoint:{node_name}:{node_output!r}")

        captured_interrupts: list[Any] = []

        async def _handle_interrupt(interrupts: Any, *_args: Any, **_kwargs: Any) -> tuple[str, None, None, None]:
            order.append("gate")
            captured_interrupts.append(interrupts)
            return ("awaiting_human", None, None, None)

        executor._handle_graph_interrupt = _handle_interrupt  # type: ignore[method-assign]
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_chain_end_output", MagicMock(return_value={"output": {}}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_node_markers", MagicMock(return_value=(None, None, False)))

        outcome = await executor._handle_chain_end_event(
            state=_StreamState(),
            ctx=_stream_ctx(checkpoint_post_node=_checkpoint),
            lg_event={"event": "on_chain_end", "name": "n1", "data": {"output": {}}},
        )

        assert outcome == ("awaiting_human", None, None, None)
        assert order == ["checkpoint:n1:{}", "gate"]
        assert len(captured_interrupts) == 1
        payload = captured_interrupts[0][0].value
        assert payload["review_id"].startswith("policy_gate_escalation_post_n1_")
        escalation = payload["escalation"]
        assert escalation["kind"] == "policy_gate"
        assert escalation["stage"] == ESCALATION_STAGE_POST_NODE
        assert escalation["check_result_id"] == "result-1"

    @pytest.mark.asyncio
    async def test_chain_end_checkpoint_receives_raw_output_without_otel_stamps(self) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._otel_bridge = MagicMock()
        executor._otel_bridge.span_id_for_run.return_value = "span-abc"
        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )
        executor._intercept_node_output_and_run_checks = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
        captured: list[dict[str, Any]] = []

        async def _checkpoint(node_name: str, node_output: dict[str, Any]) -> None:
            captured.append(node_output)

        executor._handle_graph_interrupt = AsyncMock(return_value=("awaiting_human", None, None, None))  # type: ignore[method-assign]
        ctx = _stream_ctx(checkpoint_post_node=_checkpoint)
        ctx.run_trace_id = "trace-xyz"

        outcome = await executor._handle_chain_end_event(
            state=_StreamState(),
            ctx=ctx,
            lg_event={"event": "on_chain_end", "name": "n1", "data": {"output": {"x": 1}}},
        )

        assert outcome == ("awaiting_human", None, None, None)
        assert captured == [{"x": 1}]
        assert "otel_span_id" not in captured[0]
        assert "otel_trace_id" not in captured[0]
        intercepted = executor._intercept_node_output_and_run_checks.await_args.kwargs["output"]
        assert intercepted["otel_span_id"] == "span-abc"
        assert intercepted["otel_trace_id"] == "trace-xyz"

    @pytest.mark.asyncio
    async def test_suspend_commits_completed_node_before_creating_gate(self) -> None:
        executor = PipelineExecutor(MagicMock())
        order: list[str] = []

        async def _checkpoint(node_name: str, node_output: dict[str, Any]) -> None:
            order.append("checkpoint")

        async def _handle_interrupt(*_args: Any, **_kwargs: Any) -> tuple[str, None, None, None]:
            order.append("gate")
            return ("awaiting_human", None, None, None)

        executor._handle_graph_interrupt = _handle_interrupt  # type: ignore[method-assign]
        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )

        outcome = await executor._suspend_post_node_policy_gate_escalation(
            exc,
            _StreamState(),
            _stream_ctx(checkpoint_post_node=_checkpoint),
            node_name="n1",
            node_output={"output": {"x": 1}},
        )

        assert outcome == ("awaiting_human", None, None, None)
        assert order == ["checkpoint", "gate"]

    @pytest.mark.asyncio
    async def test_suspend_without_checkpoint_callback_fails_closed(self) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._handle_graph_interrupt = AsyncMock()  # type: ignore[method-assign]
        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )

        with pytest.raises(RuntimeError, match="checkpoint_post_node"):
            await executor._suspend_post_node_policy_gate_escalation(
                exc,
                _StreamState(),
                _stream_ctx(checkpoint_post_node=None),
                node_name="n1",
                node_output={"output": {"x": 1}},
            )

        executor._handle_graph_interrupt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_suspend_checkpoint_failure_prevents_gate_creation(self) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._handle_graph_interrupt = AsyncMock()  # type: ignore[method-assign]

        async def _failing_checkpoint(node_name: str, node_output: dict[str, Any]) -> None:
            raise RuntimeError("checkpoint unavailable")

        exc = PolicyGateEscalationRequiredError(
            node_id="n1",
            policy_gate_id=str(_GATE_ID),
            check_id=str(_CHECK_ID),
            check_name="esc-check",
            check_result_id="result-1",
            detail="pattern did not match",
        )

        with pytest.raises(RuntimeError, match="checkpoint unavailable"):
            await executor._suspend_post_node_policy_gate_escalation(
                exc,
                _StreamState(),
                _stream_ctx(checkpoint_post_node=_failing_checkpoint),
                node_name="n1",
                node_output={"output": {"x": 1}},
            )

        executor._handle_graph_interrupt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_chain_end_without_checks_returns_none(self) -> None:
        executor = PipelineExecutor(MagicMock())
        outcome = await executor._handle_chain_end_event(
            state=_StreamState(),
            ctx=_stream_ctx(),
            lg_event={"event": "on_chain_end", "name": "not-a-node", "data": {}},
        )
        assert outcome is None

    @pytest.mark.asyncio
    async def test_handle_stream_event_propagates_chain_end_outcome(self) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._handle_chain_end_event = AsyncMock(return_value=("awaiting_human", None, None, None))  # type: ignore[method-assign]

        outcome = await executor._handle_stream_event(
            _StreamState(),
            _stream_ctx(),
            {"event": "on_chain_end", "name": "n1", "data": {"output": {}}},
        )

        assert outcome == ("awaiting_human", None, None, None)

    @pytest.mark.asyncio
    async def test_normal_chain_end_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._intercept_node_output_and_run_checks = AsyncMock(return_value={"output": {}})  # type: ignore[method-assign]
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_chain_end_output", MagicMock(return_value={"output": {}}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_node_markers", MagicMock(return_value=(None, None, False)))
        record_connector = MagicMock()
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_connector_failure", record_connector)

        outcome = await executor._handle_chain_end_event(
            state=_StreamState(),
            ctx=_stream_ctx(),
            lg_event={"event": "on_chain_end", "name": "n1", "data": {"output": {}}},
        )

        assert outcome is None
        record_connector.assert_called_once()

    @pytest.mark.asyncio
    async def test_chain_end_with_no_captured_output_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = PipelineExecutor(MagicMock())
        monkeypatch.setattr("farna.core.pipeline_engine.executor._record_chain_end_output", MagicMock(return_value=None))

        outcome = await executor._handle_chain_end_event(
            state=_StreamState(),
            ctx=_stream_ctx(),
            lg_event={"event": "on_chain_end", "name": "n1", "data": {}},
        )

        assert outcome is None

    @pytest.mark.asyncio
    async def test_handle_stream_event_with_normal_chain_end_continues(self) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._handle_chain_end_event = AsyncMock(return_value=None)  # type: ignore[method-assign]

        outcome = await executor._handle_stream_event(
            _StreamState(),
            _stream_ctx(),
            {"event": "on_chain_end", "name": "n1", "data": {"output": {}}},
        )

        assert outcome is None


# ---------------------------------------------------------------------------
# Post-node resume resolver
# ---------------------------------------------------------------------------


class _SessionResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _LookupSession:
    def __init__(self, value: object = None, error: BaseException | None = None) -> None:
        self._value = value
        self._error = error

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, _stmt: object) -> _SessionResult:
        if self._error is not None:
            raise self._error
        return _SessionResult(self._value)

    def begin(self) -> _LookupSession:
        return self


def _lookup_factory(value: object = None, error: BaseException | None = None):
    @asynccontextmanager
    async def _factory():
        yield _LookupSession(value, error)

    return _factory


class TestResolvePostNodeEscalation:
    @pytest.fixture(autouse=True)
    def _patch_claims_rls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(escalation_claims, "set_rls_org", AsyncMock())
        monkeypatch.setattr(escalation_claims, "set_rls_execution_context", AsyncMock())

    @pytest.mark.asyncio
    async def test_non_escalation_resume_is_a_noop(self) -> None:
        terminal, state_update = await resolve_post_node_policy_gate_escalation(
            _lookup_factory(),
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            resume_data={"action": "approved", "review_id": "hitl_review_a_b"},
        )

        assert terminal is None
        assert state_update == {}

    @pytest.mark.asyncio
    async def test_non_dict_resume_is_a_noop(self) -> None:
        terminal, state_update = await resolve_post_node_policy_gate_escalation(
            _lookup_factory(),
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            resume_data=None,
        )
        assert terminal is None
        assert state_update == {}

    @pytest.mark.asyncio
    async def test_unknown_action_fails_closed(self) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        terminal, state_update = await resolve_post_node_policy_gate_escalation(
            _lookup_factory(),
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            resume_data={"action": "manual_output", "review_id": review_id},
        )

        assert terminal is not None
        assert terminal[0] == "check_failed"
        assert terminal[1] == "check.blocked"
        assert state_update == {}

    @pytest.mark.asyncio
    async def test_lookup_failure_fails_closed(self) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        terminal, _ = await resolve_post_node_policy_gate_escalation(
            _lookup_factory(error=RuntimeError("db down")),
            run_id=_RUN_ID,
            org_id=_ORG_ID,
            resume_data={"action": "approved", "review_id": review_id},
        )

        assert terminal is not None
        assert terminal[1] == "check.blocked"
        assert "missing or malformed" in terminal[2]

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self) -> None:
        import asyncio

        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        with pytest.raises(asyncio.CancelledError):
            await resolve_post_node_policy_gate_escalation(
                _lookup_factory(error=asyncio.CancelledError()),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": review_id},
            )

    @pytest.mark.asyncio
    async def test_missing_or_malformed_record_fails_closed(self) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        with patch("farna.core.pipeline_engine.executor.set_rls_org", AsyncMock()), patch("farna.core.pipeline_engine.executor.set_rls_execution_context", AsyncMock()):
            for gate_config in (None, {}, {POLICY_GATE_ESCALATION_CONFIG_KEY: {"bad": 1}}):
                terminal, _ = await resolve_post_node_policy_gate_escalation(
                    _lookup_factory(gate_config),
                    run_id=_RUN_ID,
                    org_id=_ORG_ID,
                    resume_data={"action": "approved", "review_id": review_id},
                )
                assert terminal is not None
                assert terminal[1] == "check.blocked"
                assert "missing or malformed" in terminal[2]

    @pytest.mark.asyncio
    async def test_review_id_mismatch_fails_closed(self) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        escalation = _escalation(review_id=make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE), stage=ESCALATION_STAGE_POST_NODE)
        with patch("farna.core.pipeline_engine.executor.set_rls_org", AsyncMock()), patch("farna.core.pipeline_engine.executor.set_rls_execution_context", AsyncMock()):
            terminal, _ = await resolve_post_node_policy_gate_escalation(
                _lookup_factory({POLICY_GATE_ESCALATION_CONFIG_KEY: escalation.to_payload()}),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": review_id},
            )

        assert terminal is not None
        assert "missing or malformed" in terminal[2]

    @pytest.mark.asyncio
    async def test_approved_returns_exemption_state_update(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        escalation = _escalation(review_id=review_id, stage=ESCALATION_STAGE_POST_NODE)
        record = AsyncMock()
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.hitl.record_policy_gate_escalation_resolution", record)
        with patch("farna.core.pipeline_engine.executor.set_rls_org", AsyncMock()), patch("farna.core.pipeline_engine.executor.set_rls_execution_context", AsyncMock()):
            terminal, state_update = await resolve_post_node_policy_gate_escalation(
                _lookup_factory({POLICY_GATE_ESCALATION_CONFIG_KEY: escalation.to_payload()}),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": review_id},
            )

        assert terminal is None
        exemptions = state_update[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY]
        assert exemptions[0]["review_id"] == review_id
        assert exemptions[0]["honesty_boundary"]
        record.assert_awaited_once()
        assert record.await_args.kwargs["approved"] is True

    @pytest.mark.asyncio
    async def test_rejected_terminalises_and_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        review_id = make_policy_gate_escalation_review_id("n1", ESCALATION_STAGE_POST_NODE)
        escalation = _escalation(review_id=review_id, stage=ESCALATION_STAGE_POST_NODE)
        record = AsyncMock()
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.hitl.record_policy_gate_escalation_resolution", record)
        with patch("farna.core.pipeline_engine.executor.set_rls_org", AsyncMock()), patch("farna.core.pipeline_engine.executor.set_rls_execution_context", AsyncMock()):
            terminal, state_update = await resolve_post_node_policy_gate_escalation(
                _lookup_factory({POLICY_GATE_ESCALATION_CONFIG_KEY: escalation.to_payload()}),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                resume_data={"action": "rejected", "review_id": review_id},
            )

        assert terminal is not None
        assert terminal[0] == "check_failed"
        assert terminal[1] == "check.blocked"
        assert "rejected by the human reviewer" in terminal[2]
        assert state_update == {}
        assert record.await_args.kwargs["approved"] is False


# ---------------------------------------------------------------------------
# Claim gate-config stamp
# ---------------------------------------------------------------------------


class TestGateConfigEscalationStamp:
    @pytest.mark.asyncio
    async def test_policy_gate_escalation_is_stamped_into_gate_config(self) -> None:
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        escalation = _escalation(stage=ESCALATION_STAGE_POST_NODE)
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value="Pipeline")),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value={"human_only": True})),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id=escalation.review_id,
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=escalation.to_payload(),
            )

        gate_config = mgr.create_gate.await_args.kwargs["gate_config_json"]
        assert gate_config["human_only"] is True
        assert gate_config[POLICY_GATE_ESCALATION_CONFIG_KEY] == escalation.to_payload()

    @pytest.mark.asyncio
    async def test_policy_gate_escalation_stamps_when_config_is_none(self) -> None:
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        escalation = _escalation(stage=ESCALATION_STAGE_POST_NODE)
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id=escalation.review_id,
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=escalation.to_payload(),
            )

        assert mgr.create_gate.await_args.kwargs["gate_config_json"] == {
            "human_only": True,
            POLICY_GATE_ESCALATION_CONFIG_KEY: escalation.to_payload(),
        }

    @pytest.mark.asyncio
    async def test_guardrail_escalation_stamps_human_only_and_guardrail_context(self) -> None:
        """FAR-1694 D7: a fired guardrail escalation carries an explicit
        ``human_only: True`` stamp plus the pending guardrail escalation context
        on the claim so resume can read it durably."""
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        escalation = {"tool": "git push", "guardrail": "g"}
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id="guardrail_escalation_n1_x",
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=escalation,
            )

        assert mgr.create_gate.await_args.kwargs["gate_config_json"] == {
            "human_only": True,
            GUARDRAIL_ESCALATION_CONFIG_KEY: escalation,
        }

    @pytest.mark.asyncio
    async def test_guardrail_kind_stamps_guardrail_context_without_prefix(self) -> None:
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        escalation = {"kind": GUARDRAIL_ESCALATION_KIND, "tool": "git push", "guardrail": "g"}
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id="hitl_review_a_b",
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=escalation,
            )

        assert mgr.create_gate.await_args.kwargs["gate_config_json"] == {
            "human_only": True,
            GUARDRAIL_ESCALATION_CONFIG_KEY: escalation,
        }

    @pytest.mark.asyncio
    async def test_guardrail_escalation_review_id_stamps_human_only_without_payload(self) -> None:
        """Prefix detection is the reliable fallback: even if the interrupt
        escalation dict is absent, a guardrail escalation review id still
        receives the ``human_only: True`` stamp."""
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id="guardrail_escalation_n1_x",
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=None,
            )

        assert mgr.create_gate.await_args.kwargs["gate_config_json"] == {"human_only": True}

    @pytest.mark.asyncio
    async def test_escalation_stamp_fills_missing_human_only_and_preserves_explicit(self) -> None:
        """An escalation config that lacks ``human_only`` gains the default
        True; an explicitly supplied value is preserved (only absent/None is
        defaulted)."""
        escalation = _escalation(stage=ESCALATION_STAGE_POST_NODE)
        for base_config, expected_human_only in (({"label": "Esc"}, True), ({"human_only": False}, False)):
            executor = PipelineExecutor(MagicMock())
            mgr = MagicMock()
            mgr.create_gate = AsyncMock()
            with (
                patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
                patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
                patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=base_config)),
                patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
            ):
                await executor._create_interrupt_gate_row(
                    MagicMock(),
                    mgr,
                    org_id=_ORG_ID,
                    run_id=_RUN_ID,
                    review_id=escalation.review_id,
                    pipeline_id=uuid.uuid4(),
                    required_team_id=None,
                    completed_node_outputs=None,
                    condition_result=None,
                    subject=None,
                    subject_parent=None,
                    subject_leaf_key=None,
                    frozen_gated_check_modes=None,
                    escalation=escalation.to_payload(),
                )

            stamped = mgr.create_gate.await_args.kwargs["gate_config_json"]
            assert stamped["human_only"] is expected_human_only
            assert stamped[POLICY_GATE_ESCALATION_CONFIG_KEY] == escalation.to_payload()

    @pytest.mark.asyncio
    async def test_non_escalation_gate_config_is_left_unchanged(self) -> None:
        executor = PipelineExecutor(MagicMock())
        mgr = MagicMock()
        mgr.create_gate = AsyncMock()
        base_config = {"human_only": False, "label": "Sign-off"}
        with (
            patch.object(executor, "_create_interrupt_gate_resolve_pipeline_name", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_capture_context", AsyncMock(return_value=None)),
            patch.object(executor, "_create_interrupt_gate_resolve_config", AsyncMock(return_value=base_config)),
            patch.object(executor, "_create_interrupt_gate_resolve_window", AsyncMock(return_value=None)),
        ):
            await executor._create_interrupt_gate_row(
                MagicMock(),
                mgr,
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id="hitl_review_a_b",
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                completed_node_outputs=None,
                condition_result=None,
                subject=None,
                subject_parent=None,
                subject_leaf_key=None,
                frozen_gated_check_modes=None,
                escalation=None,
            )

        assert mgr.create_gate.await_args.kwargs["gate_config_json"] == base_config

    @pytest.mark.asyncio
    async def test_escalation_interrupt_creates_claim_row_with_human_only_stamp(self) -> None:
        """The executor's interrupt-gate creation (``_create_interrupt_gate``
        -> ``create_gate``) creates the escalation's claim row carrying the
        human_only stamp, so the shared resolver/claim-exists checks find it."""
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _factory():
            yield MagicMock()

        hitl_manager = MagicMock()
        hitl_manager.create_gate = AsyncMock()
        escalation = _escalation(stage=ESCALATION_STAGE_POST_NODE)
        executor = PipelineExecutor(MagicMock())
        executor._session_factory = _factory  # type: ignore[assignment]
        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.evaluate_gate_coalescing", new=AsyncMock(return_value="fresh")),
            patch("farna.core.pipeline_engine.executor.get_pipeline", new=AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.executor.build_hitl_review_context", new=AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.executor.resolve_hitl_review_config", new=AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.executor.resolve_review_window_for_gate", new=AsyncMock(return_value=3600)),
            patch("farna.core.pipeline_engine.executor.HITLManager", return_value=hitl_manager),
        ):
            await executor._create_interrupt_gate(
                org_id=_ORG_ID,
                run_id=_RUN_ID,
                review_id=escalation.review_id,
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
                escalation=escalation.to_payload(),
            )

        hitl_manager.create_gate.assert_awaited_once()
        kwargs = hitl_manager.create_gate.await_args.kwargs
        assert kwargs["review_id"] == escalation.review_id
        assert kwargs["gate_config_json"]["human_only"] is True
        assert kwargs["gate_config_json"][POLICY_GATE_ESCALATION_CONFIG_KEY] == escalation.to_payload()


# ---------------------------------------------------------------------------
# Resume entry path
# ---------------------------------------------------------------------------


def _checkpointer_scope_mock() -> MagicMock:
    scope = MagicMock()
    scope.__aenter__ = AsyncMock(return_value=scope)
    scope.__aexit__ = AsyncMock(return_value=False)
    return scope


class TestResumeStreamPostNodeEscalation:
    @pytest.mark.asyncio
    async def test_rejected_post_node_escalation_returns_terminal_before_streaming(self, monkeypatch: pytest.MonkeyPatch) -> None:
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock()  # type: ignore[method-assign]
        resolve = AsyncMock(return_value=(("check_failed", "check.blocked", "rejected"), {}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)

        status, code, detail, usage = await executor._resume_stream_and_handle_errors(
            compiled=MagicMock(),
            config={},
            node_ids=set(),
            broker=MagicMock(),
            run_id=_RUN_ID,
            pipeline_id=uuid.uuid4(),
            org_id=_ORG_ID,
            resume_data={"action": "rejected", "review_id": "policy_gate_escalation_post_n1_x"},
            completed_node_outputs={},
            guard=MagicMock(),
            node_token_budgets={},
            check_definitions_by_node={},
            node_type_map={},
        )

        assert (status, code, detail, usage) == ("check_failed", "check.blocked", "rejected", None)
        executor._stream_graph.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_approved_post_node_escalation_merges_state_update(self, monkeypatch: pytest.MonkeyPatch) -> None:
        compiled = MagicMock()
        compiled.aupdate_state = AsyncMock()
        exemption = {"review_id": "r1", "run_id": str(_RUN_ID)}
        compiled.aget_state = AsyncMock(return_value=SimpleNamespace(values={POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [exemption]}))
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock(return_value=("complete", None, None, None))  # type: ignore[method-assign]
        resolve = AsyncMock(return_value=(None, {POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [exemption]}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)
        settings_mock = MagicMock()
        settings_mock.fernet_key = "test-fernet-key-not-for-production="
        with (
            patch("farna.core.pipeline_engine.executor._checkpointer_scope", return_value=_checkpointer_scope_mock()),
            patch("farna.settings.get_settings", return_value=settings_mock),
        ):
            status, code, detail, usage = await executor._resume_stream_and_handle_errors(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=_RUN_ID,
                pipeline_id=uuid.uuid4(),
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": "policy_gate_escalation_post_n1_x"},
                completed_node_outputs={},
                guard=MagicMock(),
                node_token_budgets={},
                check_definitions_by_node={},
                node_type_map={},
            )

        assert (status, code, detail, usage) == ("complete", None, None, None)
        state_arg = compiled.aupdate_state.await_args.args[1]
        assert state_arg[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY] == [exemption]
        assert executor._policy_gate_escalation_exemptions == [exemption]

    @pytest.mark.asyncio
    async def test_sequential_post_node_approvals_keep_merged_checkpoint_exemptions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first = {"review_id": "policy_gate_escalation_post_n1_first", "run_id": str(_RUN_ID), "node_id": "n1"}
        second = {"review_id": "policy_gate_escalation_post_n2_second", "run_id": str(_RUN_ID), "node_id": "n2"}
        compiled = MagicMock()
        compiled.aupdate_state = AsyncMock()
        compiled.aget_state = AsyncMock(return_value=SimpleNamespace(values={POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [first, second]}))
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock(return_value=("complete", None, None, None))  # type: ignore[method-assign]
        executor._policy_gate_escalation_exemptions = [first]
        resolve = AsyncMock(return_value=(None, {POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [second]}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)
        settings_mock = MagicMock()
        settings_mock.fernet_key = "test-fernet-key-not-for-production="
        with (
            patch("farna.core.pipeline_engine.executor._checkpointer_scope", return_value=_checkpointer_scope_mock()),
            patch("farna.settings.get_settings", return_value=settings_mock),
        ):
            status, _code, _detail, _usage = await executor._resume_stream_and_handle_errors(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=_RUN_ID,
                pipeline_id=uuid.uuid4(),
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": "policy_gate_escalation_post_n2_second"},
                completed_node_outputs={},
                guard=MagicMock(),
                node_token_budgets={},
                check_definitions_by_node={},
                node_type_map={},
            )

        assert status == "complete"
        state_arg = compiled.aupdate_state.await_args.args[1]
        assert state_arg[POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY] == [second]
        assert executor._policy_gate_escalation_exemptions == [first, second]

    @pytest.mark.asyncio
    async def test_normal_resume_preserves_existing_exemptions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        existing = [{"review_id": "prior-review", "run_id": str(_RUN_ID)}]
        compiled = MagicMock()
        compiled.aupdate_state = AsyncMock()
        compiled.aget_state = AsyncMock(return_value=SimpleNamespace(values={POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: existing}))
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock(return_value=("complete", None, None, None))  # type: ignore[method-assign]
        executor._policy_gate_escalation_exemptions = [{"stale": True}]
        resolve = AsyncMock(return_value=(None, {}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)
        settings_mock = MagicMock()
        settings_mock.fernet_key = "test-fernet-key-not-for-production="
        with (
            patch("farna.core.pipeline_engine.executor._checkpointer_scope", return_value=_checkpointer_scope_mock()),
            patch("farna.settings.get_settings", return_value=settings_mock),
        ):
            status, _code, _detail, _usage = await executor._resume_stream_and_handle_errors(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=_RUN_ID,
                pipeline_id=uuid.uuid4(),
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": "hitl_review_a_b"},
                completed_node_outputs={},
                guard=MagicMock(),
                node_token_budgets={},
                check_definitions_by_node={},
                node_type_map={},
            )

        assert status == "complete"
        assert executor._policy_gate_escalation_exemptions == existing
        state_arg = compiled.aupdate_state.await_args.args[1]
        assert POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY not in state_arg

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "snapshot",
        [
            SimpleNamespace(values={POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: "not-a-list"}),
            SimpleNamespace(values={"other": []}),
            SimpleNamespace(values=None),
        ],
    )
    async def test_resume_reads_checkpoint_exemptions_fallback_to_empty(self, monkeypatch: pytest.MonkeyPatch, snapshot: Any) -> None:
        compiled = MagicMock()
        compiled.aupdate_state = AsyncMock()
        compiled.aget_state = AsyncMock(return_value=snapshot)
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock(return_value=("complete", None, None, None))  # type: ignore[method-assign]
        executor._policy_gate_escalation_exemptions = [{"stale": True}]
        resolve = AsyncMock(return_value=(None, {}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)
        settings_mock = MagicMock()
        settings_mock.fernet_key = "test-fernet-key-not-for-production="
        with (
            patch("farna.core.pipeline_engine.executor._checkpointer_scope", return_value=_checkpointer_scope_mock()),
            patch("farna.settings.get_settings", return_value=settings_mock),
        ):
            status, _code, _detail, _usage = await executor._resume_stream_and_handle_errors(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=_RUN_ID,
                pipeline_id=uuid.uuid4(),
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": "hitl_review_a_b"},
                completed_node_outputs={},
                guard=MagicMock(),
                node_token_budgets={},
                check_definitions_by_node={},
                node_type_map={},
            )

        assert status == "complete"
        assert not executor._policy_gate_escalation_exemptions

    @pytest.mark.asyncio
    async def test_resume_tolerates_synchronous_snapshot_reader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        existing = [{"review_id": "prior-review", "run_id": str(_RUN_ID)}]
        compiled = MagicMock()
        compiled.aupdate_state = AsyncMock()
        compiled.aget_state = MagicMock(return_value=SimpleNamespace(values={POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: existing}))
        executor = PipelineExecutor(MagicMock())
        executor._checkpointer_conn_string = "sqlite:///test.db"
        executor._stream_graph = AsyncMock(return_value=("complete", None, None, None))  # type: ignore[method-assign]
        resolve = AsyncMock(return_value=(None, {}))
        monkeypatch.setattr("farna.core.pipeline_engine.executor_parts.run_execute.resolve_post_node_policy_gate_escalation", resolve)
        settings_mock = MagicMock()
        settings_mock.fernet_key = "test-fernet-key-not-for-production="
        with (
            patch("farna.core.pipeline_engine.executor._checkpointer_scope", return_value=_checkpointer_scope_mock()),
            patch("farna.settings.get_settings", return_value=settings_mock),
        ):
            status, _code, _detail, _usage = await executor._resume_stream_and_handle_errors(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=_RUN_ID,
                pipeline_id=uuid.uuid4(),
                org_id=_ORG_ID,
                resume_data={"action": "approved", "review_id": "hitl_review_a_b"},
                completed_node_outputs={},
                guard=MagicMock(),
                node_token_budgets={},
                check_definitions_by_node={},
                node_type_map={},
            )

        assert status == "complete"
        assert executor._policy_gate_escalation_exemptions == existing


# ---------------------------------------------------------------------------
# Shared durable claim lookup
# ---------------------------------------------------------------------------


class TestLoadEscalationGateConfig:
    @pytest.mark.asyncio
    async def test_returns_claim_gate_config_dict(self) -> None:
        config = {POLICY_GATE_ESCALATION_CONFIG_KEY: {"review_id": "r1"}}
        with (
            patch.object(escalation_claims, "set_rls_org", AsyncMock()),
            patch.object(escalation_claims, "set_rls_execution_context", AsyncMock()),
        ):
            loaded = await escalation_claims.load_escalation_gate_config(
                _lookup_factory(config),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                review_id="r1",
            )
        assert loaded == config

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "factory",
        [
            None,
            _lookup_factory(None),
            _lookup_factory("not-a-dict"),
            _lookup_factory(error=RuntimeError("db down")),
        ],
    )
    async def test_missing_or_failed_lookup_returns_none(self, factory: Any) -> None:
        with (
            patch.object(escalation_claims, "set_rls_org", AsyncMock()),
            patch.object(escalation_claims, "set_rls_execution_context", AsyncMock()),
        ):
            loaded = await escalation_claims.load_escalation_gate_config(
                factory,
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                review_id="r1",
            )
        assert loaded is None

    @pytest.mark.asyncio
    async def test_missing_context_args_return_none(self) -> None:
        assert await escalation_claims.load_escalation_gate_config(_lookup_factory({"x": 1}), run_id=None, org_id=_ORG_ID, review_id="r1") is None
        assert await escalation_claims.load_escalation_gate_config(_lookup_factory({"x": 1}), run_id=_RUN_ID, org_id=None, review_id="r1") is None
        assert await escalation_claims.load_escalation_gate_config(_lookup_factory({"x": 1}), run_id=_RUN_ID, org_id=_ORG_ID, review_id="") is None

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self) -> None:
        import asyncio

        with (
            patch.object(escalation_claims, "set_rls_org", AsyncMock()),
            patch.object(escalation_claims, "set_rls_execution_context", AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await escalation_claims.load_escalation_gate_config(
                _lookup_factory(error=asyncio.CancelledError()),
                run_id=_RUN_ID,
                org_id=_ORG_ID,
                review_id="r1",
            )
