"""Farna Agents resolution entry points: resolved model, bundle and digests.

Resolves one harness agent version against its exact published parent chain and
produces the immutable artefacts written at publish: the canonical internal
``resolved_json`` with ``resolved_digest`` and the runner-facing ``bundle_text``
with ``bundle_digest``, plus per-field preview provenance.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from farna.core.agent_bundle import build_resolved_model_with_digest, build_runner_bundle
from farna.core.agent_composition import (
    AgentIdentity,
    AgentVersionInput,
    SnippetVersionInput,
    resolve_composition,
)
from farna.core.agent_validation import (
    AgentVersionValidationError,
    validate_agent_version_definition,
    validate_agent_version_for_publish,
)
from farna.core.environment_profile_pinning import AgentVersionBindingError
from farna.db.crud.agent_version import load_agent_versions
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.snapshot_agent_pin import (
    AGENT_NOT_EXECUTABLE,
    AGENT_VERSION_AGENT_MISMATCH,
    AGENT_VERSION_KIND_MISMATCH,
    AGENT_VERSION_KIND_NODE_TYPES,
    AGENT_VERSION_MODEL_CLASS_MISMATCH,
    AGENT_VERSION_NOT_FOUND,
    AGENT_VERSION_NOT_PUBLISHED,
    NODE_AGENT_VERSION_INVALID,
    effective_model_class_for_version,
)
from farna.db.soft_delete import include_soft_deleted

__all__ = [
    "AGENT_NOT_EXECUTABLE",
    "AgentResolution",
    "agent_version_node_compatible",
    "load_agent_versions",
    "preview_agent_version",
    "resolve_agent_version",
    "validate_node_agent_version_bindings",
]

_ALLOWED_AGENT_VERSION_NODE_TYPES = frozenset({"sandbox_agent", "agent"})


@dataclass(frozen=True)
class AgentResolution:
    """Resolved agent version artefacts ready to persist on the immutable version row."""

    resolved_json: dict[str, Any]
    resolved_digest: str
    bundle_text: str
    bundle_digest: str
    provenance: Mapping[str, Any]


def _effective_definition_fields(version: AgentVersionInput, ancestors: Mapping[str, AgentVersionInput]) -> tuple[str | None, str | None, list[str]]:
    chain = [version]
    seen = {str(version.id)}
    cursor = version.parent_version_id
    while cursor is not None and str(cursor) not in seen:
        seen.add(str(cursor))
        parent = ancestors.get(str(cursor))
        if parent is None:
            break
        chain.append(parent)
        cursor = parent.parent_version_id
    harness: str | None = None
    model_class: str | None = None
    capabilities: list[str] = []
    for item in reversed(chain):
        if item.harness is not None:
            harness = item.harness
        if item.model_class is not None:
            model_class = item.model_class
        for capability in item.required_environment_capabilities:
            if capability not in capabilities:
                capabilities.append(capability)
    return harness, model_class, capabilities


def _validate_resolution_entry(version: AgentVersionInput, ancestors: Mapping[str, AgentVersionInput]) -> None:
    effective_harness, effective_model_class, capabilities = _effective_definition_fields(version, ancestors)
    validate_agent_version_definition(
        kind=version.kind,
        harness=effective_harness,
        model_class=effective_model_class,
        required_environment_capabilities=capabilities,
        subject=f"agent version '{version.id}'",
    )


def resolve_agent_version(
    version: AgentVersionInput,
    ancestors: Mapping[str, AgentVersionInput],
    *,
    snippets: Mapping[str, SnippetVersionInput],
    identity: AgentIdentity,
    resolved_model_id: str,
) -> AgentResolution:
    """Resolve a version and its ancestors into resolved_json, bundle bytes and both digests."""
    _validate_resolution_entry(version, ancestors)
    composition = resolve_composition(version, ancestors, snippets=snippets)
    resolved_model, resolved_digest = build_resolved_model_with_digest(composition, identity, resolved_model_id)
    bundle = build_runner_bundle(composition, identity, resolved_model_id)
    return AgentResolution(
        resolved_json=resolved_model,
        resolved_digest=resolved_digest,
        bundle_text=bundle.bundle_text,
        bundle_digest=bundle.bundle_digest,
        provenance=composition.provenance,
    )


def preview_agent_version(
    version: AgentVersionInput,
    ancestors: Mapping[str, AgentVersionInput],
    *,
    snippets: Mapping[str, SnippetVersionInput],
    identity: AgentIdentity,
    resolved_model_id: str,
) -> AgentResolution:
    """Preview a draft or version using the same resolver, including version/parent/snippet/override/removed provenance."""
    return resolve_agent_version(version, ancestors, snippets=snippets, identity=identity, resolved_model_id=resolved_model_id)


def agent_version_node_compatible(node_type: str | None, version_kind: str | None) -> bool:
    """Return True when a node type may bind an agent version of *version_kind*."""
    return bool(node_type) and AGENT_VERSION_KIND_NODE_TYPES.get(str(version_kind)) == str(node_type)


def _parse_uuid_text(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if value is None:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (AttributeError, TypeError, ValueError):
        return None


def _binding_error(node_id: str, error_code: str, detail: str) -> AgentVersionBindingError:
    return AgentVersionBindingError(f"{error_code}: node '{node_id}' {detail}", error_code=error_code)


def _node_field(node: Any, name: str, default: Any = None) -> Any:
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _validate_one_binding(node: Any, versions_by_id: dict[uuid.UUID, AgentVersion], *, require_uuid_node_id: bool) -> None:  # NOSONAR S3776 - one node-binding validation contract over documented pin arms
    raw_version = _node_field(node, "agent_version_id")
    node_id = str(_node_field(node, "id") or "")
    node_type = str(_node_field(node, "node_type") or "")
    if node_type not in _ALLOWED_AGENT_VERSION_NODE_TYPES:
        raise _binding_error(node_id, NODE_AGENT_VERSION_INVALID, f"agent_version_id is only allowed on sandbox_agent and agent nodes (node type is {node_type or 'unknown'})")
    if require_uuid_node_id and _parse_uuid_text(_node_field(node, "id")) is None:
        raise _binding_error(node_id, NODE_AGENT_VERSION_INVALID, "node id must be a UUID when agent_version_id is pinned")
    version_id = _parse_uuid_text(raw_version)
    if version_id is None:
        raise _binding_error(node_id, NODE_AGENT_VERSION_INVALID, "has an invalid agent_version_id value")
    version = versions_by_id.get(version_id)
    if version is None:
        raise _binding_error(node_id, AGENT_VERSION_NOT_FOUND, f"agent_version_id '{version_id}' does not resolve to an agent version in this organisation")
    if str(getattr(version, "status", None)) != "published":
        raise _binding_error(node_id, AGENT_VERSION_NOT_PUBLISHED, f"agent_version_id '{version_id}' is {getattr(version, 'status', None)!r}, not published")
    expected_node_type = AGENT_VERSION_KIND_NODE_TYPES.get(str(getattr(version, "kind", "")))
    if expected_node_type != node_type:
        raise _binding_error(node_id, AGENT_VERSION_KIND_MISMATCH, f"agent_version_id '{version_id}' has kind {getattr(version, 'kind', None)!r}, which is incompatible with node type {node_type!r}")
    raw_agent_id = _node_field(node, "agent_id")
    if raw_agent_id is not None:
        parsed_agent_id = _parse_uuid_text(raw_agent_id)
        if parsed_agent_id is None or parsed_agent_id != getattr(version, "agent_id", None):
            raise _binding_error(node_id, AGENT_VERSION_AGENT_MISMATCH, f"agent_id '{raw_agent_id}' does not match the agent of pinned version '{version_id}'")
    if getattr(version, "kind", None) == "harness":
        effective_model_class = effective_model_class_for_version(version)
        declared_model_class = _node_field(node, "model_class")
        if declared_model_class is not None and str(declared_model_class) != str(effective_model_class):
            raise _binding_error(node_id, AGENT_VERSION_MODEL_CLASS_MISMATCH, f"model_class '{declared_model_class}' conflicts with pinned version model class '{effective_model_class}'")
        try:
            validate_agent_version_for_publish(version, subject=f"harness version '{version_id}'")
        except AgentVersionValidationError as exc:
            raise _binding_error(node_id, exc.code, exc.detail) from None


async def validate_node_agent_version_bindings(  # NOSONAR S3776 - one graph binding validation sweep over node kinds
    session: Any,
    nodes: list[Any],
    org_id: uuid.UUID,
    *,
    require_uuid_node_ids: bool = True,
) -> None:
    """Validate declared per-node ``agent_version_id`` bindings across a graph.

    Shared by the REST/MCP/template writers, workflow import and collection
    install.  Composite template sub-graphs are walked recursively so a
    template cannot smuggle an unresolvable pin into a consuming pipeline.
    Template sub-nodes use schematic non-UUID ids re-IDed at expansion, so the
    UUID-id rule applies only to live/top-level nodes.
    Every pin is resolved by exact id only (there is no runtime "latest").
    """
    from farna.db.models.composite_template import CompositeTemplate

    all_nodes: list[tuple[Any, bool]] = []
    queue: list[tuple[Any, bool]] = [(node, require_uuid_node_ids) for node in (nodes or [])]
    seen_template_ids: set[uuid.UUID] = set()
    while queue:
        node, require_uuid = queue.pop(0)
        if node is None:
            continue
        all_nodes.append((node, require_uuid))
        node_type = str(_node_field(node, "node_type") or "")
        raw_ref = _node_field(node, "composite_ref")
        if node_type != "composite" and raw_ref is None:
            continue
        template_id = _parse_uuid_text(raw_ref)
        if template_id is None or template_id in seen_template_ids:
            continue
        seen_template_ids.add(template_id)
        template = (
            await session.execute(
                select(CompositeTemplate).where(
                    CompositeTemplate.id == template_id,
                    CompositeTemplate.organisation_id == org_id,
                    CompositeTemplate.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if template is None:
            continue
        sub_graph = getattr(template, "sub_pipeline_graph_json", None)
        if isinstance(sub_graph, dict):
            sub_nodes = sub_graph.get("nodes")
            if isinstance(sub_nodes, list):
                queue.extend((sub_node, False) for sub_node in sub_nodes)

    declared: list[tuple[Any, bool]] = []
    version_ids: set[uuid.UUID] = set()
    agent_only_nodes: list[tuple[Any, uuid.UUID]] = []
    agent_ids: set[uuid.UUID] = set()
    for node, require_uuid in all_nodes:
        raw_version = _node_field(node, "agent_version_id")
        if raw_version is not None:
            declared.append((node, require_uuid))
            parsed = _parse_uuid_text(raw_version)
            if parsed is not None:
                version_ids.add(parsed)
            continue
        parsed_agent = _parse_uuid_text(_node_field(node, "agent_id"))
        if parsed_agent is not None:
            agent_only_nodes.append((node, parsed_agent))
            agent_ids.add(parsed_agent)
    if not declared and not agent_only_nodes:
        return
    versions_by_id: dict[uuid.UUID, AgentVersion] = {}
    if version_ids:
        versions_by_id = await load_agent_versions(session, org_id, version_ids)
    for node, require_uuid in declared:
        _validate_one_binding(node, versions_by_id, require_uuid_node_id=require_uuid)
    for version_row in versions_by_id.values():
        parsed_version_agent_id = _parse_uuid_text(getattr(version_row, "agent_id", None))
        if parsed_version_agent_id is not None:
            agent_ids.add(parsed_version_agent_id)
    if not agent_ids:
        return
    agent_rows = list(
        (
            await session.execute(
                include_soft_deleted(
                    select(Agent).where(
                        Agent.organisation_id == org_id,
                        Agent.id.in_(agent_ids),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    agents_by_id = {row.id: row for row in agent_rows}
    for node, _require_uuid in declared:
        node_id = str(_node_field(node, "id") or "")
        parsed_version = _parse_uuid_text(_node_field(node, "agent_version_id"))
        pinned_version = versions_by_id.get(parsed_version) if parsed_version is not None else None
        agent_id = _parse_uuid_text(getattr(pinned_version, "agent_id", None)) if pinned_version is not None else None
        if agent_id is None:
            continue
        agent_row = agents_by_id.get(agent_id)
        if agent_row is not None and getattr(agent_row, "is_executable", True) is False:
            raise _binding_error(node_id, AGENT_NOT_EXECUTABLE, f"references non-executable agent blueprint '{agent_id}'")
    for node, agent_id in agent_only_nodes:
        node_id = str(_node_field(node, "id") or "")
        agent_row = agents_by_id.get(agent_id)
        if agent_row is not None and getattr(agent_row, "is_executable", True) is False:
            raise _binding_error(node_id, AGENT_NOT_EXECUTABLE, f"references non-executable agent blueprint '{agent_id}'")
