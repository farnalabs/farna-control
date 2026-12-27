"""Metadata-only Agent activity projection (RUN-02).

The Agent activity view is a redacted operator view of allowlisted capture
metadata and configuration. Each stored capture row is re-validated through the
closed capture allowlist on read, so a rogue or legacy row that carries a
non-allowlisted or forbidden field is withheld and surfaced as capture-degraded
instead of being emitted. Nothing outside the allowlist is ever projected.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from farna.capture.contract import (
    CAPTURE_CLASSES,
    CAPTURE_SCHEMA_VERSION,
    CaptureError,
    validate_capture_payload,
)
from farna.credential_redaction import REDACTED_VALUE, scrub_credentials

_log = logging.getLogger(__name__)

AGENT_ACTIVITY_CAPTURE_SCOPE: Final[str] = "metadata_and_configuration"
AGENT_ACTIVITY_SCOPE_NOTE: Final[str] = "Allowlisted metadata and configuration only. Only capture records whose fields are admitted by the capture allowlist are shown; records that fail the allowlist or scrub check are withheld and marked capture degraded."

AGENT_ACTIVITY_SECTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("configuration_snapshot", "configuration_snapshots"),
    ("governance_event", "governance_events"),
    ("tool_call_metadata", "tool_calls"),
    ("model_call_metadata", "model_calls"),
    ("approval", "approvals"),
    ("policy_decision", "policy_decisions"),
)

_SECTION_BY_CLASS: Final[Mapping[str, str]] = dict(AGENT_ACTIVITY_SECTIONS)
_PROVENANCE_FIELD: Final[str] = "provenance"
_CAPTURE_CLASS_FIELD: Final[str] = "capture_class"
_CAPTURED_AT_FIELD: Final[str] = "captured_at"
_SCHEMA_VERSION_FIELD: Final[str] = "schema_version"
_CAPTURE_DEGRADED_FIELD: Final[str] = "capture_degraded"


@dataclass(frozen=True)
class AgentActivityProjection:
    """Allowlisted capture records grouped by their display section."""

    sections: dict[str, list[dict[str, Any]]]
    capture_degraded: bool
    degraded_capture_count: int
    degraded_capture_classes: tuple[str, ...]


def _provenance_value(validated: Mapping[str, Any]) -> str | None:
    for key in (_PROVENANCE_FIELD, "model_identity_provenance"):
        value = validated.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _degraded_record(
    *,
    capture_class: str,
    captured_at: Any,
    schema_version: str,
) -> dict[str, Any]:
    return {
        _CAPTURE_CLASS_FIELD: capture_class,
        _CAPTURED_AT_FIELD: captured_at if isinstance(captured_at, datetime) else None,
        _SCHEMA_VERSION_FIELD: schema_version,
        _CAPTURE_DEGRADED_FIELD: True,
        _PROVENANCE_FIELD: None,
        "fields": {},
    }


def project_capture_record(row: Any) -> dict[str, Any] | None:
    """Project one stored capture row to allowlisted fields, or ``None`` if unclassified.

    A row whose class is outside the closed capture vocabulary is withheld
    entirely (``None``); the caller marks the view capture-degraded. A known
    class is re-validated through the closed allowlist on read, then checked
    for credentials. A stored capture-degraded row, any payload that fails the
    allowlist (extra, forbidden or malformed fields), or a payload whose scrub
    check finds a credential yields a withheld record with empty fields.
    """
    capture_class = str(getattr(row, _CAPTURE_CLASS_FIELD, "") or "")
    if capture_class not in CAPTURE_CLASSES:
        return None
    captured_at = getattr(row, _CAPTURED_AT_FIELD, None)
    raw_schema_version = getattr(row, _SCHEMA_VERSION_FIELD, None)
    schema_version = str(raw_schema_version or CAPTURE_SCHEMA_VERSION)
    if bool(getattr(row, _CAPTURE_DEGRADED_FIELD, False)):
        return _degraded_record(capture_class=capture_class, captured_at=captured_at, schema_version=schema_version)
    payload = getattr(row, "payload", None)
    if not isinstance(payload, Mapping):
        return _degraded_record(capture_class=capture_class, captured_at=captured_at, schema_version=schema_version)
    try:
        validated = validate_capture_payload(capture_class, cast(Mapping[str, Any], payload))
    except CaptureError:
        return _degraded_record(capture_class=capture_class, captured_at=captured_at, schema_version=schema_version)
    try:
        _, contains_credentials = scrub_credentials(dict(validated), sentinel=REDACTED_VALUE, scrub_keys=True)
    except Exception:
        _log.warning("capture.activity.scrub_check_failed capture_class=%s", capture_class)
        return _degraded_record(capture_class=capture_class, captured_at=captured_at, schema_version=schema_version)
    if contains_credentials:
        return _degraded_record(capture_class=capture_class, captured_at=captured_at, schema_version=schema_version)
    return {
        _CAPTURE_CLASS_FIELD: capture_class,
        _CAPTURED_AT_FIELD: captured_at if isinstance(captured_at, datetime) else None,
        _SCHEMA_VERSION_FIELD: schema_version,
        _CAPTURE_DEGRADED_FIELD: False,
        _PROVENANCE_FIELD: _provenance_value(validated),
        "fields": validated,
    }


def project_capture_rows(rows: Iterable[Any]) -> AgentActivityProjection:
    """Group capture rows into allowlisted display sections and degraded state."""
    sections: dict[str, list[dict[str, Any]]] = {field: [] for _, field in AGENT_ACTIVITY_SECTIONS}
    degraded_classes: set[str] = set()
    degraded_count = 0
    for row in rows:
        record = project_capture_record(row)
        if record is None:
            degraded_classes.add("unknown")
            degraded_count += 1
            continue
        section = _SECTION_BY_CLASS[record[_CAPTURE_CLASS_FIELD]]
        sections[section].append(record)
        if record[_CAPTURE_DEGRADED_FIELD]:
            degraded_classes.add(record[_CAPTURE_CLASS_FIELD])
            degraded_count += 1
    return AgentActivityProjection(
        sections=sections,
        capture_degraded=degraded_count > 0,
        degraded_capture_count=degraded_count,
        degraded_capture_classes=tuple(sorted(degraded_classes)),
    )


__all__ = [
    "AGENT_ACTIVITY_CAPTURE_SCOPE",
    "AGENT_ACTIVITY_SCOPE_NOTE",
    "AGENT_ACTIVITY_SECTIONS",
    "AgentActivityProjection",
    "project_capture_record",
    "project_capture_rows",
]
