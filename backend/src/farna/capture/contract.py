"""Closed allowlist schema for Beta observation capture (OBS-01).

Beta captures metadata and configuration only: configuration snapshots,
governance events, tool-call and model-call metadata, approvals and policy
decisions. The schema is closed at every level (``additionalProperties:
false``), so a field outside the allowlist is rejected before a durable write.
Raw reasoning, memory and private runtime state field names are rejected with
a named scope error.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from jsonschema import Draft202012Validator

CAPTURE_SCHEMA_VERSION: Final[str] = "1"

CAPTURE_CLASSES: Final[tuple[str, ...]] = (
    "configuration_snapshot",
    "governance_event",
    "tool_call_metadata",
    "model_call_metadata",
    "approval",
    "policy_decision",
)

_PROVENANCE_VALUES: Final[list[str]] = ["observed", "derived", "reported", "attested"]

_CONFIGURATION_FIELD_SCHEMAS: Final[Mapping[str, Mapping[str, Any]]] = MappingProxyType(
    {
        "environment_profile_id": MappingProxyType({"type": "string"}),
        "default_autonomy_level": MappingProxyType({"type": "string"}),
        "max_autonomy_level": MappingProxyType({"type": "string"}),
        "trigger_type": MappingProxyType({"type": "string"}),
        "execution_origin": MappingProxyType({"type": "string"}),
    }
)


def _closed_object(properties: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": copy.deepcopy({name: dict(spec) for name, spec in properties.items()}),
    }


def _configuration_schema() -> dict[str, Any]:
    return _closed_object(_CONFIGURATION_FIELD_SCHEMAS)


_CAPTURE_SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    "configuration_snapshot": _closed_object(
        {
            "snapshot_id": {"type": "string"},
            "pipeline_id": {"type": "string"},
            "contract_version": {"type": "string"},
            "content_hash": {"type": "string"},
            "node_count": {"type": "integer", "minimum": 0},
            "provenance": {"enum": _PROVENANCE_VALUES},
            "configuration": _configuration_schema(),
        }
    ),
    "governance_event": _closed_object(
        {
            "event_id": {"type": "string"},
            "event_type": {"type": "string"},
            "run_id": {"type": "string"},
            "actor_id": {"type": "string"},
            "resource_type": {"type": "string"},
            "resource_id": {"type": "string"},
            "sequence": {"type": "integer", "minimum": 0},
            "occurred_at": {"type": "string"},
            "provenance": {"enum": _PROVENANCE_VALUES},
        }
    ),
    "tool_call_metadata": _closed_object(
        {
            "call_id": {"type": "string"},
            "run_id": {"type": "string"},
            "node_id": {"type": "string"},
            "tool_name": {"type": "string"},
            "status": {"type": "string"},
            "started_at": {"type": "string"},
            "ended_at": {"type": "string"},
            "duration_ms": {"type": "integer", "minimum": 0},
            "error_code": {"type": "string"},
            "argument_keys": {"type": "array", "items": {"type": "string"}},
            "provenance": {"enum": _PROVENANCE_VALUES},
        }
    ),
    "model_call_metadata": _closed_object(
        {
            "call_id": {"type": "string"},
            "run_id": {"type": "string"},
            "node_id": {"type": "string"},
            "requested_model_class": {"type": "string"},
            "served_model_id": {"type": "string"},
            "model_identity_provenance": {"enum": _PROVENANCE_VALUES},
            "endpoint_profile": {"type": "string"},
            "status": {"type": "string"},
            "started_at": {"type": "string"},
            "ended_at": {"type": "string"},
            "duration_ms": {"type": "integer", "minimum": 0},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "total_tokens": {"type": "integer", "minimum": 0},
            "cost_usd": {"type": "number", "minimum": 0},
            "provenance": {"enum": _PROVENANCE_VALUES},
        }
    ),
    "approval": _closed_object(
        {
            "approval_id": {"type": "string"},
            "run_id": {"type": "string"},
            "review_id": {"type": "string"},
            "gate_id": {"type": "string"},
            "decision": {"enum": ["approved", "rejected", "expired"]},
            "actor_id": {"type": "string"},
            "decided_at": {"type": "string"},
            "provenance": {"enum": _PROVENANCE_VALUES},
        }
    ),
    "policy_decision": _closed_object(
        {
            "decision_id": {"type": "string"},
            "run_id": {"type": "string"},
            "node_id": {"type": "string"},
            "policy_id": {"type": "string"},
            "policy_version": {"type": "integer", "minimum": 1},
            "action": {"enum": ["continue", "warn", "block", "escalate"]},
            "decided_at": {"type": "string"},
            "evidence_ref": {"type": "string"},
            "provenance": {"enum": _PROVENANCE_VALUES},
        }
    ),
}

FORBIDDEN_FIELD_CATEGORIES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "raw_reasoning": (
            "reasoning",
            "raw_reasoning",
            "internal_reasoning",
            "chain_of_thought",
            "thinking",
            "thoughts",
            "scratchpad",
            "internal_monologue",
            "monologue",
            "analysis",
        ),
        "memory": (
            "memory",
            "memories",
            "memory_state",
            "long_term_memory",
            "conversation_memory",
            "context_memory",
            "recall_store",
        ),
        "private_state": (
            "private_state",
            "private_runtime_state",
            "internal_state",
            "runtime_state",
            "hidden_state",
            "system_prompt",
            "raw_prompt",
            "prompt",
            "messages",
            "transcript",
            "raw_output",
            "response_text",
            "tool_args",
            "tool_input",
            "tool_output",
            "tool_result",
        ),
    }
)

_VALIDATORS: Final[dict[str, Draft202012Validator]] = {record_class: Draft202012Validator(schema) for record_class, schema in _CAPTURE_SCHEMAS.items()}

_FIELD_KEY_SEPARATOR = re.compile(r"[^a-z0-9]+")


class CaptureError(ValueError):
    """Base error for a rejected or invalid observation capture."""

    code: str = "capture_error"


class UnknownCaptureClassError(CaptureError):
    """Raised when a capture names a class outside the closed vocabulary."""

    code: str = "capture_unknown_class"

    def __init__(self, record_class: str) -> None:
        self.record_class = record_class
        super().__init__(f"unknown capture class: {record_class!r}")


class CaptureForbiddenFieldError(CaptureError):
    """Raised when a capture payload carries a forbidden reasoning, memory or private-state field."""

    code: str = "capture_forbidden_field"

    def __init__(self, record_class: str, field_path: str, category: str) -> None:
        self.record_class = record_class
        self.field_path = field_path
        self.category = category
        super().__init__(f"capture field {field_path!r} is forbidden ({category}) for class {record_class!r}")


class CaptureValidationError(CaptureError):
    """Raised when a capture payload does not satisfy its class allowlist schema."""

    code: str = "capture_validation_failed"

    def __init__(self, record_class: str, field_path: str, reason: str) -> None:
        self.record_class = record_class
        self.field_path = field_path
        self.reason = reason
        super().__init__(f"capture field {field_path!r} failed validation for class {record_class!r}: {reason}")


def _normalise_field_name(field_name: str) -> str:
    return _FIELD_KEY_SEPARATOR.sub("_", field_name.strip().lower()).strip("_")


def _forbidden_category(field_name: str) -> str | None:
    normalised = _normalise_field_name(field_name)
    if not normalised:
        return None
    surrounded = f"_{normalised}_"
    for category, terms in FORBIDDEN_FIELD_CATEGORIES.items():
        for term in terms:
            if f"_{term}_" in surrounded:
                return category
    return None


def _reject_forbidden_fields(record_class: str, value: Any, path: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CaptureValidationError(record_class, path, "capture field names must be strings")
            field_path = f"{path}.{key}"
            category = _forbidden_category(key)
            if category is not None:
                raise CaptureForbiddenFieldError(record_class, field_path, category)
            _reject_forbidden_fields(record_class, item, field_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden_fields(record_class, item, f"{path}[{index}]")


def _schema_error_path(error: Any) -> str:
    path = "payload"
    for part in error.absolute_path:
        path = f"{path}.{part}" if isinstance(part, str) else f"{path}[{part}]"
    return path


def _extra_property_name(payload: Mapping[str, Any], error: Any) -> str:
    instance: Any = payload
    for part in error.absolute_path:
        instance = instance[part]
    allowed = set(error.schema.get("properties", {}))
    return str(next(iter(sorted(key for key in instance if key not in allowed))))


def validate_capture_payload(record_class: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate *payload* against the closed allowlist for *record_class*.

    Returns a defensive deep copy of the payload containing only allowlisted
    fields. Raises :class:`UnknownCaptureClassError`,
    :class:`CaptureForbiddenFieldError` or :class:`CaptureValidationError`
    before any durable write.
    """
    schema = _CAPTURE_SCHEMAS.get(record_class)
    if schema is None:
        raise UnknownCaptureClassError(record_class)
    if not isinstance(payload, Mapping):
        raise CaptureValidationError(record_class, "payload", "capture payload must be an object")
    _reject_forbidden_fields(record_class, payload, "payload")
    errors = sorted(_VALIDATORS[record_class].iter_errors(payload), key=lambda error: tuple(str(part) for part in error.absolute_path))
    if errors:
        first = errors[0]
        field_path = _schema_error_path(first)
        if first.validator == "additionalProperties":
            field_path = f"{field_path}.{_extra_property_name(payload, first)}"
        raise CaptureValidationError(record_class, field_path, first.message)
    return copy.deepcopy(dict(payload))


def capture_allowlist_schema() -> dict[str, Any]:
    """Return the published closed allowlist schema document for capture."""
    return copy.deepcopy(
        {
            "schema": "urn:farna:capture-allowlist:v1",
            "schema_version": CAPTURE_SCHEMA_VERSION,
            "classes": _CAPTURE_SCHEMAS,
            "forbidden_field_categories": {category: list(terms) for category, terms in FORBIDDEN_FIELD_CATEGORIES.items()},
        }
    )
