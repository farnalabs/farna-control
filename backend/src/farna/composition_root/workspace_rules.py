"""Read-only Workspace rules view assembly on the rules-projection composition root.

This module is the only view assembler allowed to call the concrete
rules-projection adapter. It evaluates the four named drift states between
the stored repository rule source and its compiled artefact, serialises the
read-only artefact and its projection, and labels projected files as reported
detection-only data.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from farna.adapters.rules_projection import (
    CompiledRuleArtefact,
    RulesProjectionAdapterError,
    RulesProjectionCredentialError,
    RulesProjectionInputError,
    RulesProjectionIntegrityError,
    RulesProjectionUnsupportedStackError,
    compiled_artefact_from_dict,
    compiled_artefact_to_dict,
    drift_report_to_dict,
    projected_rules_to_dict,
)
from farna.composition_root.rules_projection import build_rules_projection_adapter
from farna.detection_only import DETECTION_ONLY_DISCLOSURE, DETECTION_ONLY_LABEL, assert_detection_only_evidence
from farna.provenance_classes import ProvenanceClass
from farna.reference_bindings import RULES_PROJECTION_SUPPORTED_STACK_TUPLE

DRIFT_LABELS: Final[dict[str, str]] = {
    "in_sync": "In sync",
    "source_changed": "Source changed",
    "compiled_stale": "Compiled stale",
    "source_missing": "Source missing",
}

_RULES_PROJECTION_ERRORS: tuple[type[RulesProjectionAdapterError], ...] = (
    RulesProjectionAdapterError,
    RulesProjectionCredentialError,
    RulesProjectionInputError,
    RulesProjectionIntegrityError,
    RulesProjectionUnsupportedStackError,
)


def _source_mapping(source_files: Any) -> dict[str, str] | None:
    if not isinstance(source_files, Mapping) or not source_files:
        return None
    files = {raw_path: raw_content for raw_path, raw_content in source_files.items() if isinstance(raw_path, str) and isinstance(raw_content, str)}
    return files or None


def _compiled_mapping(compiled_artefact: Any) -> dict[str, Any] | None:
    if not isinstance(compiled_artefact, Mapping):
        return None
    return dict(compiled_artefact)


def _drift_payload(report: Mapping[str, Any]) -> dict[str, Any]:
    raw_state = report.get("state")
    state = raw_state if isinstance(raw_state, str) and raw_state else "compiled_stale"
    return {
        "state": state,
        "label": DRIFT_LABELS.get(state, "Compiled stale"),
        "source_digest": report.get("source_digest"),
        "compiled_digest": report.get("compiled_digest"),
        "detail": str(report.get("detail") or ""),
    }


def _fallback_drift(*, state: str, detail: str, compiled_digest: str | None) -> dict[str, Any]:
    return _drift_payload(
        {
            "state": state,
            "source_digest": None,
            "compiled_digest": compiled_digest,
            "detail": detail,
        },
    )


def _evaluate_drift(
    *,
    source: dict[str, str] | None,
    compiled: dict[str, Any] | None,
    pinned_digest: str | None,
    stored_compiled_digest: str | None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(drift payload, evaluation_succeeded)`` without leaking credentials."""
    adapter = build_rules_projection_adapter()
    if source is None:
        return (
            _fallback_drift(
                state="source_missing",
                detail="no repository rule source is present",
                compiled_digest=stored_compiled_digest,
            ),
            True,
        )
    try:
        report = adapter.detect_drift(source, compiled, pinned_digest=pinned_digest)
    except _RULES_PROJECTION_ERRORS as exc:
        detail = f"repository rule source or compiled artefact could not be evaluated ({type(exc).__name__})"
        return _fallback_drift(state="compiled_stale", detail=detail, compiled_digest=stored_compiled_digest), False
    payload = _drift_payload(drift_report_to_dict(report))
    if payload.get("compiled_digest") is None and stored_compiled_digest is not None:
        payload["compiled_digest"] = stored_compiled_digest
    return payload, True


def _serialise_compiled_artefact(compiled: dict[str, Any] | None) -> CompiledRuleArtefact | None:
    if compiled is None:
        return None
    try:
        return compiled_artefact_from_dict(compiled)
    except _RULES_PROJECTION_ERRORS:
        return None


def _projected_payload(
    compiled: CompiledRuleArtefact | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if compiled is None:
        return [], []
    adapter = build_rules_projection_adapter()
    try:
        projected = adapter.project_rules(compiled)
    except _RULES_PROJECTION_ERRORS:
        return [], []
    serialised = projected_rules_to_dict(projected)
    files = [dict(item) for item in serialised.get("files", []) if isinstance(item, Mapping)]
    outputs = [dict(item) for item in serialised.get("detection_only_outputs", []) if isinstance(item, Mapping)]
    return files, outputs


def _ensure_detection_only_evidence(outputs: list[dict[str, Any]]) -> None:
    if outputs:
        assert_detection_only_evidence(outputs)


def build_workspace_rules_view(
    *,
    repository_url: str | None,
    repository_ref: str | None,
    source_files: Any,
    compiled_artefact: Any,
    compiled_artefact_digest: str | None,
    pinned_digest: str | None,
    compiled_at: datetime | None,
) -> dict[str, Any]:
    """Build the read-only Workspace rules response view for one organisation state."""
    adapter = build_rules_projection_adapter()
    source = _source_mapping(source_files)
    compiled_mapping = _compiled_mapping(compiled_artefact)
    drift, evaluation_succeeded = _evaluate_drift(
        source=source,
        compiled=compiled_mapping,
        pinned_digest=pinned_digest,
        stored_compiled_digest=compiled_artefact_digest,
    )
    compiled = _serialise_compiled_artefact(compiled_mapping)
    compiled_payload: dict[str, Any] | None = None
    if compiled is not None:
        try:
            compiled_payload = compiled_artefact_to_dict(compiled)
        except _RULES_PROJECTION_ERRORS:
            compiled_payload = None
    if compiled_payload is not None:
        compiled_payload["read_only"] = True
        compiled_payload["provenance_class"] = ProvenanceClass.REPORTED.value
        compiled_payload["detection_only"] = True
        compiled_payload["label"] = DETECTION_ONLY_LABEL
    projected_files, detection_only_outputs = _projected_payload(compiled)
    _ensure_detection_only_evidence(detection_only_outputs)
    repository_source: dict[str, Any] | None = None
    if repository_url is not None or repository_ref is not None or source is not None:
        repository_source = {
            "url": repository_url,
            "ref": repository_ref,
            "files": ([{"path": path, "content": content} for path, content in sorted(source.items())] if source is not None and evaluation_succeeded else []),
            "provenance_class": ProvenanceClass.REPORTED.value,
            "detection_only": True,
            "label": DETECTION_ONLY_LABEL,
        }
    author = adapter.adapter_identity
    return {
        "stack_tuple": adapter.stack_tuple or RULES_PROJECTION_SUPPORTED_STACK_TUPLE,
        "repository_source": repository_source,
        "compiled_artefact": compiled_payload,
        "compiled_at": compiled_at,
        "drift": drift,
        "projected_files": projected_files,
        "detection_only_outputs": detection_only_outputs,
        "provenance": {
            "provenance_class": ProvenanceClass.REPORTED.value,
            "author": author,
            "detection_only": True,
            "label": DETECTION_ONLY_LABEL,
        },
        "provenance_class": ProvenanceClass.REPORTED.value,
        "detection_only": True,
        "label": DETECTION_ONLY_LABEL,
        "disclosure": DETECTION_ONLY_DISCLOSURE,
    }


__all__ = ["DRIFT_LABELS", "build_workspace_rules_view"]
