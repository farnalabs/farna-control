from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckResult, CheckType
from farna.core.guardrails import GuardrailEventOutcome
from farna.core.guardrails import loop_intercept as li
from farna.core.guardrails.loop_intercept import LoopInterceptConfig, run_loop_interception

_ORG_ID = uuid.uuid4()


def _slow_detection(_engine, _payload, _def):
    time.sleep(0.5)
    return CheckResult(run_id=uuid.uuid4(), node_id="n1", check_id=_def.id, passed=False, score=0.0, detail="slow")


def _rule(
    *,
    name: str,
    field: str = "subject",
    pattern: str = r"^git\s+push\b",
    action: str = "block",
    selector: dict | None = None,
    detection_type: str = "regex",
    schema: dict | None = None,
) -> CheckDefinition:
    config: dict = {
        "action": action,
        "interception_point": "loop",
    }
    if detection_type == "json_schema":
        config["type"] = "json_schema"
        config["field"] = field
        config["schema"] = schema if schema is not None else {"type": "string"}
    else:
        config["type"] = "regex"
        config["field"] = field
        config["pattern"] = pattern
    if selector is not None:
        config["selector"] = selector
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        name=name,
        check_type=CheckType.GUARDRAIL,
        config=config,
        failure_behaviour="warn",
    )


def _event(tool_name: str, args: dict, *, direction: str = "before", runtime: str | None = "opencode@1.2.3") -> dict:
    event = {"tool_name": tool_name, "args": args, "direction": direction, "result_summary": ""}
    if runtime is not None:
        event["runtime"] = runtime
    return event


def _cfg() -> LoopInterceptConfig:
    return LoopInterceptConfig(latency_budget_ms=5000)


async def test_bash_git_push_reaches_anchored_subject_rule_and_fires():
    rule = _rule(name="git-push", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, audit = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.descriptor is not None
    assert outcome.descriptor.kind.value == "command"
    assert outcome.descriptor.subject == "git push origin main"
    assert outcome.action == "block"
    assert outcome.blocked is True
    assert outcome.guardrail_name == "git-push"
    assert audit[0].event_type == "guardrail.loop_blocked"
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH


async def test_per_segment_command_matches_git_push_rule():
    rule = _rule(name="git-push", selector={"kind": "command"})
    event = _event("bash", {"command": "cd repo && git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.action == "block"
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH


async def test_quoted_separator_is_not_split():
    rule = _rule(name="git-push", selector={"kind": "command"})
    event = _event("bash", {"command": 'echo "a && git push origin main"'})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.action == "pass"
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_NO_MATCH


async def test_webfetch_matches_tool_name_rule_and_is_out_of_scope_for_command_rule():
    command_rule = _rule(name="command-rule", selector={"kind": "command"})
    tool_rule = _rule(name="tool-rule", field="tool", pattern=r"^webfetch$", selector={"kind": "tool"})
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, _ = await run_loop_interception(CheckEngine(), [command_rule, tool_rule], event, config=_cfg())
    assert outcome.descriptor is not None
    assert outcome.descriptor.kind.value == "tool"
    outcomes = {record.name: record.outcome for record in outcome.guardrail_outcomes}
    assert outcomes["command-rule"] is GuardrailEventOutcome.OUT_OF_SCOPE
    assert outcomes["tool-rule"] is GuardrailEventOutcome.EVALUATED_MATCH
    assert outcome.action == "block"
    assert outcome.guardrail_name == "tool-rule"


async def test_unknown_runtime_yields_tool_kind_and_is_never_silently_skipped():
    tool_rule = _rule(name="bash-tool-rule", field="tool", pattern=r"^bash$", selector={"kind": "tool"})
    event = _event("bash", {"command": "git push origin main"}, runtime="mystery-runtime@0.0.1")
    outcome, _ = await run_loop_interception(CheckEngine(), [tool_rule], event, config=_cfg())
    assert outcome.descriptor is not None
    assert outcome.descriptor.runtime == "mystery-runtime@0.0.1"
    assert outcome.descriptor.kind.value == "tool"
    assert outcome.descriptor.subject == "bash"
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH
    assert outcome.action == "block"


async def test_known_runtime_unknown_tool_yields_tool_kind():
    tool_rule = _rule(name="custom-tool-rule", field="tool", pattern=r"^custom_tool$", selector={"kind": "tool"})
    event = _event("custom_tool", {"path": "/tmp/x"})
    outcome, _ = await run_loop_interception(CheckEngine(), [tool_rule], event, config=_cfg())
    assert outcome.descriptor is not None
    assert outcome.descriptor.kind.value == "tool"
    assert outcome.descriptor.subject == "custom_tool"
    assert outcome.action == "block"


async def test_out_of_scope_and_evaluated_no_match_are_counted_separately():
    command_rule = _rule(name="command-rule", selector={"kind": "command"})
    no_match_rule = _rule(name="no-match", field="tool", pattern=r"^never_matches$", selector={"kind": "tool"})
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, audit = await run_loop_interception(CheckEngine(), [command_rule, no_match_rule], event, config=_cfg())
    outcomes = {record.name: record.outcome for record in outcome.guardrail_outcomes}
    assert outcomes["command-rule"] is GuardrailEventOutcome.OUT_OF_SCOPE
    assert outcomes["no-match"] is GuardrailEventOutcome.EVALUATED_NO_MATCH
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.bound == 2
    assert summary.out_of_scope == 1
    assert summary.evaluated == 2
    assert summary.passed == 1
    assert summary.violated == 0
    assert summary.errored == 0
    assert summary.skipped == 0
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound
    record = audit[-1]
    assert record.event_type == "guardrail.loop_outcomes"
    assert record.payload["bound"] == 2
    assert record.payload["out_of_scope"] == 1
    assert record.payload["evaluated_no_match"] == 1
    assert record.payload["evaluated_match"] == 0
    assert record.payload["errored"] == 0
    assert record.payload["skipped"] == 0
    assert record.payload["evaluated"] == record.payload["out_of_scope"] + record.payload["evaluated_no_match"] + record.payload["evaluated_match"]
    assert record.payload["evaluated"] + record.payload["errored"] + record.payload["skipped"] == record.payload["bound"]
    assert "https://example.com" not in json.dumps(record.payload)


async def test_json_schema_field_resolves_against_descriptor_subject():
    rule = _rule(
        name="allowed-commands",
        field="subject",
        detection_type="json_schema",
        schema={"type": "string", "enum": ["ls", "cat"]},
        selector={"kind": "command"},
    )
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH
    assert outcome.action == "block"


async def test_json_schema_field_resolves_nested_args_path():
    rule = _rule(
        name="args-shape",
        field="args",
        detection_type="json_schema",
        schema={"type": "object", "required": ["command"]},
        selector={"kind": "tool"},
    )
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH


async def test_errored_outcome_fails_open_and_summary_counts_it(monkeypatch):
    def _boom(_engine, _payload, _def):
        raise RuntimeError("bad regex config")

    monkeypatch.setattr(li, "_detect_one", _boom)
    rule = _rule(name="explodes", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, audit = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.action == "pass"
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    assert audit[0].event_type == "guardrail.loop_bridge_timeout"
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 1
    assert summary.evaluated == 0
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound


async def test_non_loop_guardrail_is_out_of_scope_for_loop_seam():
    rule = _rule(name="input-rule")
    rule.config["interception_point"] = "input"
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.OUT_OF_SCOPE
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.out_of_scope == 1
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound


async def test_selector_tool_mismatch_is_out_of_scope():
    rule = _rule(name="bash-only", selector={"kind": "command", "tool": "bash"})
    event = _event("shell", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.OUT_OF_SCOPE


async def test_in_scope_no_match_returns_pass_with_evaluated_no_match():
    rule = _rule(name="git-push", selector={"kind": "command"})
    event = _event("bash", {"command": "git status"})
    outcome, audit = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.action == "pass"
    assert audit[-1].event_type == "guardrail.loop_outcomes"
    assert audit[-1].payload["evaluated_no_match"] == 1
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_NO_MATCH
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.evaluated == 1
    assert summary.passed == 1
    assert summary.violated == 0


async def test_result_interception_reads_result_summary_from_descriptor_payload():
    rule = _rule(name="secret-in-result", field="result_summary", pattern=r"SECRET_TOKEN")
    event = _event("bash", {"command": "echo hi"}, direction="after")
    event["result_summary"] = "output contained SECRET_TOKEN"
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.EVALUATED_MATCH


async def test_latency_budget_timeout_marks_guardrails_errored(monkeypatch):
    monkeypatch.setattr(li, "_detect_one", _slow_detection)
    rule = _rule(name="slow", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=LoopInterceptConfig(latency_budget_ms=25))
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 1
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound


@pytest.mark.parametrize("direction", ["before", "after"])
async def test_descriptor_direction_is_preserved(direction):
    rule = _rule(name="git-push", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"}, direction=direction)
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.descriptor is not None
    assert outcome.descriptor.direction == direction


def test_runtime_adapter_table_lookup_branches():
    from farna.core.guardrails.runtime_adapters import command_arg_field, resolve_runtime_adapter, runtime_family

    assert runtime_family("OpenCode@1.2.3") == "opencode"
    assert command_arg_field("opencode@1.2.3", "bash") == "command"
    assert command_arg_field("opencode@1.2.3", "webfetch") is None
    assert command_arg_field("", "bash") is None
    assert resolve_runtime_adapter("unknown@1") is None


def test_descriptor_circular_args_are_unserializable():
    from farna.core.guardrails.action_descriptor import build_action_descriptor

    circular: dict = {}
    circular["self"] = circular
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args=circular,
        direction="before",
    )
    assert descriptor.args == {"_unserializable": True}
    assert descriptor.kind.value == "tool"


def test_descriptor_whitespace_command_falls_back_to_single_variant():
    from farna.core.guardrails.action_descriptor import build_action_descriptor, descriptor_variants

    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": "   "},
        direction="before",
    )
    assert descriptor.kind.value == "command"
    assert descriptor_variants(descriptor) == (descriptor,)


def test_split_command_segments_crlf_and_double_quote_escape():
    from farna.core.guardrails.action_descriptor import split_command_segments

    assert split_command_segments("a\r\nb\rc") == ["a", "b", "c"]
    assert split_command_segments('echo "escaped \\" && still inside" && next') == [
        'echo "escaped \\" && still inside"',
        "next",
    ]


def test_oversized_command_keeps_command_kind_and_subject():
    from farna.core.guardrails.action_descriptor import MAX_ACTION_DESCRIPTOR_ARGS_BYTES, build_action_descriptor

    command = "git push origin main " + "x" * MAX_ACTION_DESCRIPTOR_ARGS_BYTES
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": command},
        direction="before",
    )
    assert descriptor.kind.value == "command"
    assert descriptor.subject == command
    assert descriptor.args == {"_truncated": True, "_arg_count": 1}


def test_single_pipe_and_background_are_top_level_separators():
    from farna.core.guardrails.action_descriptor import split_command_segments

    assert split_command_segments("echo x | git push origin main") == ["echo x", "git push origin main"]
    assert split_command_segments("id & git push origin main") == ["id", "git push origin main"]


async def test_piped_and_background_git_push_fire_subject_rule():
    rule = _rule(name="git-push", selector={"kind": "command"})
    for command in ("echo x | git push origin main", "id & git push origin main"):
        outcome, _ = await run_loop_interception(CheckEngine(), [rule], _event("bash", {"command": command}), config=_cfg())
        assert outcome.action == "block"


async def test_selector_tool_only_mismatch_is_out_of_scope():
    rule = _rule(name="bash-tool", selector={"tool": "bash"})
    event = _event("shell", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.OUT_OF_SCOPE


async def test_non_dict_selector_reaches_evaluation_and_errors():
    rule = _rule(name="malformed-selector", selector={"kind": "command"})
    rule.config["selector"] = "command"
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    assert outcome.bridge_failed is True


async def test_timeout_error_inside_evaluation_is_errored(monkeypatch):
    async def _timeout(_engine, _payload, _check_def, _timeout_seconds):
        raise TimeoutError

    monkeypatch.setattr(li, "_detect_one_bounded", _timeout)
    rule = _rule(name="slow", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    assert outcome.reason is not None
    assert "exceeded" in outcome.reason


async def test_evaluate_event_bridge_exception_marks_all_errored(monkeypatch):
    async def _explode(*_args, **_kwargs):
        raise RuntimeError("bridge broken")

    monkeypatch.setattr(li, "_evaluate_event", _explode)
    rule = _rule(name="any", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 1
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound


async def test_out_of_scope_redact_guardrail_does_not_apply_policy():
    policy = {"path": "args.url", "mode": "transform"}
    rule = _rule(name="redact-command", action="redact", selector={"kind": "command"})
    rule.config["redaction"] = [policy]
    event = _event("webfetch", {"url": "https://x-access-token:secret@example.com"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.action == "pass"
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.OUT_OF_SCOPE


async def test_multiple_errored_guardrails_keep_first_reason(monkeypatch):
    async def _timeout(_engine, _payload, _check_def, _timeout_seconds):
        raise TimeoutError

    monkeypatch.setattr(li, "_detect_one_bounded", _timeout)
    first = _rule(name="first", selector={"kind": "command"})
    second = _rule(name="second", selector={"kind": "command"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [first, second], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert [record.outcome for record in outcome.guardrail_outcomes] == [
        GuardrailEventOutcome.ERRORED,
        GuardrailEventOutcome.ERRORED,
    ]
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 2
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound


async def test_callback_server_audit_sink_receives_loop_outcome_counts():
    command_rule = _rule(name="command-rule", selector={"kind": "command"})
    tool_rule = _rule(name="tool-rule", field="tool", pattern=r"^webfetch$", selector={"kind": "tool"})
    captured: list[li.LoopInterceptAuditRecord] = []

    async def _sink(records):
        captured.extend(records)

    server = li.LoopInterceptCallbackServer(CheckEngine(), [command_rule, tool_rule], _cfg(), audit_sink=_sink)
    await server.start()
    try:
        decision = await server.evaluate(_event("webfetch", {"url": "https://example.com"}))
        await asyncio.sleep(0.1)
    finally:
        await server.close()
    assert decision["action"] == "block"
    records = [record for record in captured if record.event_type == "guardrail.loop_outcomes"]
    assert len(records) == 1
    payload = records[0].payload
    assert payload["bound"] == 2
    assert payload["out_of_scope"] == 1
    assert payload["evaluated_match"] == 1
    assert payload["evaluated"] + payload["errored"] + payload["skipped"] == payload["bound"]


async def test_timeout_failure_path_keeps_out_of_scope_distinct(monkeypatch):
    async def _timeout(*_args, **_kwargs):
        raise TimeoutError

    monkeypatch.setattr(li, "_evaluate_event", _timeout)
    command_rule = _rule(name="command-rule", selector={"kind": "command"})
    tool_rule = _rule(name="tool-rule", field="tool", pattern=r"^webfetch$", selector={"kind": "tool"})
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, audit = await run_loop_interception(CheckEngine(), [command_rule, tool_rule], event, config=_cfg())
    outcomes = {record.name: record.outcome for record in outcome.guardrail_outcomes}
    assert outcomes["command-rule"] is GuardrailEventOutcome.OUT_OF_SCOPE
    assert outcomes["tool-rule"] is GuardrailEventOutcome.ERRORED
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.bound == 2
    assert summary.evaluated == 1
    assert summary.out_of_scope == 1
    assert summary.errored == 1
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound
    record = audit[-1]
    assert record.payload["out_of_scope"] == 1
    assert record.payload["errored"] == 1


async def test_malformed_selector_counts_as_errored_not_out_of_scope():
    rule = _rule(name="bad-selector", selector={"kind": "shell"})
    event = _event("bash", {"command": "git push origin main"})
    outcome, audit = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 1
    assert summary.out_of_scope == 0
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound
    assert any(record.event_type == "guardrail.loop_bridge_timeout" for record in audit)


async def test_malformed_selector_tool_counts_as_errored():
    rule = _rule(name="bad-tool-selector", selector={"tool": "bash"})
    rule.config["selector"] = {"tool": 42}
    event = _event("webfetch", {"url": "https://example.com"})
    outcome, _ = await run_loop_interception(CheckEngine(), [rule], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert outcome.guardrail_outcomes[0].outcome is GuardrailEventOutcome.ERRORED


async def test_malformed_selector_unknown_keys_counts_as_errored():
    first = _rule(name="unknown-key")
    first.config["selector"] = {"kind": "command", "extra": 1}
    second = _rule(name="second-bad")
    second.config["selector"] = {"kind": "shell"}
    event = _event("bash", {"command": "git push origin main"})
    outcome, _ = await run_loop_interception(CheckEngine(), [first, second], event, config=_cfg())
    assert outcome.bridge_failed is True
    assert [record.outcome for record in outcome.guardrail_outcomes] == [
        GuardrailEventOutcome.ERRORED,
        GuardrailEventOutcome.ERRORED,
    ]
    summary = outcome.guardrail_summary
    assert summary is not None
    assert summary.errored == 2
    assert summary.evaluated + summary.errored + summary.skipped == summary.bound
