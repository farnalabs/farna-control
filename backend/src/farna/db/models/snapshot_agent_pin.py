"""Farna Agents snapshot pinning: normalised ``snapshot_agent_pins`` model.

A snapshot pin freezes the exact published ``agent_versions`` row a graph node
resolved to at snapshot mint.  The table FK is what enforces the RESTRICT replay
contract: a pinned version cannot be deleted or mutated, and the snapshot row
cascades its pins on delete.  ``pipeline_snapshots.agent_pins_json`` carries the
same summary for API/evidence reads.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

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
AGENT_VERSION_MODEL_CLASS_MISSING = "agent_version_model_class_missing"
AGENT_VERSION_MODEL_CLASS_MISMATCH = "agent_version_model_class_mismatch"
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
