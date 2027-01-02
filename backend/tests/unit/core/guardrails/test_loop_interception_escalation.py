"""FAR-1694 S3/S4 unit tests: in-loop escalate evaluation + host record.

Covers the loop-interception half of the mid-loop escalation design:
  * a ``before`` escalate guardrail returns an ``escalate`` outcome (refused)
    with a summary-only ``guardrail.loop_escalated`` audit record;
  * an ``after`` escalate guardrail is downgraded to ``warn`` (D2) — the call
    already ran and nothing is refused or suspended;
  * a muted escalate guardrail records evidence only;
  * an approved :class:`EscalationExemption` suppresses the same
    guardrail+tool for the same run (one-shot capability exemption) and
    records an exemption audit record;
  * the callback server records a trusted :class:`HostEscalation` when its own
    evaluation returns ``escalate``, and exposes it via
    ``recorded_escalation()``;
  * the summary-only helpers never emit raw args.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.guardrails import loop_intercept as li
from farna.core.guardrails.loop_intercept import (
    ESCALATION_HONESTY_BOUNDARY,
    GUARDRAIL_ESCALATION_CONFIG_KEY,
    GUARDRAIL_ESCALATION_KIND,
    EscalationExemption,
    HostEscalation,
    LoopEscalationRequiredError,
    LoopInterceptCallbackServer,
    LoopInterceptConfig,
    escalation_review_description,
    escalation_summary,
    is_guardrail_escalation_review_id,
    make_escalation_review_id,
    run_loop_interception,
    tool_args_sha256,
)
from farna.core.guardrails.sandbox_bridge import BridgeClient

_ORG_ID = uuid.uuid4()
_SECRET = "ghp_" + "z" * 24
_TEST_LATENCY_BUDGET_MS = 5000


def _guardrail(
    *,
    name: str = "gr",
    action: str = "escalate",
    field: str = "args.url",
    pattern: str = r"ghp_[A-Za-z0-9]{20,}",
) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        name=name,
        check_type=CheckType.GUARDRAIL,
        config={
            "action": action,
            "interception_point": "loop",
            "type": "regex",
            "field": field,
            "pattern": pattern,
        },
        failure_behaviour="warn",
    )


def _event(tool_name: str = "git push", args: dict | None = None, direction: str = "before") -> dict:
    return {
        "tool_name": tool_name,
        "args": args if args is not None else {"url": f"https://x-access-token:{_SECRET}@github.com/acme/repo.git"},
        "direction": direction,
        "result_summary": "",
    }


def _cfg(**overrides) -> LoopInterceptConfig:
    overrides.setdefault("latency_budget_ms", _TEST_LATENCY_BUDGET_MS)
    return LoopInterceptConfig(**overrides)


async def test_before_escalate_refuses_and_audits_summary_only():
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _event(),
        config=_cfg(),
        run_id="run-1",
    )
    assert outcome.action == "escalate"
    assert outcome.blocked is True
    assert outcome.guardrail_name == "esc-token"
    assert outcome.reason == "human approval required"
    assert [record.event_type for record in audit] == ["guardrail.loop_escalated", "guardrail.loop_outcomes"]
    payload = audit[0].payload
    assert payload["tool"] == "git push"
    assert payload["direction"] == "before"
    assert payload["guardrail"] == "esc-token"
    assert payload["args_sha256"] == tool_args_sha256(_event()["args"])
    serialized = json.dumps(payload)
    assert _SECRET not in serialized
    assert "x-access-token" not in serialized


async def test_after_escalate_is_downgraded_to_warn():
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _event(direction="after"),
        config=_cfg(),
        run_id="run-1",
    )
    assert outcome.action == "warn"
    assert outcome.blocked is False
    assert outcome.guardrail_name == "esc-token"
    assert [record.event_type for record in audit] == ["guardrail.loop_warned", "guardrail.loop_outcomes"]
    assert audit[0].payload["guardrail"] == "esc-token"


async def test_muted_escalate_guardrail_records_evidence_only():
    definition = _guardrail(name="muted-esc")
    definition.is_muted = True
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [definition],
        _event(),
        config=_cfg(),
        run_id="run-1",
    )
    assert outcome.action == "pass"
    assert outcome.blocked is False
    assert [record.event_type for record in audit] == ["guardrail.loop_detected", "guardrail.loop_outcomes"]


async def test_matching_exemption_suppresses_escalation_with_audit():
    exemption = EscalationExemption(
        review_id="guardrail_escalation_n1_abc",
        run_id="run-1",
        guardrail="esc-token",
        tool_name="git push",
        args_sha256="hash-evidence",
    )
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _event(),
        config=_cfg(),
        exemptions=(exemption,),
        run_id="run-1",
    )
    assert outcome.action == "pass"
    assert outcome.blocked is False
    assert [record.event_type for record in audit] == ["guardrail.loop_escalation_exempted", "guardrail.loop_outcomes"]
    payload = audit[0].payload
    assert payload["review_id"] == "guardrail_escalation_n1_abc"
    assert payload["guardrail"] == "esc-token"
    assert payload["tool"] == "git push"
    assert payload["direction"] == "before"
    assert payload["args_sha256"] == tool_args_sha256(_event()["args"])


async def test_exemption_for_other_run_does_not_suppress():
    exemption = EscalationExemption(
        review_id="guardrail_escalation_n1_abc",
        run_id="run-other",
        guardrail="esc-token",
        tool_name="git push",
    )
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _event(),
        config=_cfg(),
        exemptions=(exemption,),
        run_id="run-1",
    )
    assert outcome.action == "escalate"
    assert [record.event_type for record in audit] == ["guardrail.loop_escalated", "guardrail.loop_outcomes"]


async def test_exemption_for_other_tool_or_guardrail_does_not_suppress():
    wrong_tool = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="esc-token",
        tool_name="curl",
    )
    wrong_guardrail = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="other-guardrail",
        tool_name="git push",
    )
    for exemption in (wrong_tool, wrong_guardrail):
        outcome, _audit = await run_loop_interception(
            CheckEngine(),
            [_guardrail(name="esc-token")],
            _event(),
            config=_cfg(),
            exemptions=(exemption,),
            run_id="run-1",
        )
        assert outcome.action == "escalate"


async def test_block_wins_before_escalate():
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="block-token", action="block"), _guardrail(name="esc-token")],
        _event(),
        config=_cfg(),
        run_id="run-1",
    )
    assert outcome.action == "block"
    assert outcome.blocked is True
    assert outcome.guardrail_name == "block-token"
    assert [record.event_type for record in audit] == ["guardrail.loop_blocked", "guardrail.loop_outcomes"]


async def test_exempt_escalate_still_allows_other_warn_guardrail_to_warn():
    exemption = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="esc-token",
        tool_name="git push",
    )
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-token"), _guardrail(name="warn-token", action="warn")],
        _event(),
        config=_cfg(),
        exemptions=(exemption,),
        run_id="run-1",
    )
    assert outcome.action == "warn"
    assert outcome.guardrail_name == "warn-token"
    assert [record.event_type for record in audit] == [
        "guardrail.loop_escalation_exempted",
        "guardrail.loop_warned",
        "guardrail.loop_outcomes",
    ]


async def test_exempt_escalate_still_allows_redact_guardrail():
    from farna.core.guardrails import FieldRedactionMode, FieldRedactionPolicy

    policy = FieldRedactionPolicy(path="args.url", mode=FieldRedactionMode.TRANSFORM)
    redact_gr = _guardrail(name="redact-url", action="redact")
    redact_gr.config["redaction"] = [policy.model_dump()]
    exemption = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="esc-token",
        tool_name="git push",
    )
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [
            _guardrail(name="esc-token"),
            redact_gr,
        ],
        _event(),
        config=_cfg(),
        exemptions=(exemption,),
        run_id="run-1",
    )
    assert outcome.action == "redact"
    assert outcome.masked_args is not None
    assert "x-access-token" not in json.dumps(outcome.masked_args)
    assert any(record.event_type == "guardrail.loop_escalation_exempted" for record in audit)
    assert any(record.event_type == "guardrail.loop_redacted" for record in audit)


async def test_exempt_escalate_with_unexempted_second_escalate_still_escalates():
    exemption = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="esc-a",
        tool_name="git push",
    )
    outcome, audit = await run_loop_interception(
        CheckEngine(),
        [_guardrail(name="esc-a"), _guardrail(name="esc-b")],
        _event(),
        config=_cfg(),
        exemptions=(exemption,),
        run_id="run-1",
    )
    assert outcome.action == "escalate"
    assert outcome.guardrail_name == "esc-b"
    assert [record.event_type for record in audit] == [
        "guardrail.loop_escalation_exempted",
        "guardrail.loop_escalated",
        "guardrail.loop_outcomes",
    ]


async def test_callback_server_records_host_escalation():
    server = LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _cfg(),
        run_id="run-1",
    )
    assert server.recorded_escalation() is None
    decision = await server.evaluate(_event())
    assert decision["action"] == "escalate"
    assert decision["blocked"] is True
    recorded = server.recorded_escalation()
    assert recorded is not None
    assert recorded.tool_name == "git push"
    assert recorded.direction == "before"
    assert recorded.guardrail == "esc-token"
    assert recorded.reason == "human approval required"
    assert recorded.args_sha256 == tool_args_sha256(_event()["args"])
    assert _SECRET not in json.dumps(recorded.to_payload())


async def test_callback_server_escalate_round_trip_over_http():
    server = LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _cfg(),
        run_id="run-1",
    )
    port = await server.start()
    try:

        def _call() -> tuple[bool, dict | None, str]:
            client = BridgeClient(f"http://127.0.0.1:{port}", timeout=5.0)
            return client.decide_before("git push", _event()["args"])

        allowed, masked, action = await asyncio.to_thread(_call)
        assert allowed is False
        assert masked is None
        assert action == "escalate"
        recorded = server.recorded_escalation()
        assert recorded is not None
        assert recorded.guardrail == "esc-token"
        assert recorded.args_sha256 == tool_args_sha256(_event()["args"])
    finally:
        await server.close()


async def test_callback_server_after_escalate_records_no_host_escalation():
    server = LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _cfg(),
        run_id="run-1",
    )
    decision = await server.evaluate(_event(direction="after"))
    assert decision["action"] == "warn"
    assert server.recorded_escalation() is None


async def test_callback_server_with_exemption_passes_and_records_audit():
    records: list[li.LoopInterceptAuditRecord] = []

    async def _sink(batch):
        records.extend(batch)

    exemption = EscalationExemption(
        review_id="guardrail_escalation_n1_abc",
        run_id="run-1",
        guardrail="esc-token",
        tool_name="git push",
    )
    server = LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="esc-token")],
        _cfg(),
        audit_sink=_sink,
        exemptions=(exemption,),
        run_id="run-1",
    )
    await server.start()
    try:
        decision = await server.evaluate(_event())
        assert decision["action"] == "pass"
        assert server.recorded_escalation() is None
        await asyncio.sleep(0.05)
    finally:
        await server.close()
    assert any(record.event_type == "guardrail.loop_escalation_exempted" for record in records)


def test_exemption_matches_requires_all_keys():
    good = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="g",
        tool_name="t",
    )
    assert good.matches(run_id="run-1", guardrail="g", tool_name="t") is True
    assert good.matches(run_id="run-2", guardrail="g", tool_name="t") is False
    # Every empty key refuses matching (fail-closed against a half-built record).
    assert EscalationExemption(review_id="", run_id="run-1", guardrail="g", tool_name="t").matches(run_id="run-1", guardrail="g", tool_name="t") is False
    assert EscalationExemption(review_id="r1", run_id="", guardrail="g", tool_name="t").matches(run_id="run-1", guardrail="g", tool_name="t") is False
    assert EscalationExemption(review_id="r1", run_id="run-1", guardrail="", tool_name="t").matches(run_id="run-1", guardrail="", tool_name="t") is False
    assert EscalationExemption(review_id="r1", run_id="run-1", guardrail="g", tool_name="").matches(run_id="run-1", guardrail="g", tool_name="t") is False


def test_exemption_evidence_states_honesty_boundary():
    exemption = EscalationExemption(
        review_id="r1",
        run_id="run-1",
        guardrail="g",
        tool_name="t",
        args_sha256="hash",
    )
    evidence = exemption.evidence()
    assert evidence["review_id"] == "r1"
    assert evidence["run_id"] == "run-1"
    assert evidence["guardrail"] == "g"
    assert evidence["tool"] == "t"
    assert evidence["args_sha256"] == "hash"
    assert evidence["scope"] == "capability_exemption_for_run"
    assert evidence["honesty_boundary"] == ESCALATION_HONESTY_BOUNDARY


def test_escalation_summary_and_description_cover_empty_optional_fields():
    bare = HostEscalation(tool_name="git push", direction="", guardrail="g", reason="", args_sha256="")
    summary = escalation_summary(bare)
    assert "git push" in summary
    assert "direction=" not in summary
    assert "args_sha256=" not in summary
    assert "reason=" not in summary
    description = escalation_review_description(bare)
    assert "human approval required" in description
    assert "unavailable" in description
    assert ESCALATION_HONESTY_BOUNDARY in description


def test_escalation_summary_and_description_include_all_fields():
    full = HostEscalation(
        tool_name="git push",
        direction="before",
        guardrail="esc-token",
        reason="human approval required",
        args_sha256="abc123",
    )
    summary = escalation_summary(full)
    assert "direction='before'" in summary
    assert "args_sha256=abc123" in summary
    assert "reason=human approval required" in summary
    description = escalation_review_description(full)
    assert "esc-token" in description
    assert "abc123" in description
    assert "human approval required" in description


def test_review_id_is_unique_and_not_topology_shaped():
    first = make_escalation_review_id("node-1")
    second = make_escalation_review_id("node-1")
    assert first.startswith("guardrail_escalation_node-1_")
    assert first != second
    from farna.db.crud.hitl_review_config import parse_hitl_review_id

    assert parse_hitl_review_id(first) is None


def test_guardrail_escalation_constants_and_review_id_predicate():
    assert GUARDRAIL_ESCALATION_KIND == "guardrail_loop"
    assert GUARDRAIL_ESCALATION_CONFIG_KEY == "guardrail_escalation"
    generated = make_escalation_review_id("node-1")
    assert is_guardrail_escalation_review_id(generated) is True
    assert is_guardrail_escalation_review_id("hitl_review_a_b") is False
    assert is_guardrail_escalation_review_id("policy_gate_escalation_node_n1_x") is False
    assert is_guardrail_escalation_review_id(None) is False
    assert is_guardrail_escalation_review_id(123) is False


def test_tool_args_sha256_handles_unserialisable_args():
    circular: dict = {}
    circular["self"] = circular
    assert tool_args_sha256(circular) == hashlib.sha256(b"").hexdigest()
    assert tool_args_sha256({"a": 1}) == hashlib.sha256(b'{"a":1}').hexdigest()


def test_loop_escalation_required_error_carries_escalation():
    escalation = HostEscalation(
        tool_name="git push",
        direction="before",
        guardrail="esc-token",
        reason="human approval required",
        args_sha256="h",
    )
    error = LoopEscalationRequiredError(escalation)
    assert error.escalation is escalation
    assert "esc-token" in str(error)
