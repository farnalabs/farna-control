"""Capture-scope allowlist contract for the Agent activity view (RUN-02).

The Agent activity view captures metadata and configuration only. These tests
prove the closed capture allowlist rejects any non-allowlisted raw field, and
that the read-side projection withholds a rogue, malformed or degraded record
instead of emitting its payload.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from farna.capture.activity import (
    AGENT_ACTIVITY_CAPTURE_SCOPE,
    AGENT_ACTIVITY_SCOPE_NOTE,
    AGENT_ACTIVITY_SECTIONS,
    project_capture_record,
    project_capture_rows,
)
from farna.capture.contract import (
    CAPTURE_CLASSES,
    CAPTURE_SCHEMA_VERSION,
    FORBIDDEN_FIELD_CATEGORIES,
    CaptureForbiddenFieldError,
    validate_capture_payload,
)
from farna.capture.redaction import capture_tombstone_payload

_CAPTURED_AT = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)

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

_ALL_FORBIDDEN_TERMS: tuple[str, ...] = tuple(term for terms in FORBIDDEN_FIELD_CATEGORIES.values() for term in terms)


def _capture_row(
    record_class: str,
    payload: Any,
    *,
    capture_degraded: bool = False,
    captured_at: Any = _CAPTURED_AT,
    schema_version: str | None = "1",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID("00000000-0000-0000-0000-0000000000c1"),
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        capture_class=record_class,
        schema_version=schema_version,
        payload=payload,
        capture_degraded=capture_degraded,
        captured_at=captured_at,
    )


def test_agent_activity_capture_scope_is_metadata_and_configuration_only() -> None:
    assert AGENT_ACTIVITY_CAPTURE_SCOPE == "metadata_and_configuration"
    assert "allowlist" in AGENT_ACTIVITY_SCOPE_NOTE.lower()
    assert [capture_class for capture_class, _ in AGENT_ACTIVITY_SECTIONS] == list(CAPTURE_CLASSES)


@pytest.mark.parametrize("record_class", CAPTURE_CLASSES)
def test_agent_activity_capture_scope_rejects_non_allowlisted_raw_fields(record_class: str) -> None:
    """Any raw reasoning, memory or private-state field is rejected on contract and read."""
    baseline = _ALLOWED_PAYLOADS[record_class]
    for field_name in _ALL_FORBIDDEN_TERMS:
        payload = {**baseline, field_name: "private raw value"}
        with pytest.raises(CaptureForbiddenFieldError):
            validate_capture_payload(record_class, payload)
        projected = project_capture_record(_capture_row(record_class, payload))
        assert projected is not None
        assert projected["capture_degraded"] is True
        assert not projected["fields"]
        assert "private raw value" not in json.dumps(projected, default=str)
        assert field_name not in json.dumps(projected, default=str)


@pytest.mark.parametrize("record_class", CAPTURE_CLASSES)
def test_agent_activity_capture_scope_rejects_unlisted_extra_fields(record_class: str) -> None:
    payload = {**_ALLOWED_PAYLOADS[record_class], "unlisted_field": "raw"}
    projected = project_capture_record(_capture_row(record_class, payload))
    assert projected is not None
    assert projected["capture_degraded"] is True
    assert not projected["fields"]
    assert "unlisted_field" not in json.dumps(projected, default=str)


@pytest.mark.parametrize("record_class", CAPTURE_CLASSES)
def test_agent_activity_capture_scope_projects_only_allowlisted_fields(record_class: str) -> None:
    projected = project_capture_record(_capture_row(record_class, _ALLOWED_PAYLOADS[record_class]))
    assert projected is not None
    assert projected["capture_class"] == record_class
    assert projected["capture_degraded"] is False
    assert projected["fields"] == _ALLOWED_PAYLOADS[record_class]
    assert projected["captured_at"] == _CAPTURED_AT


def test_agent_activity_projection_uses_model_identity_provenance_fallback() -> None:
    payload = dict(_ALLOWED_PAYLOADS["model_call_metadata"])
    payload.pop("provenance")
    projected = project_capture_record(_capture_row("model_call_metadata", payload))
    assert projected is not None
    assert projected["provenance"] == "observed"


def test_agent_activity_projection_leaves_missing_provenance_unset() -> None:
    payload = {"call_id": "call-1", "tool_name": "read_file"}
    projected = project_capture_record(_capture_row("tool_call_metadata", payload))
    assert projected is not None
    assert projected["provenance"] is None


@pytest.mark.parametrize(
    ("payload", "degraded"),
    [
        (capture_tombstone_payload(), False),
        (_ALLOWED_PAYLOADS["approval"], True),
    ],
)
def test_agent_activity_projection_withholds_degraded_capture(payload: dict[str, Any], degraded: bool) -> None:
    projected = project_capture_record(_capture_row("approval", payload, capture_degraded=degraded))
    assert projected is not None
    assert projected["capture_degraded"] is True
    assert not projected["fields"]
    assert projected["provenance"] is None


@pytest.mark.parametrize("payload", [None, ["not", "an", "object"], {"total_tokens": "many"}])
def test_agent_activity_projection_withholds_malformed_payload(payload: Any) -> None:
    record_class = "model_call_metadata" if isinstance(payload, dict) else "approval"
    projected = project_capture_record(_capture_row(record_class, payload))
    assert projected is not None
    assert projected["capture_degraded"] is True
    assert not projected["fields"]


def test_agent_activity_projection_ignores_non_datetime_captured_at_and_defaults_schema() -> None:
    row = _capture_row("approval", _ALLOWED_PAYLOADS["approval"], captured_at="2026-12-15T09:00:00Z", schema_version=None)
    projected = project_capture_record(row)
    assert projected is not None
    assert projected["captured_at"] is None
    assert projected["schema_version"] == CAPTURE_SCHEMA_VERSION


def test_agent_activity_projection_withholds_unknown_capture_class() -> None:
    assert project_capture_record(_capture_row("raw_runtime_state", {"value": 1})) is None
    projection = project_capture_rows([_capture_row("raw_runtime_state", {"value": 1})])
    assert projection.capture_degraded is True
    assert projection.degraded_capture_count == 1
    assert projection.degraded_capture_classes == ("unknown",)
    assert "raw_runtime_state" not in json.dumps(
        {
            "degraded_capture_classes": projection.degraded_capture_classes,
            "sections": projection.sections,
        },
        default=str,
    )
    for records in projection.sections.values():
        assert not records


def test_agent_activity_projection_groups_every_allowlisted_class() -> None:
    rows = [_capture_row(record_class, _ALLOWED_PAYLOADS[record_class]) for record_class in CAPTURE_CLASSES]
    downgraded = _capture_row("tool_call_metadata", {"call_id": "call-bad", "raw_reasoning": "hidden"})
    rows.append(downgraded)
    projection = project_capture_rows(rows)
    assert projection.capture_degraded is True
    assert projection.degraded_capture_count == 1
    assert projection.degraded_capture_classes == ("tool_call_metadata",)
    assert [record["capture_class"] for record in projection.sections["configuration_snapshots"]] == ["configuration_snapshot"]
    assert [record["capture_class"] for record in projection.sections["governance_events"]] == ["governance_event"]
    assert len(projection.sections["tool_calls"]) == 2
    assert projection.sections["tool_calls"][1]["capture_degraded"] is True
    assert not projection.sections["tool_calls"][1]["fields"]
    assert [record["capture_class"] for record in projection.sections["model_calls"]] == ["model_call_metadata"]
    assert [record["capture_class"] for record in projection.sections["approvals"]] == ["approval"]
    assert [record["capture_class"] for record in projection.sections["policy_decisions"]] == ["policy_decision"]


def test_agent_activity_projection_withholds_stored_credential_and_marks_degraded() -> None:
    """OBS-04: a stored credential in an allowlisted field is never shown."""
    credential = "ghp_" + ("a" * 40)
    payload = dict(_ALLOWED_PAYLOADS["governance_event"])
    payload["resource_id"] = credential
    projection = project_capture_rows([_capture_row("governance_event", payload)])
    assert projection.capture_degraded is True
    assert projection.degraded_capture_count == 1
    assert projection.degraded_capture_classes == ("governance_event",)
    projected = projection.sections["governance_events"][0]
    assert projected["capture_degraded"] is True
    assert not projected["fields"]
    assert credential not in json.dumps(projection.sections, default=str)


def test_agent_activity_projection_keeps_a_pre_scrubbed_sentinel() -> None:
    payload = dict(_ALLOWED_PAYLOADS["governance_event"])
    payload["resource_id"] = "[REDACTED]"
    projected = project_capture_record(_capture_row("governance_event", payload))
    assert projected is not None
    assert projected["capture_degraded"] is False
    assert projected["fields"]["resource_id"] == "[REDACTED]"


def test_agent_activity_projection_withholds_when_scrub_check_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("scrub check unavailable")

    monkeypatch.setattr("farna.capture.activity.scrub_credentials", _raise)
    projected = project_capture_record(_capture_row("approval", _ALLOWED_PAYLOADS["approval"]))
    assert projected is not None
    assert projected["capture_degraded"] is True
    assert not projected["fields"]
