"""Unit tests for farna.core.guardrails.loop_intercept (FAR-211 T3).

Covers the agent-loop interior tool-call interception bridge: config
validation, action-descriptor classification, block/warn/redact/
pass action semantics (before + after directions), the per-call latency budget
(timeout -> fail-open with audit, never wedges the loop), guard-the-guard
(detection failure -> fail-open), the local callback server round-trip via the
sandbox-side bridge client, and summary-only audit payloads.
"""

import asyncio
import json
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckResult, CheckType
from farna.core.guardrails import FieldRedactionMode, FieldRedactionPolicy, GuardrailEventOutcome
from farna.core.guardrails import loop_intercept as li
from farna.core.guardrails.action_descriptor import (
    ActionKind,
    build_action_descriptor,
    descriptor_evaluation_payload,
    descriptor_variants,
    split_command_segments,
)
from farna.core.guardrails.loop_intercept import (
    MAX_LOOP_INTERCEPT_ARGS_BYTES,
    LoopInterceptConfig,
    LoopInterceptConfigError,
    bridge_client_source,
    parse_loop_intercept_config,
    run_loop_interception,
    validate_loop_intercept_config_errors,
)
from farna.core.guardrails.sandbox_bridge import BridgeClient

_ORG_ID = uuid.uuid4()

_SECRET = "ghp_" + "a" * 24


def _guardrail(
    *,
    name: str = "gr",
    action: str = "block",
    field: str = "args.url",
    pattern: str = r"ghp_[A-Za-z0-9]{20,}",
    redaction: list | None = None,
    interception_point: str = "loop",
    selector: dict | None = None,
    detection_type: str = "regex",
    schema: dict | None = None,
) -> CheckDefinition:
    config: dict = {
        "action": action,
        "interception_point": interception_point,
    }
    if detection_type == "json_schema":
        config["type"] = "json_schema"
        config["schema"] = schema or {"type": "object"}
        if field:
            config["field"] = field
    else:
        config["type"] = "regex"
        config["field"] = field
        config["pattern"] = pattern
    if redaction is not None:
        config["redaction"] = redaction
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


def _event(
    tool_name: str = "bash",
    args: dict | None = None,
    direction: str = "before",
    summary: str = "",
    runtime: str | None = None,
) -> dict:
    event = {
        "tool_name": tool_name,
        "args": args if args is not None else {"command": "git push origin main", "url": f"https://x-access-token:{_SECRET}@github.com/acme/repo.git"},
        "direction": direction,
        "result_summary": summary,
    }
    if runtime is not None:
        event["runtime"] = runtime
    return event


# Tests that assert a guardrail ACTION ("block"/"warn"/"redact") or a
# non-timed-out "pass" drive the real evaluation, which round-trips detection
# through the event loop's default executor under a per-call latency budget.
# LoopInterceptConfig's default 250 ms budget is a real-time production guard;
# on a loaded parallel CI runner (pytest-xdist + coverage instrumentation, 2
# vCPUs) the executor round trip can exceed it, and interception then FAILS
# OPEN by design (action "pass", bridge_failed True) — flaking the assertion
# (observed on main @de473003e: `assert 'pass' == 'block'`). These tests pin the
# maximum budget so scheduling jitter can never outrun it. The timeout/fail-open
# contract has its own dedicated test
# (test_latency_budget_timeout_allows_call_and_audits) that sets a tight budget
# deliberately.
_TEST_LATENCY_BUDGET_MS = 5000


def _cfg(**overrides) -> LoopInterceptConfig:
    """LoopInterceptConfig with a wall-clock-independent latency budget.

    Use for any test that asserts a specific evaluation outcome; see
    ``_TEST_LATENCY_BUDGET_MS``.
    """
    overrides.setdefault("latency_budget_ms", _TEST_LATENCY_BUDGET_MS)
    return LoopInterceptConfig(**overrides)


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def test_config_defaults():
    cfg = LoopInterceptConfig()
    assert cfg.enabled is True
    assert cfg.latency_budget_ms == 250
    assert cfg.intercept_tool_results is True
    assert cfg.block_on_guardrail is True
    assert cfg.runtime == "opencode@unknown"
    assert not hasattr(cfg, "intercepted_tool_patterns")


def test_config_parses_valid_explicit():
    cfg = parse_loop_intercept_config(
        {
            "enabled": True,
            "latency_budget_ms": 500,
            "intercept_tool_results": False,
            "block_on_guardrail": True,
            "runtime": "opencode@1.2.3",
        }
    )
    assert cfg.latency_budget_ms == 500
    assert cfg.intercept_tool_results is False
    assert cfg.runtime == "opencode@1.2.3"


@pytest.mark.parametrize(
    "raw",
    [
        "not-a-dict",
        {"latency_budget_ms": 0},
        {"latency_budget_ms": "fast"},
        {"enabled": []},
        {"runtime": ""},
        {"intercepted_tool_patterns": ["git push*"]},
    ],
)
def test_config_malformed_raises(raw):
    with pytest.raises(LoopInterceptConfigError):
        parse_loop_intercept_config(raw)


def test_config_error_validation_helper():
    errors = validate_loop_intercept_config_errors({"latency_budget_ms": 0})
    assert errors
    assert any("latency_budget_ms" in e for e in errors)
    assert not validate_loop_intercept_config_errors({"latency_budget_ms": 300})


# ---------------------------------------------------------------------------
# Action descriptor + segmentation + runtime adapter
# ---------------------------------------------------------------------------


def test_build_descriptor_classifies_bash_command():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": "git push origin main", "timeout": 10},
        direction="before",
    )
    assert descriptor.seam == "loop"
    assert descriptor.runtime == "opencode@1.2.3"
    assert descriptor.tool == "bash"
    assert descriptor.kind is ActionKind.COMMAND
    assert descriptor.subject == "git push origin main"
    assert descriptor.args["command"] == "git push origin main"
    assert descriptor.direction == "before"


def test_build_descriptor_tool_kind_for_non_command_tool():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="webfetch",
        args={"url": "https://example.com"},
        direction="before",
    )
    assert descriptor.kind is ActionKind.TOOL
    assert descriptor.subject == "webfetch"


def test_build_descriptor_unknown_runtime_degrades_to_tool_kind():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="unknown-runtime@9.9",
        tool="bash",
        args={"command": "git push origin main"},
        direction="before",
    )
    assert descriptor.kind is ActionKind.TOOL
    assert descriptor.subject == "bash"
    assert descriptor.tool == "bash"


def test_build_descriptor_bash_without_command_is_tool_kind():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": 7},
        direction="before",
    )
    assert descriptor.kind is ActionKind.TOOL
    assert descriptor.subject == "bash"


def test_descriptor_bounds_oversized_args():
    big = {"command": "x" * (MAX_LOOP_INTERCEPT_ARGS_BYTES + 10)}
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args=big,
        direction="before",
    )
    assert descriptor.args == {"_truncated": True, "_arg_count": 1}
    assert descriptor.kind is ActionKind.COMMAND
    assert descriptor.subject == big["command"]


def test_descriptor_stringifies_non_json_and_handles_non_dict_args():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"bad": object()},
        direction="before",
    )
    assert isinstance(descriptor.args["bad"], str)
    other = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args="not-a-dict",
        direction="before",
    )
    assert not other.args


def test_split_command_segments_top_level_separators():
    assert split_command_segments("cd x && git push origin main") == ["cd x", "git push origin main"]
    assert split_command_segments("a || b; c\nd") == ["a", "b", "c", "d"]
    assert split_command_segments("git push \\&\\& echo nope") == ["git push \\&\\& echo nope"]
    assert split_command_segments('git commit -m "a && b; c"') == ['git commit -m "a && b; c"']
    assert split_command_segments("echo 'a || b'") == ["echo 'a || b'"]
    assert split_command_segments("echo `a && b`") == ["echo `a && b`"]
    assert split_command_segments("a &&") == ["a"]
    assert split_command_segments("echo \\") == ["echo \\"]
    assert not split_command_segments("   ")


def test_descriptor_variants_per_command_segment():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": "cd x && git push origin main"},
        direction="before",
    )
    subjects = [variant.subject for variant in descriptor_variants(descriptor)]
    assert subjects == ["cd x", "git push origin main"]
    tool_descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="webfetch",
        args={"url": "https://example.com"},
        direction="before",
    )
    assert descriptor_variants(tool_descriptor) == (tool_descriptor,)


def test_descriptor_evaluation_payload_fields():
    descriptor = build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": "git push origin main"},
        direction="after",
    )
    payload = descriptor_evaluation_payload(descriptor, result_summary="pushed ok")
    assert payload["seam"] == "loop"
    assert payload["runtime"] == "opencode@1.2.3"
    assert payload["tool"] == "bash"
    assert payload["kind"] == "command"
    assert payload["subject"] == "git push origin main"
    assert payload["args"] == {"command": "git push origin main"}
    assert payload["direction"] == "after"
    assert payload["result_summary"] == "pushed ok"


# ---------------------------------------------------------------------------
# Action semantics
# ---------------------------------------------------------------------------


async def test_block_before_refuses_call():
    cfg = _cfg()
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(name="block-token")], _event(), config=cfg)
    assert outcome.action == "block"
    assert outcome.blocked is True
    assert outcome.guardrail_name == "block-token"
    assert audit
    assert audit[0].event_type == "guardrail.loop_blocked"


async def test_block_before_with_block_on_guardrail_false_records_not_refuses():
    cfg = _cfg(block_on_guardrail=False)
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(name="block-token")], _event(), config=cfg)
    assert outcome.action == "block"
    assert outcome.blocked is False
    assert audit
    assert audit[0].event_type == "guardrail.loop_blocked"


async def test_muted_block_records_evidence_without_enforcing():
    cfg = _cfg()
    definition = _guardrail(name="muted-block")
    definition.is_muted = True
    outcome, audit = await run_loop_interception(CheckEngine(), [definition], _event(), config=cfg)
    assert outcome.action == "pass"
    assert outcome.blocked is False
    assert [record.event_type for record in audit] == ["guardrail.loop_detected", "guardrail.loop_outcomes"]
    assert audit[0].payload["guardrail"] == "muted-block"


async def test_block_after_records_not_refuses():
    cfg = _cfg()
    event = _event(direction="after", summary=f"pushed with {_SECRET}")
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(name="block-token", field="args.url")], event, config=cfg)
    assert outcome.action == "block"
    assert outcome.blocked is False
    assert audit[0].event_type == "guardrail.loop_blocked"


async def test_warn_records_and_proceeds():
    cfg = _cfg()
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(name="warn-token", action="warn")], _event(), config=cfg)
    assert outcome.action == "warn"
    assert outcome.blocked is False
    assert audit[0].event_type == "guardrail.loop_warned"
    assert audit[0].payload["actor"] == "system"
    assert audit[0].payload["summary"].startswith("Loop warned")
    assert "warn-token" in audit[0].payload["summary"]


async def test_redact_masks_args_before_execution():
    cfg = _cfg()
    policy = FieldRedactionPolicy(path="args.url", mode=FieldRedactionMode.TRANSFORM)
    gr = _guardrail(name="redact-url", action="redact", redaction=[policy.model_dump()])
    outcome, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    assert outcome.action == "redact"
    assert outcome.masked_args is not None
    assert outcome.masked_args["url"] != _SECRET
    assert _SECRET not in outcome.masked_args["url"]
    assert audit[0].event_type == "guardrail.loop_redacted"


async def test_redact_guardrail_with_no_valid_policy_passes():
    """A redact-action guardrail whose ``redaction`` list yields no valid policy
    contributes nothing and the call passes (no redaction applied)."""
    cfg = _cfg()
    gr = _guardrail(name="bad-redact", action="redact", redaction=[])
    outcome, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    assert outcome.action == "pass"
    assert audit[-1].event_type == "guardrail.loop_outcomes"
    assert audit[-1].payload["evaluated_match"] == 1


async def test_redact_policy_that_does_not_match_passes():
    """A valid policy whose path is absent applies nothing, so the call passes."""
    cfg = _cfg()
    policy = FieldRedactionPolicy(path="args.missing", mode=FieldRedactionMode.TRANSFORM)
    gr = _guardrail(name="redact-miss", action="redact", redaction=[policy.model_dump()])
    outcome, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    assert outcome.action == "pass"
    assert audit[-1].event_type == "guardrail.loop_outcomes"
    assert audit[-1].payload["evaluated_match"] == 1


async def test_block_mode_redaction_policy_blocks_before():
    cfg = _cfg()
    policy = FieldRedactionPolicy(path="args.url", mode=FieldRedactionMode.BLOCK)
    gr = _guardrail(name="redact-block", action="redact", redaction=[policy.model_dump()])
    outcome, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    assert outcome.action == "block"
    assert outcome.blocked is True
    assert audit[0].event_type == "guardrail.loop_blocked"
    assert audit[0].payload["actor"] == "system"
    assert "redact-block" in audit[0].payload["summary"]


async def test_out_of_scope_tool_passes_without_firing():
    cfg = LoopInterceptConfig()
    command_rule = _guardrail(name="command-rule", selector={"kind": "command"})
    event = _event(tool_name="webfetch", args={"url": "https://example.com"})
    outcome, audit = await run_loop_interception(CheckEngine(), [command_rule], event, config=cfg)
    assert outcome.action == "pass"
    assert outcome.blocked is False
    assert audit[-1].event_type == "guardrail.loop_outcomes"
    assert audit[-1].payload["out_of_scope"] == 1
    assert outcome.guardrail_outcomes == (li.GuardrailOutcomeRecord(command_rule.id, "command-rule", GuardrailEventOutcome.OUT_OF_SCOPE),)
    assert outcome.guardrail_summary is not None
    assert outcome.guardrail_summary.out_of_scope == 1
    assert outcome.guardrail_summary.evaluated == 1
    assert outcome.guardrail_summary.evaluated + outcome.guardrail_summary.errored + outcome.guardrail_summary.skipped == outcome.guardrail_summary.bound


async def test_zero_guardrails_passes():
    cfg = LoopInterceptConfig()
    outcome, audit = await run_loop_interception(CheckEngine(), [], _event(), config=cfg)
    assert outcome.action == "pass"
    assert audit == []


async def test_disabled_config_passes():
    cfg = LoopInterceptConfig(enabled=False)
    outcome, _ = await run_loop_interception(CheckEngine(), [_guardrail()], _event(), config=cfg)
    assert outcome.action == "pass"


async def test_result_interception_skipped_when_disabled():
    cfg = LoopInterceptConfig(intercept_tool_results=False)
    event = _event(direction="after", summary=f"contains {_SECRET}")
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(field="result_summary")], event, config=cfg)
    assert outcome.action == "pass"
    assert audit == []


# ---------------------------------------------------------------------------
# Latency budget + guard-the-guard (fail-open, never wedges the loop)
# ---------------------------------------------------------------------------


def _slow_detection(_engine, _payload, _def):
    time.sleep(0.5)
    return CheckResult(run_id=uuid.uuid4(), node_id="n1", check_id=_def.id, passed=False, score=0.0, detail="slow")


async def test_latency_budget_timeout_allows_call_and_audits(monkeypatch):
    monkeypatch.setattr(li, "_detect_one", _slow_detection)
    cfg = LoopInterceptConfig(latency_budget_ms=50)
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail()], _event(), config=cfg)
    assert outcome.action == "pass"
    assert outcome.blocked is False
    assert outcome.bridge_failed is True
    assert "latency" in outcome.reason
    assert audit
    assert audit[0].event_type == "guardrail.loop_bridge_timeout"


def _exploding_detection(_engine, _payload, _def):
    raise RuntimeError("boom")


async def test_detection_mechanism_error_fails_open(monkeypatch):
    monkeypatch.setattr(li, "_detect_one", _exploding_detection)
    cfg = LoopInterceptConfig()
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail()], _event(), config=cfg)
    assert outcome.action == "pass"
    assert outcome.bridge_failed is True
    assert outcome.reason
    assert audit
    assert audit[0].event_type == "guardrail.loop_bridge_timeout"
    assert audit[0].payload["actor"] == "system"
    assert "timed out" in audit[0].payload["summary"]


# ---------------------------------------------------------------------------
# Summary-only audit payloads (no raw args/payloads)
# ---------------------------------------------------------------------------


async def test_audit_payloads_never_carry_raw_values():
    cfg = _cfg()
    outcome, audit = await run_loop_interception(CheckEngine(), [_guardrail(name="block-token")], _event(), config=cfg)
    assert outcome.action == "block"
    for record in audit:
        serialized = json.dumps(record.payload)
        assert _SECRET not in serialized
        assert "x-access-token" not in serialized
        assert record.payload["tool"] == "bash"
        assert record.payload["direction"] == "before"
        assert record.payload["actor"] == "system"
    assert audit[0].payload["guardrail"] == "block-token"
    assert "blocked" in audit[0].payload["summary"]
    assert "block-token" in audit[0].payload["summary"]
    assert audit[-1].event_type == "guardrail.loop_outcomes"


async def test_redact_audit_payload_summary_only():
    cfg = _cfg()
    policy = FieldRedactionPolicy(path="args.url", mode=FieldRedactionMode.TRANSFORM)
    gr = _guardrail(name="redact-url", action="redact", redaction=[policy.model_dump()])
    _, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    serialized = json.dumps(audit[0].payload)
    assert _SECRET not in serialized
    assert audit[0].payload["actor"] == "system"
    assert "redact-url" in audit[0].payload["summary"]
    assert audit[0].payload["summary"].startswith("Loop redacted")


# ---------------------------------------------------------------------------
# Callback server round-trip (localhost) + bridge client fail-open
# ---------------------------------------------------------------------------


async def test_callback_server_block_round_trip():
    server = li.LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="block-token")],
        _cfg(),
    )
    port = await server.start()
    try:
        # The callback server evaluates events on the running event loop, so the
        # blocking HTTP call must run in a worker thread (never block the loop).
        def _call() -> tuple[bool, dict | None, str]:
            client = BridgeClient(f"http://127.0.0.1:{port}", timeout=5.0)
            return client.decide_before("bash", _event()["args"])

        allowed, masked, action = await asyncio.to_thread(_call)
        assert allowed is False
        assert masked is None
        assert action == "block"
    finally:
        await server.close()


async def test_callback_server_redact_round_trip():
    policy = FieldRedactionPolicy(path="args.url", mode=FieldRedactionMode.TRANSFORM)
    gr = _guardrail(name="redact-url", action="redact", redaction=[policy.model_dump()])
    server = li.LoopInterceptCallbackServer(
        CheckEngine(),
        [gr],
        _cfg(),
    )
    port = await server.start()
    try:

        def _call() -> tuple[bool, dict | None, str]:
            client = BridgeClient(f"http://127.0.0.1:{port}", timeout=5.0)
            return client.decide_before("bash", _event()["args"])

        allowed, masked, action = await asyncio.to_thread(_call)
        assert allowed is True
        assert masked is not None
        assert action == "redact"
        assert _SECRET not in masked["url"]
    finally:
        await server.close()


async def test_callback_server_invokes_audit_sink():
    records: list[li.LoopInterceptAuditRecord] = []

    async def _sink(batch):
        records.extend(batch)

    server = li.LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail(name="block-token")],
        _cfg(),
        audit_sink=_sink,
    )
    port = await server.start()
    try:

        def _call() -> tuple[bool, dict | None, str]:
            client = BridgeClient(f"http://127.0.0.1:{port}", timeout=5.0)
            return client.decide_before("bash", _event()["args"])

        await asyncio.to_thread(_call)
        await asyncio.sleep(0.1)
        assert any(r.event_type == "guardrail.loop_blocked" for r in records)
    finally:
        await server.close()


def test_bridge_client_fails_open_on_unreachable_endpoint():
    client = BridgeClient("http://127.0.0.1:1", timeout=0.5)
    allowed, masked, _ = client.decide_before("bash", _event()["args"])
    assert allowed is True
    assert masked is None


def test_bridge_client_attaches_runtime_to_event_payload(monkeypatch):
    import farna.core.guardrails.sandbox_bridge as sb

    captured: dict = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return b'{"action":"pass","blocked":false}'

    def _fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(sb.urllib.request, "urlopen", _fake_urlopen)
    client = sb.BridgeClient("http://127.0.0.1:9", runtime="opencode@2.0.0")
    decision = client.notify("bash", {"command": "git status"}, "before")
    assert decision["action"] == "pass"
    assert captured["body"]["runtime"] == "opencode@2.0.0"
    assert captured["body"]["tool_name"] == "bash"
    assert sb.BridgeClient("http://127.0.0.1:9").runtime == sb.DEFAULT_RUNTIME


def test_bridge_client_source_reads_sandbox_script():
    source = bridge_client_source()
    assert "class BridgeClient" in source
    # The generated sandbox client reads the marker emitted by the wrapped
    # agent process. This protocol variable is intentionally unprefixed so the
    # stdlib-only script and its shell wrapper share the same contract.
    assert "FARNA_CONTROL_BRIDGE_EVENT" in source


async def test_callback_server_returns_pass_for_unknown_path():
    server = li.LoopInterceptCallbackServer(
        CheckEngine(),
        [_guardrail()],
        LoopInterceptConfig(),
    )
    port = await server.start()
    try:

        def _call() -> dict:
            client = BridgeClient(f"http://127.0.0.1:{port}", timeout=5.0)
            return client.notify("git push", _event()["args"], "before")

        decision = await asyncio.to_thread(_call)
        assert isinstance(decision, dict)
    finally:
        await server.close()


# ---------------------------------------------------------------------------
# Bridge CLI / --wrap mode (FARNA_CONTROL_BRIDGE_EVENT / FARNA_CONTROL_BRIDGE_BLOCKED)
# ---------------------------------------------------------------------------


class _FakeProc:
    """Fake subprocess whose stdout yields the given byte lines and records
    whether it was killed. Reproduces the Popen(stdout=PIPE) contract used by
    ``_wrap_command`` without requiring /bin/sh (Linux-only)."""

    def __init__(self, lines: list[bytes], *, wait_code: int = 0) -> None:
        self._lines = iter(lines)
        self._wait_code = wait_code
        self.killed = False
        self.closed = False

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        return next(self._lines)

    def close(self) -> None:
        self.closed = True

    def kill(self) -> None:
        self.killed = True

    def wait(self) -> int:
        return self._wait_code


def test_wrap_command_block_kills_child_and_emits_marker(monkeypatch, capsys):
    """A 'before' block decision from the Modulo side KILLS the wrapped child
    and writes a FARNA_CONTROL_BRIDGE_BLOCKED marker + non-zero exit (3)."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)

    # The Modulo side returns block for any intercepted before-call.
    monkeypatch.setattr(
        sb.BridgeClient,
        "decide_before",
        lambda self, tool, args: (False, None, "block"),
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 3
    assert proc.killed is True
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_BLOCKED:git push" in out


def test_wrap_command_allowed_event_passes_through(monkeypatch, capsys):
    """An allowed 'before' event (and any non-event stdout line) is echoed
    through unchanged; the child is NOT killed."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "before"}'
    proc = _FakeProc([b"agent says hello", event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(
        sb.BridgeClient,
        "decide_before",
        lambda self, tool, args: (True, None, "pass"),
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    out = capsys.readouterr().out
    assert "agent says hello" in out
    assert "FARNA_CONTROL_BRIDGE_BLOCKED" not in out


def test_wrap_command_bridge_failure_is_fail_open(monkeypatch, capsys):
    """A bridge failure (unreachable endpoint) during wrap NEVER blocks the
    command — the child runs to completion (best-effort fail-open)."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)

    # Unreachable endpoint -> BridgeClient.decide_before returns (True, None, ...)
    # fail-open (the real client already fails open; this proves the wrap path
    # does not kill the child when the bridge cannot be reached).
    client = sb.BridgeClient("http://127.0.0.1:1", timeout=0.2)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_BLOCKED" not in out


def test_wrap_command_redact_emits_redacted_marker(monkeypatch, capsys):
    """A redact decision emits a FARNA_CONTROL_BRIDGE_REDACTED line (masked args) and
    the child is allowed to proceed."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "https://x-access-token:ghp_aaaaaaaaaaaaaaaaaaaaaaaa@github.com/a/b.git"}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(
        sb.BridgeClient,
        "decide_before",
        lambda self, tool, args: (True, {"url": "https://REDACTED"}, "redact"),
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_REDACTED:" in out
    assert "REDACTED" in out


def test_notify_cli_exit_code_3_on_block(monkeypatch):
    """The ``--notify`` CLI returns exit code 3 on a block decision, 0 on pass."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "block", "blocked": True},
    )
    assert sb.main(["--notify", '{"tool_name": "git push", "args": {}, "direction": "before"}', "--endpoint", "x"]) == 3

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "pass", "blocked": False},
    )
    assert sb.main(["--notify", '{"tool_name": "git status", "args": {}, "direction": "before"}', "--endpoint", "x"]) == 0


def test_notify_cli_downgraded_block_exit_0(monkeypatch):
    """A ``block_on_guardrail: false`` downgrade (action=block, blocked=false)
    must NOT make the ``--notify`` CLI exit non-zero — the block is record-only."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "block", "blocked": False},
    )
    assert sb.main(["--notify", '{"tool_name": "git push", "args": {}, "direction": "before"}', "--endpoint", "x"]) == 0


def test_bridge_main_help_wrap_config_and_bad_json(monkeypatch, tmp_path, capsys):
    """The bridge CLI's non-notify branches: help, --wrap resolution, --config,
    and a malformed --notify payload (event {} -> still a dict, no crash)."""
    import farna.core.guardrails.sandbox_bridge as sb

    # No arguments: print help and exit 2 (no client is built beyond defaults).
    assert sb.main([]) == 2
    assert "usage" in capsys.readouterr().out.lower()

    calls: dict[str, object] = {}

    def _fake_wrap(command, client):
        calls["cmd"] = command
        return 0

    monkeypatch.setattr(sb, "_wrap_command", _fake_wrap)

    # --wrap with the ``--`` separator: the separator is stripped.
    assert sb.main(["--wrap", "--", "true"]) == 0
    assert calls["cmd"] == ["true"]

    # --wrap without a separator: the command passes through unchanged.
    assert sb.main(["--wrap", "true"]) == 0
    assert calls["cmd"] == ["true"]

    # --config: the client is built from the config file's patterns.
    cfg = tmp_path / "bridge.json"
    cfg.write_text('{"runtime": "opencode@9.9.9"}', encoding="utf-8")
    assert sb.main(["--config", str(cfg), "--wrap", "true"]) == 0

    # Malformed --notify JSON degrades to an empty event (a dict), so the
    # notify path still runs rather than crashing.
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "pass", "blocked": False},
    )
    assert sb.main(["--notify", "{bad json", "--endpoint", "x"]) == 0
    # A non-object JSON payload (an array) is refused with a clear error.
    assert sb.main(["--notify", "[]", "--endpoint", "x"]) == 2


def test_decide_before_honours_blocked_flag(monkeypatch):
    """``decide_before`` must refuse ONLY on an actual refusal (action=block AND
    blocked=true). A downgraded block (action=block, blocked=false) — the
    ``block_on_guardrail: false`` case — must be allowed (record-only)."""
    import farna.core.guardrails.sandbox_bridge as sb

    # blocked=true -> refuse.
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "block", "blocked": True},
    )
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    allowed, _masked, action = client.decide_before("bash", {"url": "x"})
    assert allowed is False
    assert action == "block"

    # blocked=false (block_on_guardrail: false downgrade) -> allowed, record-only.
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "block", "blocked": False},
    )
    allowed, _masked, action = client.decide_before("bash", {"url": "x"})
    assert allowed is True
    assert action == "block"


def test_wrap_command_downgraded_block_does_not_kill(monkeypatch, capsys):
    """A ``block_on_guardrail: false`` downgrade (action=block, blocked=false)
    must NOT kill the wrapped child — the call proceeds (record-only)."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    # The Modulo side downgrades the block (blocked=false) for this before-call.
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "block", "blocked": False},
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_BLOCKED" not in out


def test_wrap_command_empty_argv_guard_runs_before_launch(monkeypatch, capsys):
    """An empty argv is refused with exit 2 BEFORE any child is launched —
    the guard must stay ahead of the spawn path."""
    import farna.core.guardrails.sandbox_bridge as sb

    launched = False

    def _recording_popen(*args, **kwargs):
        nonlocal launched
        launched = True
        raise AssertionError("Popen must not be called for an empty argv")

    monkeypatch.setattr(sb.subprocess, "Popen", _recording_popen)
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command([], client)

    assert code == 2
    assert launched is False
    err = capsys.readouterr().err
    assert "--wrap requires a command" in err


def test_wrap_command_launches_exactly_the_shaped_argv(monkeypatch):
    """The orchestrator shapes argv inline (``/bin/sh -c "<joined argv>"``)
    and the launcher execs exactly that fixed list — never shell=True."""
    import farna.core.guardrails.sandbox_bridge as sb

    captured: dict = {}

    def _recording_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeProc([], wait_code=0)

    monkeypatch.setattr(sb.subprocess, "Popen", _recording_popen)
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push", "--set-upstream", "origin main"], client)

    assert code == 0
    assert captured["args"] == ["/bin/sh", "-c", "git push --set-upstream origin main"]
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["stdout"] is sb.subprocess.PIPE
    assert captured["kwargs"]["stderr"] is sb.subprocess.STDOUT


def test_spawn_and_collect_launch_failure_is_fail_closed(monkeypatch, capsys):
    """An OSError from the launch reports the error and returns 1 — the
    wrapper never proceeds without a child (fail-closed)."""
    import farna.core.guardrails.sandbox_bridge as sb

    def _failing_popen(*args, **kwargs):
        raise OSError("No such file or directory")

    monkeypatch.setattr(sb.subprocess, "Popen", _failing_popen)
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["definitely-missing-command"], client)

    assert code == 1
    err = capsys.readouterr().err
    assert "failed to start wrapped command" in err


def test_spawn_and_collect_missing_stdout_fails_closed(monkeypatch):
    """A child started without a stdout stream raises instead of running with
    no event interception (collection failure is fail-closed)."""
    import farna.core.guardrails.sandbox_bridge as sb

    class _NoStdoutProc:
        stdout = None

    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: _NoStdoutProc())
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    with pytest.raises(RuntimeError, match="without a stdout stream"):
        sb._wrap_command(["git", "push"], client)


def test_wrap_command_malformed_event_forwards_empty_tool(monkeypatch, capsys):
    """A malformed event payload (invalid JSON) is treated as an empty event:
    forwarded with an empty tool name, fail-open, and never echoed to stdout."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b"FARNA_CONTROL_BRIDGE_EVENT: {broken json"
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    seen: list[tuple[str, dict]] = []

    def _record_decide(self, tool, args):
        seen.append((tool, args))
        return True, None, "pass"

    monkeypatch.setattr(sb.BridgeClient, "decide_before", _record_decide)

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    assert seen == [("", {})]
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_EVENT" not in out


def test_wrap_command_after_event_notifies_and_continues(monkeypatch, capsys):
    """An 'after' event is reported via ``notify_after`` (never ``decide_before``)
    and the child continues — the event line is never echoed to stdout."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "after", "result_summary": "pushed ok"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    decided: list[tuple[str, dict]] = []
    notified: list[tuple[str, dict, str]] = []

    def _record_decide(self, tool, args):
        decided.append((tool, args))
        return True, None, "pass"

    def _record_after(self, tool, args, summary):
        notified.append((tool, args, summary))
        return {}

    monkeypatch.setattr(sb.BridgeClient, "decide_before", _record_decide)
    monkeypatch.setattr(sb.BridgeClient, "notify_after", _record_after)

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    assert decided == []
    assert notified == [("git push", {"url": "x"}, "pushed ok")]
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_EVENT" not in out


def test_wrap_command_non_dict_event_is_ignored(monkeypatch, capsys):
    """A well-formed JSON event that is not an object (e.g. a list) is treated
    as no event: nothing is forwarded or echoed, the child continues."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b"FARNA_CONTROL_BRIDGE_EVENT: [1, 2, 3]"
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    decided: list[tuple[str, dict]] = []

    def _record_decide(self, tool, args):
        decided.append((tool, args))
        return True, None, "pass"

    monkeypatch.setattr(sb.BridgeClient, "decide_before", _record_decide)

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == 0
    assert proc.killed is False
    assert decided == []
    out = capsys.readouterr().out
    assert "FARNA_CONTROL_BRIDGE_EVENT" not in out


def test_load_config_resolves_runtime(tmp_path, monkeypatch):
    """``_load_config`` resolves the runtime from the config file and falls
    back to the default when the field is absent/malformed."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.chdir(tmp_path)

    assert sb._load_config(None) == {"runtime": sb.DEFAULT_RUNTIME}
    assert sb._load_config(str(tmp_path / "missing.json")) == {"runtime": sb.DEFAULT_RUNTIME}

    cfg_file = tmp_path / "bridge.json"
    cfg_file.write_text(json.dumps({"runtime": "opencode@1.2.3"}), encoding="utf-8")
    assert sb._load_config(str(cfg_file)) == {"runtime": "opencode@1.2.3"}

    bad_file = tmp_path / "bad.json"
    bad_file.write_text("not json", encoding="utf-8")
    assert sb._load_config(str(bad_file)) == {"runtime": sb.DEFAULT_RUNTIME}

    empty_runtime_file = tmp_path / "empty-runtime.json"
    empty_runtime_file.write_text(json.dumps({"runtime": ""}), encoding="utf-8")
    assert sb._load_config(str(empty_runtime_file)) == {"runtime": sb.DEFAULT_RUNTIME}

    non_str_runtime_file = tmp_path / "non-str-runtime.json"
    non_str_runtime_file.write_text(json.dumps({"runtime": 12}), encoding="utf-8")
    assert sb._load_config(str(non_str_runtime_file)) == {"runtime": sb.DEFAULT_RUNTIME}


# ---------------------------------------------------------------------------
# _consume_future — cancelled + exception paths
# ---------------------------------------------------------------------------


def test_consume_future_cancelled():
    """Cancelled futures are silently consumed."""
    loop = asyncio.new_event_loop()
    try:
        f = loop.create_future()
        f.cancel()
        li._consume_future(f)
        assert f.cancelled()
    finally:
        loop.close()


def test_consume_future_exception():
    """Exception retrieval prevents 'never awaited' warnings."""
    loop = asyncio.new_event_loop()
    try:
        f = loop.create_future()
        f.set_exception(RuntimeError("boom"))
        li._consume_future(f)
        assert f.done()
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# _redaction_policies — invalid policy guard
# ---------------------------------------------------------------------------


def test_redaction_policies_skips_invalid():
    """Invalid redaction policy configs are logged and skipped."""
    gr = _guardrail(name="bad-redact", action="redact", redaction=[{"bad": "config"}])
    policies, names = li._redaction_policies([gr])
    assert policies == []
    assert "bad-redact" in names


def test_redaction_policies_skips_non_redact():
    """Non-redact guardrails are skipped entirely."""
    gr_block = _guardrail(name="block", action="block")
    gr_warn = _guardrail(name="warn", action="warn")
    policies, names = li._redaction_policies([gr_block, gr_warn])
    assert policies == []
    assert names == ""


# ---------------------------------------------------------------------------
# _evaluate_event — CancelledError + generic exception
# ---------------------------------------------------------------------------


def _descriptor():
    return build_action_descriptor(
        seam="loop",
        runtime="opencode@1.2.3",
        tool="bash",
        args={"command": "git push origin main"},
        direction="before",
    )


async def test_evaluate_event_cancelled_error_propagates():
    """CancelledError must propagate (not swallowed)."""

    async def _cancelled(engine, payload, check_def, timeout_seconds):
        raise asyncio.CancelledError

    with patch.object(li, "_detect_one_bounded", _cancelled), pytest.raises(asyncio.CancelledError):
        await li._evaluate_event(CheckEngine(), [_guardrail()], _descriptor(), "", 1.0)


async def test_evaluate_event_generic_exception_returns_error():
    """A generic detection error returns mechanism_error and marks errored."""

    async def _boom(engine, payload, check_def, timeout_seconds):
        raise RuntimeError("det failed")

    with patch.object(li, "_detect_one_bounded", _boom):
        result = await li._evaluate_event(CheckEngine(), [_guardrail()], _descriptor(), "", 1.0)
    assert not result.fired
    assert result.mechanism_error is not None
    assert "RuntimeError" in result.mechanism_error
    assert result.outcomes[0].outcome is GuardrailEventOutcome.ERRORED


# ---------------------------------------------------------------------------
# run_loop_interception — pass at end (no warn/block/redact)
# ---------------------------------------------------------------------------


async def test_pass_when_no_guardrail_fires():
    """A tool call that matches patterns but no guardrail fires returns pass."""
    # Use a guardrail that won't match the event
    gr = _guardrail(name="non-match", pattern=r"zzz_nomatch")
    cfg = _cfg()
    outcome, audit = await run_loop_interception(CheckEngine(), [gr], _event(), config=cfg)
    assert outcome.action == "pass"
    assert audit[-1].event_type == "guardrail.loop_outcomes"
    assert audit[-1].payload["evaluated_no_match"] == 1


# ---------------------------------------------------------------------------
# LoopInterceptCallbackServer — port before start
# ---------------------------------------------------------------------------


def test_port_returns_none_before_start():
    """port property returns None when server hasn't started."""
    server = li.LoopInterceptCallbackServer(CheckEngine(), [], LoopInterceptConfig())
    assert server.port is None


# ---------------------------------------------------------------------------
# LoopInterceptCallbackServer — close without start
# ---------------------------------------------------------------------------


async def test_close_without_start_is_noop():
    """close() is idempotent when server was never started."""
    server = li.LoopInterceptCallbackServer(CheckEngine(), [], LoopInterceptConfig())
    await server.close()
    assert server._server is None


# ---------------------------------------------------------------------------
# _spawn_audit — no event loop
# ---------------------------------------------------------------------------


def test_spawn_audit_returns_when_no_loop():
    """_spawn_audit silently returns when the server has no event loop."""
    server = li.LoopInterceptCallbackServer(CheckEngine(), [], LoopInterceptConfig())
    server.loop = None
    server._spawn_audit([li.LoopInterceptAuditRecord("test", {})])
    # No task was created because loop is None
    assert not server._background_tasks


# ---------------------------------------------------------------------------
# _run_audit — no sink configured
# ---------------------------------------------------------------------------


async def test_run_audit_raises_when_no_sink():
    """_run_audit raises RuntimeError when audit_sink is None."""
    server = li.LoopInterceptCallbackServer(CheckEngine(), [], LoopInterceptConfig())
    with patch("farna.core.guardrails.loop_intercept._log") as mock_log:
        await server._run_audit([li.LoopInterceptAuditRecord("test", {})])
    # Should log the exception
    mock_log.exception.assert_called()


async def test_run_audit_catches_sink_exception():
    """_run_audit catches and logs exceptions from the audit sink."""

    async def _failing_sink(records):
        raise RuntimeError("sink failed")

    server = li.LoopInterceptCallbackServer(CheckEngine(), [], LoopInterceptConfig(), audit_sink=_failing_sink)
    with patch("farna.core.guardrails.loop_intercept._log") as mock_log:
        await server._run_audit([li.LoopInterceptAuditRecord("test", {})])
    mock_log.exception.assert_called()


# ---------------------------------------------------------------------------
# _coerce_uuid
# ---------------------------------------------------------------------------


def test_coerce_uuid_valid_string():
    uid = uuid.uuid4()
    assert li._coerce_uuid(str(uid)) == uid


def test_coerce_uuid_invalid_string():
    assert li._coerce_uuid("not-a-uuid") is None


def test_coerce_uuid_none():
    assert li._coerce_uuid(None) is None


def test_coerce_uuid_passthrough():
    uid = uuid.uuid4()
    assert li._coerce_uuid(uid) == uid


# ---------------------------------------------------------------------------
# load_loop_intercept_guardrails
# ---------------------------------------------------------------------------


async def test_load_guardrails_returns_empty_when_no_factory():
    result = await li.load_loop_intercept_guardrails(None, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
    assert result == []


async def test_load_guardrails_returns_empty_when_invalid_ids():
    result = await li.load_loop_intercept_guardrails(MagicMock(), org_id="bad", pipeline_id="bad")
    assert result == []


async def test_load_guardrails_filters_to_loop_point_and_returns_definitions():
    from unittest.mock import AsyncMock

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def begin(self):
            return _Tx()

    loop_def = _guardrail(name="loop-rule", interception_point="loop")
    input_def = _guardrail(name="input-rule", interception_point="input")
    with (
        patch("farna.db.rls.set_rls_org", AsyncMock()),
        patch("farna.db.crud.guardrail_config.load_pipeline_guardrail_rows", AsyncMock(return_value=[object(), object()])),
        patch("farna.core.guardrails.to_engine_definition", side_effect=[loop_def, input_def]),
    ):
        defs = await li.load_loop_intercept_guardrails(_Session, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
    assert [d.name for d in defs] == ["loop-rule"]


async def test_load_guardrails_returns_empty_on_exception():
    async def _failing_factory():
        raise RuntimeError("db down")

    class _Ctx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    factory = MagicMock(return_value=_Ctx())
    # The try/except in load_loop_intercept_guardrails catches the error
    with patch("farna.core.guardrails.loop_intercept._log"):
        result = await li.load_loop_intercept_guardrails(factory, org_id=uuid.uuid4(), pipeline_id=uuid.uuid4())
    assert result == []


# ---------------------------------------------------------------------------
# persist_loop_interception_audit
# ---------------------------------------------------------------------------


async def test_persist_audit_returns_when_no_factory():
    # Should return without error when no factory is provided
    result = await li.persist_loop_interception_audit(None, org_id=uuid.uuid4(), run_id=uuid.uuid4(), node_id="n1", records=[])
    assert result is None


async def test_persist_audit_returns_when_no_records():
    result = await li.persist_loop_interception_audit(MagicMock(), org_id=uuid.uuid4(), run_id=uuid.uuid4(), node_id="n1", records=[])
    assert result is None


async def test_persist_audit_returns_when_invalid_ids():
    result = await li.persist_loop_interception_audit(MagicMock(), org_id="bad", run_id="bad", node_id="n1", records=[li.LoopInterceptAuditRecord("test", {})])
    assert result is None


async def test_persist_audit_catches_exception():
    async def _failing_factory():
        raise RuntimeError("db down")

    class _Ctx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    factory = MagicMock(return_value=_Ctx())
    with patch("farna.core.guardrails.loop_intercept._log") as mock_log:
        await li.persist_loop_interception_audit(
            factory,
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            node_id="n1",
            records=[li.LoopInterceptAuditRecord("test", {"tool": "x"})],
        )
    # Exception was logged, not raised
    mock_log.exception.assert_called()


# ---------------------------------------------------------------------------
# FAR-1694 S2 — escalate bridge protocol (refuse + typed marker + exit code)
# ---------------------------------------------------------------------------


def _escalate_decision(guardrail: str = "gr-esc", reason: str = "needs a human") -> dict:
    return {"action": "escalate", "blocked": True, "guardrail": guardrail, "reason": reason}


def test_bridge_client_source_ships_escalate_protocol():
    """The sandbox-side source written by ``bridge_client_source`` carries the
    escalate marker + decision handling (single source of truth)."""
    source = bridge_client_source()
    assert "FARNA_CONTROL_BRIDGE_ESCALATED" in source
    assert "ESCALATED_EXIT_CODE" in source
    assert '"escalate"' in source


def test_decide_before_escalate_always_refuses(monkeypatch):
    """An ``escalate`` decision is a refusal regardless of the ``blocked`` flag —
    escalate has no record-only downgrade."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": {"action": "escalate", "blocked": False},
    )
    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    allowed, masked, action = client.decide_before("bash", {"url": "x"})
    assert allowed is False
    assert masked is None
    assert action == "escalate"


def test_wrap_command_escalate_kills_child_and_emits_typed_marker(monkeypatch, capsys):
    """An ``escalate`` decision kills the wrapped child, emits a
    ``FARNA_CONTROL_BRIDGE_ESCALATED:<json>`` marker carrying the escalation context,
    and exits with the dedicated escalate exit code (distinct from block)."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {"url": "x"}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": _escalate_decision(),
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == sb.ESCALATED_EXIT_CODE
    assert sb.ESCALATED_EXIT_CODE != sb.BLOCKED_EXIT_CODE
    assert proc.killed is True
    out = capsys.readouterr().out
    assert sb.ESCALATED_MARKER in out
    payload = json.loads(out.split(sb.ESCALATED_MARKER, 1)[1].strip())
    assert payload["tool"] == "git push"
    assert payload["direction"] == "before"
    assert payload["guardrail"] == "gr-esc"
    assert payload["reason"] == "needs a human"
    # An args fingerprint is recorded for evidence — never the raw args.
    assert payload["args_sha256"]
    assert "url" not in payload


def test_wrap_command_escalate_leaves_no_blocked_marker(monkeypatch, capsys):
    """An escalate must not masquerade as a block (no BLOCKED marker on stdout)."""
    import farna.core.guardrails.sandbox_bridge as sb

    event_line = b'FARNA_CONTROL_BRIDGE_EVENT: {"tool_name": "git push", "args": {}, "direction": "before"}'
    proc = _FakeProc([event_line], wait_code=0)
    monkeypatch.setattr(sb.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": _escalate_decision(),
    )

    client = sb.BridgeClient("http://127.0.0.1:9", timeout=0.5)
    code = sb._wrap_command(["git", "push"], client)

    assert code == sb.ESCALATED_EXIT_CODE
    out = capsys.readouterr().out
    assert sb.BLOCKED_MARKER not in out


def test_notify_cli_escalate_emits_marker_and_exit_4(monkeypatch, capsys):
    """The ``--notify`` CLI emits the escalate marker and exits with the
    dedicated escalate code."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": _escalate_decision(),
    )
    code = sb.main(["--notify", '{"tool_name": "git push", "args": {}, "direction": "before"}', "--endpoint", "x"])
    assert code == sb.ESCALATED_EXIT_CODE
    out = capsys.readouterr().out
    assert sb.ESCALATED_MARKER in out


def test_parse_bridge_escalation_marker_round_trip():
    """A marker emitted by the bridge parses back to a typed payload."""
    import farna.core.guardrails.sandbox_bridge as sb

    marker_line = sb.ESCALATED_MARKER + json.dumps(
        {
            "tool": "git push",
            "direction": "before",
            "guardrail": "gr-esc",
            "reason": "needs a human",
            "args_sha256": "abc123",
        }
    )
    parsed = li.parse_bridge_escalation_marker(f"agent output\n{marker_line}\nmore output\n")
    assert parsed is not None
    assert parsed.tool_name == "git push"
    assert parsed.direction == "before"
    assert parsed.guardrail == "gr-esc"
    assert parsed.reason == "needs a human"
    assert parsed.args_sha256 == "abc123"
    assert "git push" in parsed.describe()
    assert "gr-esc" in parsed.describe()


def test_parse_bridge_escalation_marker_absent_or_malformed():
    """Absent, empty, malformed, and non-dict payloads parse to None."""
    assert li.parse_bridge_escalation_marker("") is None
    assert li.parse_bridge_escalation_marker("nothing to see here") is None
    assert li.parse_bridge_escalation_marker(li.BRIDGE_ESCALATED_MARKER) is None
    assert li.parse_bridge_escalation_marker(li.BRIDGE_ESCALATED_MARKER + "   ") is None
    assert li.parse_bridge_escalation_marker(li.BRIDGE_ESCALATED_MARKER + "{broken json") is None
    assert li.parse_bridge_escalation_marker(li.BRIDGE_ESCALATED_MARKER + "[1, 2, 3]") is None


def test_parse_bridge_escalation_marker_takes_the_last_marker():
    """When several markers appear, the LAST one wins (the stopping event)."""
    first = li.BRIDGE_ESCALATED_MARKER + json.dumps({"tool": "first"})
    second = li.BRIDGE_ESCALATED_MARKER + json.dumps({"tool": "second"})
    parsed = li.parse_bridge_escalation_marker(f"{first}\n{second}\n")
    assert parsed is not None
    assert parsed.tool_name == "second"


def test_bridge_escalation_describe_omits_empty_optional_fields():
    """``describe`` omits guardrail/direction/reason when they are empty.

    A bare escalation (all three optional fields blank) still yields a usable
    summary string, exercising the false arm of each of the three guards.
    """
    bare = li.BridgeEscalation(tool_name="git push", direction="", guardrail="", reason="", args_sha256="h")
    assert bare.describe() == "tool='git push'"


def test_args_sha256_falls_back_to_empty_on_unserialisable_args():
    """The args fingerprint is best-effort: an unserialisable (circular) args
    dict hashes the empty string rather than raising (FAR-1694 S2)."""
    import hashlib

    import farna.core.guardrails.sandbox_bridge as sb

    circular: dict = {}
    circular["self"] = circular
    # ``json.dumps`` raises ValueError ("Circular reference detected") for the
    # cycle, so the helper falls back to hashing the empty string.
    assert sb._args_sha256(circular) == hashlib.sha256(b"").hexdigest()


def test_notify_cli_escalate_preserves_the_event_direction(monkeypatch, capsys):
    """An after-direction escalation is labelled ``after`` in the marker payload.

    ``_escalation_payload`` must stamp the event's ACTUAL direction, not a
    hardcoded ``before`` — otherwise a ``--notify direction=after`` escalation
    is mislabelled (review finding 2, FAR-1694 S2)."""
    import farna.core.guardrails.sandbox_bridge as sb

    monkeypatch.setattr(
        sb.BridgeClient,
        "notify",
        lambda self, tool, args, direction, result_summary="": _escalate_decision(),
    )
    code = sb.main(["--notify", '{"tool_name": "git push", "args": {}, "direction": "after"}', "--endpoint", "x"])
    assert code == sb.ESCALATED_EXIT_CODE
    out = capsys.readouterr().out
    payload = json.loads(out.split(sb.ESCALATED_MARKER, 1)[1].strip())
    assert payload["direction"] == "after"


def test_escalation_channel_is_documented_as_untrusted():
    """The S2 escalation channel is stdout and thus agent-forgeable; every
    definition point must say so and defer authentication to S3 (review
    finding 1). Guards against the warning silently rotting away."""
    source = bridge_client_source()
    assert "UNTRUSTED CHANNEL" in source
    assert "authenticate" in source
    marker_doc = li.parse_bridge_escalation_marker.__doc__ or ""
    assert "UNTRUSTED" in marker_doc
    bridge_escalation_doc = li.BridgeEscalation.__doc__ or ""
    assert "UNTRUSTED CHANNEL" in bridge_escalation_doc
