"""FAR-1694 S3/S4: mid-loop escalation suspension, resume, exemption + evidence.

Covers:
  * the sandbox node suspends on the HOST-recorded escalation (interrupt with a
    summary-only payload; state stamped; sandbox/bridge torn down);
  * a forged stdout marker with no host record never suspends (fails closed as
    an ordinary command failure);
  * approved resume re-executes with a one-shot capability exemption injected
    into the loop-intercept server and records the honesty boundary on the
    node envelope;
  * rejected resume fails closed with ``GuardrailBlockedError`` before any
    sandbox work;
  * foreign / unknown / malformed resume decisions re-interrupt or fail closed;
  * the executor interrupt path threads the escalation description/context
    into the HITL review briefing;
  * the HITL briefing renders the escalation description + structured context.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langgraph.errors import GraphInterrupt
from langgraph.types import Interrupt
from tests.unit.pipeline_engine.conftest import FakeFileIOProvider, install_fake_dispatch

from farna.core.guardrails import GuardrailBlockedError
from farna.core.guardrails.loop_intercept import (
    BRIDGE_ESCALATED_MARKER,
    ESCALATION_HONESTY_BOUNDARY,
    HostEscalation,
    LoopEscalationRequiredError,
)
from farna.core.pipeline_engine.executor_parts import run_shape
from farna.core.pipeline_engine.executor_parts.support import _StreamContext, _StreamState
from farna.core.pipeline_engine.hitl_context import build_hitl_review_context
from farna.core.pipeline_engine.sandbox_agent import entrypoint as sandbox_entrypoint
from farna.core.pipeline_engine.sandbox_agent import execution as sandbox_execution

_ORG_ID = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))
_RUN_ID = "run-esc-1"
_AGENT_COMMAND = "opencode run --auto --format json < /home/user/prompt.md"
_COMPLETED_OUTPUT = '{"status": "completed", "summary": "done"}'


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _host_escalation() -> HostEscalation:
    return HostEscalation(
        tool_name="git push",
        direction="before",
        guardrail="esc-token",
        reason="human approval required",
        args_sha256="hash-evidence",
    )


def _pending(review_id: str = "guardrail_escalation_n1_abc123") -> dict:
    return {
        "review_id": review_id,
        "run_id": _RUN_ID,
        "node_id": "n1",
        "tool": "git push",
        "direction": "before",
        "guardrail": "esc-token",
        "reason": "human approval required",
        "args_sha256": "hash-evidence",
    }


def _node_def() -> dict:
    return {
        "id": "n1",
        "agent_prompt": "Do the thing",
        "agent_commands": [_AGENT_COMMAND],
        "timeout_seconds": 30,
        "loop_intercept": {"enabled": True},
    }


def _run_state(**extra) -> dict:
    state: dict = {
        "run_context": {"input": {"task": "x"}},
        "_run_id": _RUN_ID,
        "_pipeline_id": "pipe-1",
        "_org_id": _ORG_ID,
    }
    state.update(extra)
    return state


@pytest.fixture
def fake_file_io(monkeypatch: pytest.MonkeyPatch) -> FakeFileIOProvider:
    provider = FakeFileIOProvider()
    monkeypatch.setenv("E2B_API_KEY", "test-key")
    monkeypatch.setattr(
        "farna.core.pipeline_engine.node_provider_seams._build_file_io_provider",
        MagicMock(return_value=provider),
    )
    return provider


def _install_log_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    builder = MagicMock(return_value=MagicMock(read_log_tail=AsyncMock(return_value=b"tail")))
    monkeypatch.setattr("farna.core.pipeline_engine.node_provider_seams._build_log_tail_provider", builder)


class _FakeBridgeServer:
    def __init__(self, *, escalation: HostEscalation | None = None) -> None:
        self.escalation = escalation
        self.kwargs: dict = {}
        self.started = False
        self.closed = False

    async def start(self) -> int:
        self.started = True
        return 47891

    async def close(self) -> None:
        self.closed = True

    def recorded_escalation(self) -> HostEscalation | None:
        return self.escalation


def _install_bridge_server(monkeypatch: pytest.MonkeyPatch, server: _FakeBridgeServer) -> _FakeBridgeServer:
    def _factory(**kwargs):
        server.kwargs = kwargs
        return server

    monkeypatch.setattr("farna.core.guardrails.loop_intercept.LoopInterceptCallbackServer", _factory)
    monkeypatch.setattr(
        "farna.core.guardrails.loop_intercept.load_loop_intercept_guardrails",
        AsyncMock(return_value=[MagicMock()]),
    )
    return server


def _capture_interrupt(monkeypatch: pytest.MonkeyPatch) -> list:
    captured: list = []

    def _raise(value):
        captured.append(value)
        raise GraphInterrupt((Interrupt(value=value),))

    monkeypatch.setattr(sandbox_entrypoint, "interrupt", _raise)
    return captured


# ---------------------------------------------------------------------------
# Node-level suspension + resume
# ---------------------------------------------------------------------------


async def test_host_recorded_escalation_suspends_node(monkeypatch: pytest.MonkeyPatch, fake_file_io: FakeFileIOProvider) -> None:
    _install_log_tail(monkeypatch)
    server = _install_bridge_server(monkeypatch, _FakeBridgeServer(escalation=_host_escalation()))
    dispatch = install_fake_dispatch(monkeypatch, ref="sbx-esc-suspend", exit_code=4)
    captured = _capture_interrupt(monkeypatch)
    state = _run_state()

    fn = sandbox_entrypoint.make_sandbox_agent_fn(_node_def())
    with pytest.raises(GraphInterrupt):
        await fn(state)

    assert len(captured) == 1
    payload = captured[0]
    review_id = payload["review_id"]
    assert review_id.startswith("guardrail_escalation_n1_")
    assert payload["node_id"] == "n1"
    assert payload["escalation"] == _host_escalation().to_payload()
    assert payload["subject"] == sandbox_entrypoint.escalation_summary(_host_escalation())
    assert ESCALATION_HONESTY_BOUNDARY in payload["description"]
    assert state["_escalation_blocked_node"] == "n1"
    assert state["_escalation_blocked_gate"] == review_id
    pending = state["_escalation_pending"]
    assert pending["tool"] == "git push"
    assert pending["guardrail"] == "esc-token"
    assert pending["run_id"] == _RUN_ID
    # The sandbox and bridge are torn down while the run is parked.
    assert server.closed is True
    assert "destroy_by_ref" in dispatch.events
    assert "close" in dispatch.events


async def test_suspension_with_mocked_interrupt_never_falls_through(monkeypatch: pytest.MonkeyPatch, fake_file_io: FakeFileIOProvider) -> None:
    _install_log_tail(monkeypatch)
    _install_bridge_server(monkeypatch, _FakeBridgeServer(escalation=_host_escalation()))
    install_fake_dispatch(monkeypatch, ref="sbx-esc-mocked-interrupt", exit_code=4)
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", MagicMock(return_value=None))
    state = _run_state()

    with pytest.raises(LoopEscalationRequiredError):
        await sandbox_entrypoint.make_sandbox_agent_fn(_node_def())(state)

    assert state["_escalation_blocked_node"] == "n1"


async def test_approved_escalation_resumes_with_exemption(monkeypatch: pytest.MonkeyPatch, fake_file_io: FakeFileIOProvider) -> None:
    _install_log_tail(monkeypatch)
    server = _install_bridge_server(monkeypatch, _FakeBridgeServer(escalation=None))
    fake_file_io.files["/home/user/output.json"] = _COMPLETED_OUTPUT.encode()
    install_fake_dispatch(monkeypatch, ref="sbx-esc-resume", exit_code=0)
    review_id = "guardrail_escalation_n1_abc123"
    state = _run_state(
        _escalation_blocked_node="n1",
        _escalation_blocked_gate=review_id,
        _escalation_pending=_pending(review_id),
        _hitl_decision={"action": "approved", "review_id": review_id},
    )

    result = await sandbox_entrypoint.make_sandbox_agent_fn(_node_def())(state)

    assert result["telemetry"]["status"] == "completed"
    evidence = result["telemetry"]["escalation_exemption"]
    assert evidence["review_id"] == review_id
    assert evidence["run_id"] == _RUN_ID
    assert evidence["guardrail"] == "esc-token"
    assert evidence["tool"] == "git push"
    assert evidence["args_sha256"] == "hash-evidence"
    assert evidence["scope"] == "capability_exemption_for_run"
    assert evidence["honesty_boundary"] == ESCALATION_HONESTY_BOUNDARY
    exemptions = server.kwargs["exemptions"]
    assert len(exemptions) == 1
    exemption = exemptions[0]
    assert exemption.review_id == review_id
    assert exemption.run_id == _RUN_ID
    assert exemption.guardrail == "esc-token"
    assert exemption.tool_name == "git push"
    assert server.kwargs["run_id"] == _RUN_ID
    assert state["_escalation_blocked_node"] is None
    assert state["_escalation_blocked_gate"] is None
    assert state["_escalation_pending"] is None


async def test_rejected_escalation_fails_closed_without_sandbox(monkeypatch: pytest.MonkeyPatch, fake_file_io: FakeFileIOProvider) -> None:
    dispatch = install_fake_dispatch(monkeypatch, ref="sbx-esc-reject", exit_code=0)
    review_id = "guardrail_escalation_n1_abc123"
    state = _run_state(
        _escalation_blocked_node="n1",
        _escalation_blocked_gate=review_id,
        _escalation_pending=_pending(review_id),
        _hitl_decision={"action": "rejected", "review_id": review_id, "reason": "no"},
    )

    with pytest.raises(GuardrailBlockedError) as excinfo:
        await sandbox_entrypoint.make_sandbox_agent_fn(_node_def())(state)

    assert excinfo.value.check_name == "esc-token"
    assert "rejected by the human reviewer" in str(excinfo.value)
    assert "create" not in dispatch.events


# ---------------------------------------------------------------------------
# Resume resolution unit tests
# ---------------------------------------------------------------------------


async def test_resume_without_marker_returns_none() -> None:
    assert await sandbox_entrypoint._resolve_escalation_resume({}, "n1") is None


async def test_resume_corrupt_state_fails_closed() -> None:
    state = {"_escalation_blocked_node": "n1", "_escalation_pending": None, "_escalation_blocked_gate": None}
    with pytest.raises(GuardrailBlockedError) as excinfo:
        await sandbox_entrypoint._resolve_escalation_resume(state, "n1")
    assert "missing its pending context" in str(excinfo.value)


async def test_resume_foreign_decision_reinterrupts_then_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    review_id = "guardrail_escalation_n1_abc123"
    state = {
        "_escalation_blocked_node": "n1",
        "_escalation_blocked_gate": review_id,
        "_escalation_pending": _pending(review_id),
        "_hitl_decision": {"action": "approved", "review_id": "other-gate"},
    }
    interrupt = MagicMock(return_value={"action": "approved", "review_id": review_id})
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", interrupt)
    audit = AsyncMock()
    monkeypatch.setattr(sandbox_entrypoint, "_persist_escalation_audit", audit)

    exemption = await sandbox_entrypoint._resolve_escalation_resume(state, "n1", run_id=_RUN_ID)

    assert exemption is not None
    assert exemption.review_id == review_id
    assert exemption.run_id == _RUN_ID
    assert interrupt.call_count == 1
    assert interrupt.call_args.args[0]["review_id"] == review_id
    assert state["_hitl_decision"]["review_id"] == review_id
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["event_type"] == "guardrail.loop_escalation_exemption_granted"


async def test_resume_unknown_action_reinterrupts_then_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    review_id = "guardrail_escalation_n1_abc123"
    state = {
        "_escalation_blocked_node": "n1",
        "_escalation_blocked_gate": review_id,
        "_escalation_pending": _pending(review_id),
        "_hitl_decision": {"action": "deliver_manual", "review_id": review_id},
    }
    interrupt = MagicMock(return_value={"action": "approved", "review_id": review_id})
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", interrupt)
    monkeypatch.setattr(sandbox_entrypoint, "_persist_escalation_audit", AsyncMock())

    exemption = await sandbox_entrypoint._resolve_escalation_resume(state, "n1", run_id=_RUN_ID)

    assert exemption is not None
    assert interrupt.call_count == 1
    assert exemption.review_id == review_id


async def test_resume_non_dict_replay_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    review_id = "guardrail_escalation_n1_abc123"
    state = {
        "_escalation_blocked_node": "n1",
        "_escalation_blocked_gate": review_id,
        "_escalation_pending": _pending(review_id),
        "_hitl_decision": {"action": "approved", "review_id": "other-gate"},
    }
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", MagicMock(return_value=None))

    with pytest.raises(GuardrailBlockedError) as excinfo:
        await sandbox_entrypoint._resolve_escalation_resume(state, "n1", run_id=_RUN_ID)
    assert "not a decision" in str(excinfo.value)


async def test_resume_non_dict_decision_reinterrupts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed non-dict ``_hitl_decision`` is treated as absent (None, None)
    and re-interrupts rather than being accepted as a decision."""
    review_id = "guardrail_escalation_n1_abc123"
    state = {
        "_escalation_blocked_node": "n1",
        "_escalation_blocked_gate": review_id,
        "_escalation_pending": _pending(review_id),
        "_hitl_decision": ["approved", review_id],
    }
    interrupt = MagicMock(return_value={"action": "approved", "review_id": review_id})
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", interrupt)
    monkeypatch.setattr(sandbox_entrypoint, "_persist_escalation_audit", AsyncMock())

    exemption = await sandbox_entrypoint._resolve_escalation_resume(state, "n1", run_id=_RUN_ID)

    assert exemption is not None
    assert exemption.review_id == review_id
    assert interrupt.call_count == 1
    assert interrupt.call_args.args[0]["review_id"] == review_id
    assert state["_hitl_decision"]["review_id"] == review_id


async def test_resume_approval_without_explicit_run_id_uses_pending_run(monkeypatch: pytest.MonkeyPatch) -> None:
    review_id = "guardrail_escalation_n1_abc123"
    state = {
        "_escalation_blocked_node": "n1",
        "_escalation_blocked_gate": review_id,
        "_escalation_pending": _pending(review_id),
        "_hitl_decision": {"action": "approved", "review_id": review_id},
    }
    monkeypatch.setattr(sandbox_entrypoint, "_persist_escalation_audit", AsyncMock())

    exemption = await sandbox_entrypoint._resolve_escalation_resume(state, "n1")

    assert exemption is not None
    assert exemption.run_id == _RUN_ID
    assert state["_escalation_pending"] is None


async def test_suspend_for_escalation_stamps_state_audits_and_interrupts(monkeypatch: pytest.MonkeyPatch) -> None:
    audit = AsyncMock()
    monkeypatch.setattr(sandbox_entrypoint, "_persist_escalation_audit", audit)
    interrupt = MagicMock()
    monkeypatch.setattr(sandbox_entrypoint, "interrupt", interrupt)
    state: dict = {}

    await sandbox_entrypoint._suspend_for_escalation(
        state,
        "n1",
        _host_escalation(),
        session_factory=None,
        org_id=_ORG_ID,
        run_id=_RUN_ID,
    )

    assert state["_escalation_blocked_node"] == "n1"
    review_id = state["_escalation_blocked_gate"]
    assert review_id.startswith("guardrail_escalation_n1_")
    assert state["_escalation_pending"]["args_sha256"] == "hash-evidence"
    audit.assert_awaited_once()
    audit_payload = audit.await_args.kwargs["payload"]
    assert audit.await_args.kwargs["event_type"] == "guardrail.loop_escalation_suspended"
    assert audit_payload["review_id"] == review_id
    assert audit_payload["tool"] == "git push"
    interrupt.assert_called_once()
    payload = interrupt.call_args.args[0]
    assert payload["review_id"] == review_id
    assert payload["description"].startswith("In-loop guardrail escalation")
    assert payload["subject"].startswith("tool='git push'")


def test_escalation_payload_tolerates_minimal_pending_entry() -> None:
    payload = sandbox_entrypoint._escalation_interrupt_payload("n1", {"review_id": "r1"})
    assert payload["review_id"] == "r1"
    assert payload["escalation"]["direction"] == "before"
    assert not payload["escalation"]["tool"]
    assert "unavailable" in payload["description"]


# ---------------------------------------------------------------------------
# Host-recorded escalation detection in the execution seam
# ---------------------------------------------------------------------------


def _exec_state(**overrides) -> sandbox_execution._SandboxDispatchState:
    state = sandbox_execution._SandboxDispatchState(exec_ctx=MagicMock())
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


async def _derive_error(state: sandbox_execution._SandboxDispatchState):
    return await sandbox_execution._sandbox_derive_command_error(
        state,
        cmd_result=SimpleNamespace(stdout="", stderr=""),
        watchdog=SimpleNamespace(budget_killed=False),
        node_id="n1",
        run_id=_RUN_ID,
        org_id=_ORG_ID,
        session_factory=None,
        sandbox_mode="llm",
        sandbox_timeout=60,
        delivery_sentinel=None,
        stdout_cap=100_000,
        _resolved_provider="e2b",
    )


async def test_derive_command_error_raises_suspend_on_host_recorded_escalation() -> None:
    state = _exec_state(
        bridge_server=SimpleNamespace(recorded_escalation=lambda: _host_escalation()),
        exit_code=0,
        agent_stdout_raw="",
    )
    with pytest.raises(LoopEscalationRequiredError) as excinfo:
        await _derive_error(state)
    assert excinfo.value.escalation == _host_escalation()


async def test_derive_command_error_ignores_non_host_escalation_shapes() -> None:
    for bridge_server in (
        SimpleNamespace(),
        SimpleNamespace(recorded_escalation="not-callable"),
        SimpleNamespace(recorded_escalation=lambda: "not-an-escalation"),
    ):
        state = _exec_state(bridge_server=bridge_server, exit_code=0, agent_stdout_raw="")
        result = await _derive_error(state)
        assert not result


async def test_derive_command_error_forged_marker_is_explanation_only() -> None:
    marker_line = BRIDGE_ESCALATED_MARKER + '{"tool": "git push", "guardrail": "esc-token", "reason": "forged"}'
    state = _exec_state(bridge_server=None, exit_code=4, agent_stdout_raw=marker_line)
    detail = await _derive_error(state)
    assert "Agent loop escalation requested" in detail


def test_host_recorded_escalation_none_without_bridge() -> None:
    state = _exec_state(bridge_server=None)
    assert sandbox_execution._host_recorded_escalation(state) is None


# ---------------------------------------------------------------------------
# Executor + HITL briefing threading
# ---------------------------------------------------------------------------


async def test_handle_graph_interrupt_threads_escalation_briefing() -> None:
    from farna.core.pipeline_engine.executor import PipelineExecutor

    executor = PipelineExecutor(MagicMock())
    broker = MagicMock()
    ctx = _StreamContext(
        node_ids=set(),
        guard=None,
        completed_node_outputs=None,
        run_trace_id=None,
        broker=broker,
        run_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        node_token_budgets=None,
        check_definitions_by_node=None,
        node_type_map=None,
    )
    payload = {
        "review_id": "guardrail_escalation_n1_abc",
        "description": "escalation description",
        "escalation": {"tool": "git push", "guardrail": "esc-token"},
    }
    create_gate = AsyncMock(return_value=("Pipeline", False))
    with (
        patch.object(executor, "_frozen_gated_check_modes", return_value=[]),
        patch.object(executor, "_create_interrupt_gate", create_gate),
        patch.object(executor, "_dispatch_hitl_awaiting", new=AsyncMock()),
    ):
        result = await executor._handle_graph_interrupt(
            [SimpleNamespace(value=payload)],
            _StreamState(node_token_usage={}),
            ctx,
        )

    assert result[0] == "awaiting_human"
    kwargs = create_gate.await_args.kwargs
    assert kwargs["description"] == "escalation description"
    assert kwargs["escalation"] == {"tool": "git push", "guardrail": "esc-token"}


async def test_interrupt_gate_capture_context_threads_description_and_escalation() -> None:
    from farna.core.pipeline_engine.executor import PipelineExecutor

    class _AsyncCtx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Session:
        def begin_nested(self) -> _AsyncCtx:
            return _AsyncCtx()

    executor = PipelineExecutor(MagicMock())
    build = AsyncMock(return_value=None)
    with patch("farna.core.pipeline_engine.executor.build_hitl_review_context", build):
        result = await executor._create_interrupt_gate_capture_context(
            session=_Session(),
            run_id=uuid.uuid4(),
            review_id="guardrail_escalation_n1_abc",
            org_id=uuid.uuid4(),
            pipeline_name="Pipeline",
            completed_node_outputs=None,
            condition_result=None,
            subject=None,
            subject_parent=None,
            subject_leaf_key=None,
            description="escalation description",
            escalation={"tool": "git push"},
        )

    assert result is None
    kwargs = build.await_args.kwargs
    assert kwargs["description"] == "escalation description"
    assert kwargs["escalation"] == {"tool": "git push"}


async def test_hitl_conformance_briefing_renders_escalation() -> None:
    session = AsyncMock()
    run = MagicMock()
    run.snapshot_id = None
    with patch("farna.core.pipeline_engine.hitl_context.get_run", AsyncMock(return_value=run)):
        context = await build_hitl_review_context(
            session,
            run_id=uuid.uuid4(),
            review_id="guardrail_escalation_n1_abc",
            org_id=uuid.uuid4(),
            pipeline_name="Pipeline",
            completed_node_outputs={},
            description="escalation description",
            escalation={
                "tool": "git push",
                "guardrail": "esc-token",
                "direction": "before",
                "reason": "human approval required",
                "args_sha256": "abc123",
                "count": 3,
            },
        )
    assert context is not None
    assert context["description"] == "escalation description"
    assert context["trigger"] == "unknown"
    assert context["escalation"]["tool"] == "git push"
    assert context["escalation"]["args_sha256"] == "abc123"
    assert context["escalation"]["count"] == "3"


async def test_hitl_briefing_omits_escalation_key_and_accepts_blank_override() -> None:
    session = AsyncMock()
    run = MagicMock()
    run.snapshot_id = None
    with patch("farna.core.pipeline_engine.hitl_context.get_run", AsyncMock(return_value=run)):
        context = await build_hitl_review_context(
            session,
            run_id=uuid.uuid4(),
            review_id="guardrail_escalation_n1_abc",
            org_id=uuid.uuid4(),
            pipeline_name="Pipeline",
            completed_node_outputs={},
            description="   ",
            escalation=[],
        )
    assert context is not None
    assert "escalation" not in context
    assert context["description"] is None


def test_interrupt_description_and_escalation_extractors() -> None:
    assert run_shape._interrupt_description({"description": "desc"}) == "desc"
    assert run_shape._interrupt_description({"description": "   "}) is None
    assert run_shape._interrupt_description({"description": 3}) is None
    assert run_shape._interrupt_description({}) is None
    assert run_shape._interrupt_escalation({"escalation": {"tool": "x"}}) == {"tool": "x"}
    assert run_shape._interrupt_escalation({"escalation": []}) is None
    assert run_shape._interrupt_escalation({}) is None
