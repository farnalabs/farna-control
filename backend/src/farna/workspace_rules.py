"""Read-only workspace rules state helpers (RULES-01/02).

The organisation row stores the repository rule source and compiled rule
artefact in ``organisations.workspace_rules_json``. The compiled artefact is
never editable in the product: the read API is GET-only and the ORM raises when
a whole-value update changes a recorded compiled artefact field.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

COMPILED_WORKSPACE_RULES_FIELDS: Final[tuple[str, ...]] = (
    "compiled_artefact",
    "compiled_artefact_digest",
    "pinned_digest",
    "compiled_at",
)


class WorkspaceRulesArtefactImmutableError(RuntimeError):
    """Raised when a caller tries to edit the compiled rule artefact in place."""


@dataclass(frozen=True, slots=True)
class WorkspaceRulesRecord:
    """The parsed read-only workspace rules state stored on the organisation row."""

    repository_url: str | None = None
    repository_ref: str | None = None
    source_files: dict[str, Any] = field(default_factory=dict)
    compiled_artefact: dict[str, Any] | None = None
    compiled_artefact_digest: str | None = None
    pinned_digest: str | None = None
    compiled_at: datetime | None = None


def _text_field(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _mapping_field(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _optional_mapping_field(payload: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    value = payload.get(key)
    return dict(value) if isinstance(value, Mapping) else None


def _datetime_field(payload: Mapping[str, Any], key: str) -> datetime | None:
    value = payload.get(key)
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def parse_workspace_rules_state(payload: Any) -> WorkspaceRulesRecord:
    """Parse the workspace rules JSON state into a typed read-only record."""
    if not isinstance(payload, Mapping):
        return WorkspaceRulesRecord()
    return WorkspaceRulesRecord(
        repository_url=_text_field(payload, "repository_url"),
        repository_ref=_text_field(payload, "repository_ref"),
        source_files=_mapping_field(payload, "source_files"),
        compiled_artefact=_optional_mapping_field(payload, "compiled_artefact"),
        compiled_artefact_digest=_text_field(payload, "compiled_artefact_digest"),
        pinned_digest=_text_field(payload, "pinned_digest"),
        compiled_at=_datetime_field(payload, "compiled_at"),
    )


def workspace_rules_compiled_fields_changed(old: Any, new: Any) -> bool:
    """True when an update changes an already-recorded compiled rule artefact field."""
    old_payload: Mapping[str, Any] = old if isinstance(old, Mapping) else {}
    new_payload: Mapping[str, Any] = new if isinstance(new, Mapping) else {}
    if not any(old_payload.get(field_name) is not None for field_name in COMPILED_WORKSPACE_RULES_FIELDS):
        return False
    return any(old_payload.get(field_name) != new_payload.get(field_name) for field_name in COMPILED_WORKSPACE_RULES_FIELDS)


__all__ = [
    "COMPILED_WORKSPACE_RULES_FIELDS",
    "WorkspaceRulesArtefactImmutableError",
    "WorkspaceRulesRecord",
    "parse_workspace_rules_state",
    "workspace_rules_compiled_fields_changed",
]
