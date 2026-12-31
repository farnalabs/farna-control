"""Unit tests for the pure OpenCode trace config helpers (FAR-3764)."""

from __future__ import annotations

import json

import pytest

from farna.core.opencode_trace_config import (
    OPENCODE_TRACE_PLUGIN_SPEC,
    AgentTracePayload,
    AgentTraceUnavailableError,
    OpenCodeTraceConfigError,
    attempt_suffix_from_attempt_key,
    build_agent_trace_tags,
    build_opencode_trace_config,
    node_supports_opencode_trace,
)

_TAGS = ("farna:run_id=run-1", "farna:node_id=node-1", "farna:attempt=2")


def test_build_trace_config_appends_plugin_with_exact_tags() -> None:
    result = build_opencode_trace_config(None, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS)
    parsed = json.loads(result)
    assert parsed == {"plugin": [[OPENCODE_TRACE_PLUGIN_SPEC, {"tags": list(_TAGS)}]]}


def test_build_trace_config_preserves_existing_content_and_other_plugins() -> None:
    existing = json.dumps(
        {
            "provider": {"opencode": {"options": {"baseURL": "http://broker/opencode/v1", "apiKey": "tok"}}},
            "plugin": ["other-plugin", ["third-plugin", {"option": 1}]],
        }
    )
    parsed = json.loads(build_opencode_trace_config(existing, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS))
    assert parsed["provider"]["opencode"]["options"]["baseURL"] == "http://broker/opencode/v1"
    assert parsed["plugin"][0] == "other-plugin"
    assert parsed["plugin"][1] == ["third-plugin", {"option": 1}]
    assert parsed["plugin"][2] == [OPENCODE_TRACE_PLUGIN_SPEC, {"tags": list(_TAGS)}]


def test_build_trace_config_is_idempotent() -> None:
    first = build_opencode_trace_config(None, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS)
    second = build_opencode_trace_config(first, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS)
    assert second == first


def test_build_trace_config_updates_existing_entry_and_keeps_other_options() -> None:
    existing = json.dumps({"plugin": [[OPENCODE_TRACE_PLUGIN_SPEC, {"debug": True, "tags": ["stale"]}]]})
    parsed = json.loads(build_opencode_trace_config(existing, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS))
    assert parsed["plugin"] == [[OPENCODE_TRACE_PLUGIN_SPEC, {"debug": True, "tags": list(_TAGS)}]]


def test_build_trace_config_collapses_duplicate_plugin_entries() -> None:
    existing = json.dumps({"plugin": [OPENCODE_TRACE_PLUGIN_SPEC, [OPENCODE_TRACE_PLUGIN_SPEC, {"x": 1}]]})
    parsed = json.loads(build_opencode_trace_config(existing, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS))
    assert len(parsed["plugin"]) == 1
    assert parsed["plugin"][0][0] == OPENCODE_TRACE_PLUGIN_SPEC


@pytest.mark.parametrize("invalid", ["{not json", "[]", json.dumps({"plugin": "not-a-list"})])
def test_build_trace_config_rejects_invalid_existing_content(invalid: str) -> None:
    with pytest.raises(OpenCodeTraceConfigError):
        build_opencode_trace_config(invalid, OPENCODE_TRACE_PLUGIN_SPEC, _TAGS)


def test_build_trace_config_rejects_empty_tags_and_plugin_spec() -> None:
    with pytest.raises(OpenCodeTraceConfigError):
        build_opencode_trace_config(None, OPENCODE_TRACE_PLUGIN_SPEC, ())
    with pytest.raises(OpenCodeTraceConfigError):
        build_opencode_trace_config(None, "   ", _TAGS)


def test_build_agent_trace_tags_exact_values() -> None:
    assert build_agent_trace_tags(run_id="r1", node_id="n1", attempt_number="3") == (
        "farna:run_id=r1",
        "farna:node_id=n1",
        "farna:attempt=3",
    )


def test_build_agent_trace_tags_rejects_empty_value() -> None:
    with pytest.raises(AgentTraceUnavailableError):
        build_agent_trace_tags(run_id="", node_id="n1", attempt_number="1")


def test_attempt_suffix_from_attempt_key_uses_shared_parser() -> None:
    assert attempt_suffix_from_attempt_key("run:r1:node:n1:7") == "7"


def test_attempt_suffix_rejects_missing_or_malformed_key() -> None:
    with pytest.raises(AgentTraceUnavailableError):
        attempt_suffix_from_attempt_key(None)
    with pytest.raises(AgentTraceUnavailableError):
        attempt_suffix_from_attempt_key("not-an-attempt-key")


def test_node_supports_opencode_trace_determines_harness() -> None:
    supported, _reason = node_supports_opencode_trace({"template_id": "opencode"}, "llm")
    assert supported is True
    supported, _reason = node_supports_opencode_trace({"agent_commands": ["opencode run --auto"]}, "llm")
    assert supported is True
    supported, _reason = node_supports_opencode_trace({"template_id": "custom", "agent_command": "opencode run --auto"}, "llm")
    assert supported is True
    supported, _reason = node_supports_opencode_trace({"harness": "opencodev1", "template_id": "custom"}, "llm")
    assert supported is True
    supported, _reason = node_supports_opencode_trace({"template_id": "opencode"}, "script")
    assert supported is False
    supported, _reason = node_supports_opencode_trace({"harness": "claudecode", "template_id": "opencode"}, "llm")
    assert supported is False
    supported, _reason = node_supports_opencode_trace({"template_id": "custom", "agent_commands": ["python3 main.py"]}, "llm")
    assert supported is False


def test_agent_trace_payload_repr_hides_credentials() -> None:
    payload = AgentTracePayload(
        base_url="https://langfuse.example.com",
        public_key="pk-lf-secret-public",
        secret_key="sk-lf-super-secret",
        tags=_TAGS,
    )
    rendered = repr(payload)
    assert "pk-lf-secret-public" not in rendered
    assert "sk-lf-super-secret" not in rendered
    assert "farna:run_id=run-1" in rendered


def test_agent_trace_unavailable_error_maps_to_config_error() -> None:
    assert AgentTraceUnavailableError("x").error_code == "config.error"
