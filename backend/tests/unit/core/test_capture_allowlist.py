"""Capture contract tests for the closed observation allowlist (OBS-01)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from farna.capture.contract import (
    CAPTURE_CLASSES,
    CAPTURE_SCHEMA_VERSION,
    FORBIDDEN_FIELD_CATEGORIES,
    CaptureForbiddenFieldError,
    CaptureValidationError,
    UnknownCaptureClassError,
    capture_allowlist_schema,
    validate_capture_payload,
)
from farna.db.models.observation_capture import CAPTURE_CLASS_VALUES

_ALLOWED_PAYLOADS: dict[str, dict[str, Any]] = {
    "configuration_snapshot": {
        "snapshot_id": "00000000-0000-0000-0000-0000000000b1",
        "pipeline_id": "00000000-0000-0000-0000-0000000000a1",
        "contract_version": "1",
        "content_hash": "a" * 64,
        "node_count": 2,
        "provenance": "observed",
        "configuration": {
            "environment_profile_id": "00000000-0000-0000-0000-0000000000e1",
            "default_autonomy_level": "manual_approval",
            "max_autonomy_level": "fully_autonomous",
            "trigger_type": "manual",
            "execution_origin": "dispatched",
        },
    },
    "governance_event": {
        "event_id": "evt-1",
        "event_type": "run.started",
        "run_id": "run-1",
        "actor_id": "actor-1",
        "resource_type": "run",
        "resource_id": "run-1",
        "sequence": 1,
        "occurred_at": "2026-12-15T09:00:00Z",
        "provenance": "attested",
    },
    "tool_call_metadata": {
        "call_id": "call-1",
        "run_id": "run-1",
        "node_id": "node-1",
        "tool_name": "read_file",
        "status": "ok",
        "started_at": "2026-12-15T09:00:00Z",
        "ended_at": "2026-12-15T09:00:01Z",
        "duration_ms": 1000,
        "error_code": "",
        "argument_keys": ["path"],
        "provenance": "reported",
    },
    "model_call_metadata": {
        "call_id": "call-2",
        "run_id": "run-1",
        "node_id": "node-1",
        "requested_model_class": "builder",
        "served_model_id": "provider/model-a",
        "model_identity_provenance": "observed",
        "endpoint_profile": "direct",
        "status": "ok",
        "started_at": "2026-12-15T09:00:00Z",
        "ended_at": "2026-12-15T09:00:02Z",
        "duration_ms": 2000,
        "input_tokens": 10,
        "output_tokens": 20,
        "total_tokens": 30,
        "cost_usd": 0.25,
        "provenance": "observed",
    },
    "approval": {
        "approval_id": "approval-1",
        "run_id": "run-1",
        "review_id": "review-1",
        "gate_id": "gate-1",
        "decision": "approved",
        "actor_id": "actor-1",
        "decided_at": "2026-12-15T09:05:00Z",
        "provenance": "attested",
    },
    "policy_decision": {
        "decision_id": "decision-1",
        "run_id": "run-1",
        "node_id": "node-1",
        "policy_id": "policy-1",
        "policy_version": 1,
        "action": "block",
        "decided_at": "2026-12-15T09:00:03Z",
        "evidence_ref": "check-result-1",
        "provenance": "attested",
    },
}

_FORBIDDEN_FIELD_CASES = [
    ("reasoning", "raw_reasoning"),
    ("chain_of_thought", "raw_reasoning"),
    ("raw_reasoning_trace", "raw_reasoning"),
    ("agent_memory", "memory"),
    ("memory_state", "memory"),
    ("private_state", "private_state"),
    ("runtime_state_blob", "private_state"),
    ("system_prompt", "private_state"),
]


def test_capture_schema_is_closed_allowlist() -> None:
    schema = capture_allowlist_schema()
    assert schema["schema_version"] == CAPTURE_SCHEMA_VERSION
    assert set(schema["classes"]) == set(CAPTURE_CLASSES)
    for record_class, class_schema in schema["classes"].items():
        assert class_schema["additionalProperties"] is False, record_class
        assert set(class_schema["properties"]) == set(_ALLOWED_PAYLOADS[record_class])
    configuration_schema = schema["classes"]["configuration_snapshot"]["properties"]["configuration"]
    assert configuration_schema["additionalProperties"] is False
    assert set(schema["forbidden_field_categories"]) == {"raw_reasoning", "memory", "private_state"}
    for category, terms in FORBIDDEN_FIELD_CATEGORIES.items():
        assert terms, category
    assert json.dumps(schema)


def test_capture_class_vocabulary_matches_persistence_model() -> None:
    assert set(CAPTURE_CLASSES) == set(CAPTURE_CLASS_VALUES)


@pytest.mark.parametrize("record_class", CAPTURE_CLASSES)
def test_capture_allowlist_accepts_permitted_metadata(record_class: str) -> None:
    payload = _ALLOWED_PAYLOADS[record_class]
    validated = validate_capture_payload(record_class, payload)
    assert validated == payload
    assert validated is not payload


def test_capture_validation_returns_a_deep_copy() -> None:
    payload = json.loads(json.dumps(_ALLOWED_PAYLOADS["configuration_snapshot"]))
    validated = validate_capture_payload("configuration_snapshot", payload)
    payload["configuration"]["trigger_type"] = "webhook"
    assert validated["configuration"]["trigger_type"] == "manual"


@pytest.mark.parametrize(("field_name", "expected_category"), _FORBIDDEN_FIELD_CASES)
def test_capture_allowlist_rejects_forbidden_fields(field_name: str, expected_category: str) -> None:
    payload = dict(_ALLOWED_PAYLOADS["governance_event"])
    payload[field_name] = "forbidden value"
    with pytest.raises(CaptureForbiddenFieldError) as exc_info:
        validate_capture_payload("governance_event", payload)
    error = exc_info.value
    assert error.record_class == "governance_event"
    assert error.field_path == f"payload.{field_name}"
    assert error.category == expected_category


def test_capture_allowlist_rejects_raw_reasoning_memory_and_private_state_fields() -> None:
    for field_name, expected_category in _FORBIDDEN_FIELD_CASES:
        payload = dict(_ALLOWED_PAYLOADS["governance_event"])
        payload[field_name] = "forbidden value"
        with pytest.raises(CaptureForbiddenFieldError) as exc_info:
            validate_capture_payload("governance_event", payload)
        assert exc_info.value.category == expected_category


def test_capture_allowlist_rejects_forbidden_fields_nested_in_configuration() -> None:
    payload = {
        "snapshot_id": "s1",
        "configuration": {"trigger_type": "manual", "reasoning": "private thoughts"},
    }
    with pytest.raises(CaptureForbiddenFieldError) as exc_info:
        validate_capture_payload("configuration_snapshot", payload)
    assert exc_info.value.field_path == "payload.configuration.reasoning"
    assert exc_info.value.category == "raw_reasoning"


def test_capture_allowlist_rejects_forbidden_fields_nested_in_lists() -> None:
    payload = {
        "call_id": "call-1",
        "argument_keys": ["path"],
        "extra": [{"memory": "remembered"}],
    }
    with pytest.raises(CaptureForbiddenFieldError) as exc_info:
        validate_capture_payload("tool_call_metadata", payload)
    assert exc_info.value.field_path == "payload.extra[0].memory"
    assert exc_info.value.category == "memory"


def test_capture_allowlist_rejects_unlisted_fields() -> None:
    payload = dict(_ALLOWED_PAYLOADS["approval"])
    payload["unexpected"] = "value"
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("approval", payload)
    assert exc_info.value.field_path == "payload.unexpected"
    assert exc_info.value.code == "capture_validation_failed"


def test_capture_allowlist_rejects_unlisted_configuration_field() -> None:
    payload = {
        "snapshot_id": "s1",
        "configuration": {"trigger_type": "manual", "unapproved": True},
    }
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("configuration_snapshot", payload)
    assert exc_info.value.field_path == "payload.configuration.unapproved"


def test_capture_allowlist_rejects_wrong_field_type() -> None:
    payload = dict(_ALLOWED_PAYLOADS["model_call_metadata"])
    payload["total_tokens"] = "many"
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("model_call_metadata", payload)
    assert exc_info.value.field_path == "payload.total_tokens"


def test_capture_allowlist_rejects_unknown_class() -> None:
    with pytest.raises(UnknownCaptureClassError) as exc_info:
        validate_capture_payload("raw_runtime_state", dict(_ALLOWED_PAYLOADS["approval"]))
    assert exc_info.value.record_class == "raw_runtime_state"
    assert exc_info.value.code == "capture_unknown_class"


def test_capture_allowlist_rejects_non_mapping_payload() -> None:
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("approval", ["approved"])
    assert exc_info.value.field_path == "payload"


def test_capture_allowlist_rejects_non_string_field_name() -> None:
    payload: dict[Any, Any] = {1: "value"}
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("approval", payload)
    assert exc_info.value.field_path == "payload"


def test_capture_allowlist_rejects_field_name_with_no_alphanumeric_tokens() -> None:
    with pytest.raises(CaptureValidationError) as exc_info:
        validate_capture_payload("approval", {"---": "value"})
    assert exc_info.value.field_path == "payload.---"


def test_capture_allowlist_accepts_empty_payload_for_closed_schema() -> None:
    for record_class in CAPTURE_CLASSES:
        assert not validate_capture_payload(record_class, {})
