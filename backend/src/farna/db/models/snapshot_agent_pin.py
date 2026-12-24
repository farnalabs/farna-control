"""Farna Agents snapshot pinning: normalised ``snapshot_agent_pins`` model.

A snapshot pin freezes the exact published ``agent_versions`` row a graph node
resolved to at snapshot mint.  The table FK is what enforces the RESTRICT replay
contract: a pinned version cannot be deleted or mutated, and the snapshot row
cascades its pins on delete.  ``pipeline_snapshots.agent_pins_json`` carries the
same summary for API/evidence reads.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.agent import AGENT_KINDS
from farna.db.models.base import JSONB_COL, OrgScoped

HARNESS_TARGETS: tuple[str, ...] = ("claudecode", "opencode", "opencodev1")
CAPABILITY_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MODEL_CLASS_TOKEN_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HARNESS_CAPABILITY_PREFIX = "harness:"
PROFILE_CAPABILITY_INVALID = "environment_profile_capability_invalid"

AGENT_PIN_SCHEMA_VERSION = 1

AGENT_VERSION_KIND_NODE_TYPES: dict[str, str] = {
    "harness": "sandbox_agent",
    "inline_llm": "agent",
}

NODE_AGENT_VERSION_INVALID = "node_agent_version_invalid"
AGENT_VERSION_NOT_FOUND = "agent_version_not_found"
AGENT_VERSION_NOT_PUBLISHED = "agent_version_not_published"
AGENT_VERSION_KIND_MISMATCH = "agent_version_kind_mismatch"
AGENT_VERSION_AGENT_MISMATCH = "agent_version_agent_mismatch"
AGENT_VERSION_HARNESS_UNSUPPORTED = "agent_version_harness_unsupported"
AGENT_VERSION_CAPABILITY_MISMATCH = "agent_version_capability_mismatch"
AGENT_VERSION_CAPABILITY_INVALID = "agent_version_capability_invalid"
AGENT_VERSION_MODEL_CLASS_MISSING = "agent_version_model_class_missing"
AGENT_VERSION_MODEL_CLASS_MISMATCH = "agent_version_model_class_mismatch"
AGENT_VERSION_MODEL_CLASS_UNRESOLVED = "agent_version_model_class_unresolved"
AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING = "agent_version_environment_profile_missing"
AGENT_VERSION_PIN_MISSING = "agent_version_pin_missing"
AGENT_VERSION_PIN_MISMATCH = "agent_version_pin_mismatch"

RESOLVED_AGENT_VERSION_FIELD = "_resolved_agent_version_id"
AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT = "farna-bootstrapper>=0.5.1"


def parse_agent_pins(raw: Any) -> dict[str, Any] | None:
    """Return the parsed pin summary when it has the documented shape, else None."""
    if not isinstance(raw, dict):
        return None
    nodes = raw.get("nodes")
    if not isinstance(nodes, dict):
        return None
    return raw


def agent_pin_for_node(pins: Any, node_id: str) -> dict[str, Any] | None:
    """Return the pin entry for *node_id* from a parsed ``agent_pins_json`` summary."""
    parsed = parse_agent_pins(pins)
    if parsed is None:
        return None
    entry = parsed["nodes"].get(str(node_id))
    return entry if isinstance(entry, dict) else None


def build_agent_pins_summary(pins_by_node: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build the canonical ``agent_pins_json`` summary envelope."""
    return {
        "schemaVersion": AGENT_PIN_SCHEMA_VERSION,
        "nodes": dict(pins_by_node),
    }


def agent_version_required_capabilities(version: Any) -> list[str]:
    """Return a version's effective capabilities, preferring the resolver-merged model.

    A child version may inherit capabilities from its parent; the resolved
    model's ``requiredEnvironmentCapabilities`` is the merged set, while the
    ``agent_versions.required_environment_capabilities`` column holds only the
    version's own declaration. Validation and minting must agree with the
    resolver, so the merged list wins when present and the column is the
    fallback for legacy or unresolved rows.
    """
    resolved = getattr(version, "resolved_json", None)
    if isinstance(resolved, dict):
        raw = resolved.get("requiredEnvironmentCapabilities")
        if isinstance(raw, list):
            return [str(cap) for cap in raw]
    return [str(cap) for cap in (getattr(version, "required_environment_capabilities", None) or [])]


class AgentVersionDefinitionError(ValueError):
    """Typed fail-closed failure raised by pure agent-version definition checks."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def harness_capability_token(harness: str) -> str:
    """Return the EnvironmentProfile capability token advertising *harness*."""
    return f"{HARNESS_CAPABILITY_PREFIX}{harness}"


def supported_harness_targets() -> tuple[str, ...]:
    """Return the supported harness targets in deterministic order."""
    return tuple(sorted(HARNESS_TARGETS))


def validate_harness_target_definition(harness: Any, *, subject: str = "agent version") -> str:
    """Validate a harness-kind version's harness target; fail closed when absent/unsupported."""
    supported = ", ".join(supported_harness_targets())
    if not isinstance(harness, str) or not harness.strip():
        raise AgentVersionDefinitionError(
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"{subject} has no harness target (supported: {supported})",
        )
    cleaned = harness.strip()
    if cleaned not in HARNESS_TARGETS:
        raise AgentVersionDefinitionError(
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"{subject} harness target {cleaned!r} is not supported (supported: {supported})",
        )
    return cleaned


def validate_capability_tokens_definition(
    capabilities: Iterable[Any],
    *,
    subject: str = "agent version",
    code: str = AGENT_VERSION_CAPABILITY_INVALID,
) -> tuple[str, ...]:
    """Validate required-capability tokens are bounded strings, preserving raw order."""
    tokens: list[str] = []
    for raw in capabilities:
        if not isinstance(raw, str) or not CAPABILITY_TOKEN_RE.fullmatch(raw):
            raise AgentVersionDefinitionError(code, f"{subject} required capability {raw!r} is not a bounded capability token")
        tokens.append(raw)
    return tuple(tokens)


def validate_profile_capability_tokens_definition(
    capabilities: Iterable[Any],
    *,
    subject: str = "environment profile",
) -> tuple[str, ...]:
    """Validate an EnvironmentProfile's advertised capability tokens."""
    tokens = validate_capability_tokens_definition(capabilities, subject=subject, code=PROFILE_CAPABILITY_INVALID)
    supported = ", ".join(supported_harness_targets())
    for token in tokens:
        if not token.startswith(HARNESS_CAPABILITY_PREFIX):
            continue
        target = token[len(HARNESS_CAPABILITY_PREFIX) :]
        if target not in HARNESS_TARGETS:
            raise AgentVersionDefinitionError(
                PROFILE_CAPABILITY_INVALID,
                f"{subject} advertises harness capability {token!r} for unsupported harness target {target!r} (supported: {supported})",
            )
    return tokens


def effective_declared_capabilities_definition(
    *,
    required_environment_capabilities: Iterable[Any] | None = None,
    resolved_json: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Return resolver-merged capabilities when present, else the column fallback."""
    if isinstance(resolved_json, Mapping):
        raw = resolved_json.get("requiredEnvironmentCapabilities")
        if isinstance(raw, list):
            return list(raw)
    if required_environment_capabilities is None:
        return []
    if isinstance(required_environment_capabilities, (str, bytes)):
        return [required_environment_capabilities]
    return list(required_environment_capabilities)


def effective_harness_value(harness: Any, resolved_json: Any) -> Any:
    """Fallback harness value from resolved_json when the version column is NULL."""
    if harness is not None:
        return harness
    if isinstance(resolved_json, Mapping):
        resolved_harness = resolved_json.get("harness")
        if isinstance(resolved_harness, str) and resolved_harness.strip():
            return resolved_harness.strip()
    return None


def effective_model_class_value(model_class: Any, resolved_json: Any) -> Any:
    """Fallback model class from resolved_json when the version column is NULL."""
    if model_class is not None:
        return model_class
    if isinstance(resolved_json, Mapping):
        resolved_model = resolved_json.get("model")
        if isinstance(resolved_model, Mapping):
            resolved_model_class = resolved_model.get("modelClass")
            if isinstance(resolved_model_class, str) and resolved_model_class.strip():
                return resolved_model_class.strip()
    return None


def effective_harness_for_version(version: Any) -> Any:
    """Effective harness target for a version row/input, including resolved_json fallback."""
    return effective_harness_value(getattr(version, "harness", None), getattr(version, "resolved_json", None))


def effective_model_class_for_version(version: Any) -> Any:
    """Effective model class for a version row/input, including resolved_json fallback."""
    return effective_model_class_value(getattr(version, "model_class", None), getattr(version, "resolved_json", None))


def required_capabilities_for_version(version: Any, *, include_harness: bool = True) -> list[str]:
    """Return a version's effective capabilities including its derived harness token."""
    required = list(agent_version_required_capabilities(version))
    harness = effective_harness_for_version(version)
    if include_harness and getattr(version, "kind", None) == "harness" and isinstance(harness, str) and harness:
        token = harness_capability_token(harness)
        if token not in required:
            required.append(token)
    return required


def required_capabilities_for_pin_entry(pin_entry: Mapping[str, Any]) -> list[str]:
    """Return effective capabilities from a snapshot agent pin summary entry."""
    required = [str(cap) for cap in (pin_entry.get("capabilities") or [])]
    harness = pin_entry.get("harness")
    if pin_entry.get("kind") == "harness" and isinstance(harness, str) and harness:
        token = harness_capability_token(harness)
        if token not in required:
            required.append(token)
    return required


def missing_profile_capabilities(required: Iterable[str], profile: Any) -> list[str]:
    """Return required capabilities the profile does not advertise."""
    profile_caps = {str(cap) for cap in (getattr(profile, "capabilities_json", None) or [])}
    return [cap for cap in required if cap not in profile_caps]


def capability_mismatch_error_code(missing: Iterable[str]) -> str:
    """Pick the typed error code for a capability mismatch."""
    if any(str(cap).startswith(HARNESS_CAPABILITY_PREFIX) for cap in missing):
        return AGENT_VERSION_HARNESS_UNSUPPORTED
    return AGENT_VERSION_CAPABILITY_MISMATCH


def validate_model_class_shape_definition(model_class: Any, *, subject: str = "agent version") -> str:
    """Validate a harness version's model_class is a present, well-formed registry class name."""
    if not isinstance(model_class, str) or not model_class.strip():
        raise AgentVersionDefinitionError(
            AGENT_VERSION_MODEL_CLASS_MISSING,
            f"{subject} has no model class",
        )
    cleaned = model_class.strip()
    if not MODEL_CLASS_TOKEN_RE.fullmatch(cleaned):
        raise AgentVersionDefinitionError(
            AGENT_VERSION_MODEL_CLASS_UNRESOLVED,
            f"{subject} model_class {cleaned!r} is invalid",
        )
    return cleaned


def validate_agent_version_shape_definition(
    *,
    kind: str,
    harness: str | None,
    model_class: str | None,
    required_environment_capabilities: Iterable[Any] | None = None,
    resolved_json: Mapping[str, Any] | None = None,
    subject: str = "agent version",
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Validate the pure definition fields (kind, harness target, model-class shape, capabilities)."""
    if kind not in AGENT_KINDS:
        raise AgentVersionDefinitionError(
            AGENT_VERSION_KIND_MISMATCH,
            f"{subject} kind {kind!r} is not one of {AGENT_KINDS}",
        )
    declared = effective_declared_capabilities_definition(
        required_environment_capabilities=required_environment_capabilities,
        resolved_json=resolved_json,
    )
    capabilities = validate_capability_tokens_definition(declared, subject=subject)
    resolved_harness_value = effective_harness_value(None, resolved_json)
    resolved_model_class_value = effective_model_class_value(None, resolved_json)
    if harness is not None and resolved_harness_value is not None and str(harness).strip() != str(resolved_harness_value):
        raise AgentVersionDefinitionError(
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"{subject} harness target {harness!r} conflicts with resolved harness {resolved_harness_value!r}",
        )
    if model_class is not None and resolved_model_class_value is not None and str(model_class).strip() != str(resolved_model_class_value):
        raise AgentVersionDefinitionError(
            AGENT_VERSION_MODEL_CLASS_MISMATCH,
            f"{subject} model_class {model_class!r} conflicts with resolved model class {resolved_model_class_value!r}",
        )
    resolved_harness = effective_harness_value(harness, resolved_json)
    resolved_model_class = effective_model_class_value(model_class, resolved_json)
    if kind == "inline_llm":
        if resolved_harness is not None:
            raise AgentVersionDefinitionError(
                AGENT_VERSION_KIND_MISMATCH,
                f"{subject} has kind 'inline_llm' and cannot declare a harness target",
            )
        if resolved_model_class is not None:
            raise AgentVersionDefinitionError(
                AGENT_VERSION_KIND_MISMATCH,
                f"{subject} has kind 'inline_llm' and cannot declare a model_class",
            )
        return None, None, capabilities
    validated_harness = validate_harness_target_definition(resolved_harness, subject=subject)
    cleaned_model_class = validate_model_class_shape_definition(resolved_model_class, subject=subject)
    return validated_harness, cleaned_model_class, capabilities


class SnapshotAgentPin(OrgScoped):
    """Normalised snapshot-to-agent-version pin; integrity truth for replay."""

    __tablename__ = "snapshot_agent_pins"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "node_id", name="uq_snapshot_agent_pins_snapshot_node"),
        ForeignKeyConstraint(
            ["snapshot_id", "organisation_id"],
            ["pipeline_snapshots.id", "pipeline_snapshots.organisation_id"],
            ondelete="CASCADE",
            name="fk_snapshot_agent_pins_snapshot",
        ),
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            ["agent_versions.id", "agent_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snapshot_agent_pins_agent_version",
        ),
        CheckConstraint("agent_version_no > 0", name="ck_snapshot_agent_pins_version_no"),
        CheckConstraint("kind IN ('inline_llm', 'harness')", name="ck_snapshot_agent_pins_kind"),
        CheckConstraint("harness IS NULL OR kind = 'harness'", name="ck_snapshot_agent_pins_harness_kind"),
        CheckConstraint("length(resolved_digest) = 64", name="ck_snapshot_agent_pins_resolved_digest_len"),
        CheckConstraint("length(bundle_digest) = 64", name="ck_snapshot_agent_pins_bundle_digest_len"),
        CheckConstraint(
            "node_addendum_hash IS NULL OR length(node_addendum_hash) = 64",
            name="ck_snapshot_agent_pins_addendum_hash_len",
        ),
        Index("ix_snapshot_agent_pins_snapshot_id", "snapshot_id"),
        Index("ix_snapshot_agent_pins_agent_version_id", "agent_version_id"),
    )

    snapshot_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    node_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    agent_version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    harness: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    model_class: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    model_id: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    resolved_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    bundle_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    bootstrap_version_requirement: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    capabilities_json: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    snippet_pins_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    file_pins_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    mcp_pins_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    node_addendum_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
