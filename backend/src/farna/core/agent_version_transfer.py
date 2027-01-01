"""Portable projection and import planning for versioned agents and snippets.

Shared by the workflow bundle importer/exporter, the library install path and
library preflight. Export emits pinned snippet/agent-version definitions with
source provenance and reference-only secret bindings (never credential values).
Import validates the same definition against the target organisation before any
write and materialises immutable snippet versions, the agent version row and its
write-once child rows.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.permissions import SECRET_USE_PERMISSION, PermissionDenied, resolve_required
from farna.core import agent_version_service as avs
from farna.core.agent_composition import (
    AGENT_KINDS,
    CAPABILITY_RE,
    HARNESS_TARGETS,
    MAX_EXTENDS_DEPTH,
    AgentCompositionError,
    AgentVersionInput,
    FileOperation,
    McpOperation,
    McpServerInput,
    SecretRefOperation,
    SnippetOperation,
    SnippetVersionInput,
    _expand_permissions,
    normalise_snippet_version,
    resolve_composition,
    validate_identifier,
)
from farna.core.pipeline_engine.git_content import GitContentRefError, validate_agent_git_content_values
from farna.core.secret_use import SecretUseActor, secret_reference_keys_in_text
from farna.db.crud.agent_errors import AgentValidationError
from farna.db.crud.agent_version import get_agent_version
from farna.db.models.agent import _VALID_SCHEMA_PROFILES, Agent
from farna.db.models.agent_version import (
    AGENT_VERSION_MCP_MODES,
    AGENT_VERSION_SNIPPET_MODES,
    AGENT_VERSION_SOURCES,
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
)
from farna.db.models.mcp_server import McpServer
from farna.db.models.secret import Secret
from farna.db.models.snippet import Snippet, SnippetVersion

__all__ = [
    "AgentVersionImportPlan",
    "PlannedParentVersion",
    "apply_agent_version_plan",
    "collect_imported_agent_slugs",
    "derive_imported_agent_slug",
    "ensure_imported_agent_slug",
    "export_agent_version_fields",
    "is_versioned_agent_entry",
    "materialize_agent_version",
    "plan_agent_version_import",
    "validate_agent_entry_content_pins",
]

_VERSIONED_KEYS: tuple[str, ...] = (
    "agent_version",
    "agent_version_id",
    "agent_version_source",
    "agent_version_status",
    "parent_version_id",
    "extends",
    "snippets",
    "snippet_refs",
    "files",
    "mcp_servers",
    "secret_refs",
    "harness",
    "model_class",
    "permissions_json",
)


@dataclass(frozen=True)
class AgentVersionImportPlan:
    """Validated, write-ready plan for one imported agent version."""

    version_no: int
    source: str
    kind: str
    publish: bool
    version_fields: dict[str, Any]
    new_snippets: tuple[Snippet, ...] = ()
    new_snippet_versions: tuple[SnippetVersion, ...] = ()
    snippet_rows: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    file_rows: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    mcp_rows: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    secret_ref_rows: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    is_executable: bool | None = None
    effective_harness: str | None = None
    effective_model_class: str | None = None
    snippet_inputs: Mapping[str, SnippetVersionInput] = field(default_factory=dict)
    composition_ancestors: Mapping[str, AgentVersionInput] = field(default_factory=dict)
    parent_snippet_inputs: Mapping[str, SnippetVersionInput] = field(default_factory=dict)


@dataclass(frozen=True)
class PlannedParentVersion:
    version_id: uuid.UUID
    agent_id: uuid.UUID
    slug: str
    version_no: int
    kind: str
    published: bool
    effective_harness: str | None
    effective_model_class: str | None
    parent_version_id: uuid.UUID | None
    version_fields: Mapping[str, Any]
    snippet_rows: tuple[dict[str, Any], ...]
    snippet_inputs: Mapping[str, SnippetVersionInput]
    file_rows: tuple[dict[str, Any], ...]
    mcp_rows: tuple[dict[str, Any], ...]
    secret_rows: tuple[dict[str, Any], ...]
    composition_ancestors: Mapping[str, AgentVersionInput]
    parent_snippet_inputs: Mapping[str, SnippetVersionInput]


def is_versioned_agent_entry(ad: Mapping[str, Any]) -> bool:
    """True when the bundle agent entry declares a versioned agent definition."""
    for key in _VERSIONED_KEYS:
        if key not in ad:
            continue
        value = ad[key]
        if value is None:
            continue
        if isinstance(value, (str, list, dict)) and not value:
            continue
        return True
    return False


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _positive_int(value: Any, *, field_name: str, agent_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"Agent '{agent_name}' declares an invalid {field_name}")
    return value


def _parse_permissions(value: Any, *, agent_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"Agent '{agent_name}' permissions_json must be an object")
    try:
        _expand_permissions(dict(value))
    except AgentCompositionError as exc:
        raise ValueError(f"Agent '{agent_name}' permissions_json is invalid: {exc.detail}") from None
    return {str(key): item for key, item in value.items()}


def _parse_capabilities(value: Any, *, agent_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Agent '{agent_name}' required_environment_capabilities must be a list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not CAPABILITY_RE.fullmatch(item):
            raise ValueError(f"Agent '{agent_name}' required_environment_capabilities entries must be bounded capability tokens")
        result.append(item)
    return result


def _schema_profile(value: Any, *, agent_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in _VALID_SCHEMA_PROFILES:
        raise ValueError(f"Agent '{agent_name}' schema_profile is invalid")
    return value


def _parse_is_executable(ad: Mapping[str, Any], agent_name: str) -> bool | None:
    if "is_executable" not in ad:
        return None
    value = ad.get("is_executable")
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"Agent '{agent_name}' is_executable must be a boolean")
    return value


def _parse_parent_version_id(value: Any, agent_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise ValueError(f"Agent '{agent_name}' parent_version_id must be a UUID") from None


def _parse_extends_target(agent_name: str, raw_extends: Any) -> tuple[str, int]:
    if not isinstance(raw_extends, Mapping):
        raise ValueError(f"Agent '{agent_name}' extends must be an object with agent and version")
    unknown = set(raw_extends) - {"agent", "version"}
    if unknown:
        raise ValueError(f"Agent '{agent_name}' extends has unsupported keys: {sorted(unknown)}")
    parent_slug = raw_extends.get("agent")
    if not isinstance(parent_slug, str) or not parent_slug:
        raise ValueError(f"Agent '{agent_name}' extends requires a parent agent slug")
    try:
        parent_slug = validate_identifier(parent_slug, "extends agent")
    except AgentCompositionError as exc:
        raise ValueError(f"Agent '{agent_name}' extends parent slug is invalid: {exc.detail}") from None
    parent_version_no = _positive_int(raw_extends.get("version"), field_name="extends version", agent_name=agent_name)
    return parent_slug, parent_version_no


def _planned_parent_by_id(
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None,
    parent_version_id: uuid.UUID | None,
) -> PlannedParentVersion | None:
    if not planned_parents or parent_version_id is None:
        return None
    for planned in planned_parents.values():
        if planned.version_id == parent_version_id:
            return planned
    return None


def _validated_planned_parent_id(planned: PlannedParentVersion, *, kind: str) -> uuid.UUID:
    if not planned.published:
        raise ValueError("agent_version_unpublished: parent_version_id must reference a published agent version")
    if planned.kind != kind:
        raise ValueError("agent_kind_mismatch: parent version has a different kind")
    if len(planned.composition_ancestors) + 1 > MAX_EXTENDS_DEPTH:
        raise ValueError("agent_parent_depth_exceeded: extends chain exceeds the depth cap")
    return planned.version_id


async def _parent_version_id_from_extends(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw_extends: Any,
) -> uuid.UUID:
    parent_slug, parent_version_no = _parse_extends_target(agent_name, raw_extends)
    parent_agent_id = (
        await session.execute(
            select(Agent.id).where(
                Agent.organisation_id == org_id,
                Agent.slug == parent_slug,
                Agent.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if parent_agent_id is None:
        raise ValueError(f"Agent '{agent_name}' extends parent agent '{parent_slug}' version {parent_version_no}, which was not found in this organisation")
    parent_row = (
        await session.execute(
            select(AgentVersion).where(
                AgentVersion.agent_id == parent_agent_id,
                AgentVersion.organisation_id == org_id,
                AgentVersion.version_no == parent_version_no,
            )
        )
    ).scalar_one_or_none()
    if parent_row is None:
        raise ValueError(f"Agent '{agent_name}' extends parent agent '{parent_slug}' version {parent_version_no}, which was not found in this organisation")
    return parent_row.id


async def _resolve_parent_version_id(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    ad: Mapping[str, Any],
    *,
    kind: str,
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None = None,
) -> uuid.UUID | None:
    raw_extends = ad.get("extends")
    raw_parent = ad.get("parent_version_id")
    if raw_extends is not None:
        if planned_parents:
            parent_slug, parent_version_no = _parse_extends_target(agent_name, raw_extends)
            planned = planned_parents.get((parent_slug, parent_version_no))
            if planned is not None:
                return _validated_planned_parent_id(planned, kind=kind)
        parent_id = await _parent_version_id_from_extends(session, org_id, agent_name, raw_extends)
    elif raw_parent is not None:
        parent_id = _parse_parent_version_id(raw_parent, agent_name)
        planned = _planned_parent_by_id(planned_parents, parent_id)
        if planned is not None:
            return _validated_planned_parent_id(planned, kind=kind)
    else:
        return None
    return await avs._validate_parent_chain(
        session,
        org_id=org_id,
        parent_version_id=parent_id,
        kind=kind,
        current_version_id=None,
    )


async def _effective_parent_model_fields(
    session: AsyncSession,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None = None,
) -> tuple[str | None, str | None]:
    if parent_version_id is None:
        return None, None
    planned = _planned_parent_by_id(planned_parents, parent_version_id)
    if planned is not None:
        return planned.effective_harness, planned.effective_model_class
    parent_row = await get_agent_version(session, parent_version_id, org_id=org_id)
    if parent_row is None:
        raise ValueError(f"parent_version_id '{parent_version_id}' does not resolve to an agent version in this organisation")
    chain = await avs._load_chain_rows(session, org_id=org_id, version=parent_row)
    harness = next((row.harness for row in chain if isinstance(row.harness, str) and row.harness), None)
    model_class = next((row.model_class for row in chain if isinstance(row.model_class, str) and row.model_class), None)
    return harness, model_class


def _version_kind(ad: Mapping[str, Any], agent_name: str) -> str:
    kind = ad.get("kind", "inline_llm")
    if not isinstance(kind, str) or kind not in AGENT_KINDS:
        raise ValueError(f"Agent '{agent_name}' declares unsupported kind {kind!r}")
    return kind


def _snippet_definition(agent_name: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Agent '{agent_name}' declares a malformed snippet definition")
    slug = raw.get("slug")
    kind = raw.get("kind")
    body = raw.get("body")
    if not isinstance(slug, str) or not isinstance(kind, str) or not isinstance(body, str):
        raise ValueError(f"Agent '{agent_name}' declares an incomplete snippet definition")
    version_no = _positive_int(raw.get("version", 1), field_name="snippet version", agent_name=agent_name)
    try:
        normalised_body, digest, config_json, display_name = normalise_snippet_version(
            kind=kind,
            slug=slug,
            body=body,
            config_json=raw.get("config_json"),
            name=raw.get("name"),
            body_sha256=raw.get("body_sha256"),
        )
    except AgentCompositionError as exc:
        raise ValueError(f"Agent '{agent_name}' snippet '{slug}' is invalid: {exc.detail}") from None
    return {
        "slug": slug,
        "kind": kind,
        "version": version_no,
        "body": normalised_body,
        "body_sha256": digest,
        "config_json": dict(config_json),
        "name": display_name or slug,
    }


def _same_snippet_version(existing: SnippetVersion, definition: Mapping[str, Any]) -> bool:
    expected_hash = definition["body_sha256"]
    expected_body = definition["body"]
    expected_config = definition["config_json"]
    return bool(existing.body_sha256 == expected_hash and existing.body == expected_body and dict(existing.config_json or {}) == expected_config)


async def _load_snippet(session: AsyncSession, org_id: uuid.UUID, slug: str) -> Snippet | None:
    return (
        await session.execute(
            select(Snippet).where(
                Snippet.organisation_id == org_id,
                Snippet.slug == slug,
                Snippet.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _load_snippet_version(session: AsyncSession, org_id: uuid.UUID, snippet_id: uuid.UUID, version_no: int) -> SnippetVersion | None:
    return (
        await session.execute(
            select(SnippetVersion).where(
                SnippetVersion.organisation_id == org_id,
                SnippetVersion.snippet_id == snippet_id,
                SnippetVersion.version_no == version_no,
            )
        )
    ).scalar_one_or_none()


@dataclass
class _SnippetPlanState:
    snippets_by_slug: dict[str, Snippet]
    versions_by_key: dict[tuple[str, int], SnippetVersion]
    new_snippets: list[Snippet]
    new_versions: list[SnippetVersion]
    definitions: list[dict[str, Any]]


async def _ensure_planned_snippet(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    state: _SnippetPlanState,
    definition: dict[str, Any],
) -> Snippet:
    slug = definition["slug"]
    kind = definition["kind"]
    snippet = state.snippets_by_slug.get(slug)
    if snippet is not None:
        if snippet.kind != kind:
            raise ValueError(f"Agent '{agent_name}' snippet '{slug}' has a different kind in this organisation")
        return snippet
    snippet = await _load_snippet(session, org_id, slug)
    if snippet is not None and snippet.kind != kind:
        raise ValueError(f"Agent '{agent_name}' snippet '{slug}' has a different kind in this organisation")
    if snippet is None:
        snippet = Snippet(id=uuid.uuid4(), organisation_id=org_id, name=definition["name"], slug=slug, kind=kind)
        state.new_snippets.append(snippet)
    state.snippets_by_slug[slug] = snippet
    return snippet


async def _ensure_planned_snippet_version(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID | None,
    agent_name: str,
    state: _SnippetPlanState,
    snippet: Snippet,
    definition: dict[str, Any],
) -> None:
    key = (definition["slug"], definition["version"])
    existing = state.versions_by_key.get(key)
    if existing is None:
        existing = await _load_snippet_version(session, org_id, snippet.id, definition["version"])
    if existing is not None:
        if not _same_snippet_version(existing, definition):
            raise ValueError(f"Agent '{agent_name}' snippet '{definition['slug']}' version {definition['version']} differs from this organisation's immutable version")
        state.versions_by_key[key] = existing
        return
    version = SnippetVersion(
        id=uuid.uuid4(),
        organisation_id=org_id,
        snippet_id=snippet.id,
        version_no=definition["version"],
        body=definition["body"],
        body_sha256=definition["body_sha256"],
        config_json=definition["config_json"],
        created_by=created_by,
    )
    state.new_versions.append(version)
    state.versions_by_key[key] = version


async def _plan_snippets(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID | None,
    agent_name: str,
    raw_definitions: Any,
) -> _SnippetPlanState:
    state = _SnippetPlanState({}, {}, [], [], [])
    if raw_definitions is None:
        return state
    if not isinstance(raw_definitions, list):
        raise ValueError(f"Agent '{agent_name}' snippets must be a list")
    for raw in raw_definitions:
        definition = _snippet_definition(agent_name, raw)
        snippet = await _ensure_planned_snippet(session, org_id, agent_name, state, definition)
        await _ensure_planned_snippet_version(session, org_id, created_by, agent_name, state, snippet, definition)
        state.definitions.append(definition)
    return state


async def _resolve_snippet_ref_version(
    session: AsyncSession,
    org_id: uuid.UUID,
    state: _SnippetPlanState,
    agent_name: str,
    raw: Mapping[str, Any],
) -> tuple[str, int, SnippetVersion]:
    raw_slug = raw.get("slug", raw.get("snippet"))
    if not isinstance(raw_slug, str) or not raw_slug:
        raise ValueError(f"Agent '{agent_name}' snippet reference has no snippet slug")
    version_no = _positive_int(raw.get("version", 1), field_name="snippet reference version", agent_name=agent_name)
    version = state.versions_by_key.get((raw_slug, version_no))
    if version is None:
        snippet = state.snippets_by_slug.get(raw_slug)
        if snippet is None:
            snippet = await _load_snippet(session, org_id, raw_slug)
            if snippet is not None:
                state.snippets_by_slug[raw_slug] = snippet
        if snippet is not None:
            version = await _load_snippet_version(session, org_id, snippet.id, version_no)
        if version is not None:
            state.versions_by_key[(raw_slug, version_no)] = version
    if version is None:
        raise ValueError(f"Agent '{agent_name}' snippet reference '{raw_slug}' version {version_no} was not found")
    return raw_slug, version_no, version


def _validate_snippet_ref_meta(
    raw: Any,
    index: int,
    agent_name: str,
    ordinals: set[int],
    override_targets: set[str],
) -> tuple[str, str, int]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Agent '{agent_name}' declares a malformed snippet reference")
    mode = raw.get("mode", "include")
    if not isinstance(mode, str) or mode not in AGENT_VERSION_SNIPPET_MODES:
        raise ValueError(f"Agent '{agent_name}' snippet reference mode is invalid")
    target_key = raw.get("target_key", raw.get("slug", raw.get("snippet")))
    if not isinstance(target_key, str) or not target_key or len(target_key) > 255:
        raise ValueError(f"Agent '{agent_name}' snippet reference target_key must be 1..255 characters")
    ordinal = raw.get("ordinal", index)
    if not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 0:
        raise ValueError(f"Agent '{agent_name}' snippet reference ordinal must be a non-negative integer")
    if ordinal in ordinals:
        raise ValueError(f"Agent '{agent_name}' snippet reference ordinals must be unique")
    ordinals.add(ordinal)
    if mode in ("override", "remove"):
        if target_key in override_targets:
            raise ValueError(f"Agent '{agent_name}' snippet target '{target_key}' has more than one override or remove operation")
        override_targets.add(target_key)
    return mode, target_key, ordinal


async def _plan_snippet_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw_refs: Any,
    state: _SnippetPlanState,
) -> list[dict[str, Any]]:
    if raw_refs is None:
        return [
            {
                "snippet_version_id": state.versions_by_key[(definition["slug"], definition["version"])].id,
                "mode": "include",
                "target_key": definition["slug"],
                "ordinal": ordinal,
            }
            for ordinal, definition in enumerate(state.definitions)
        ]
    if not isinstance(raw_refs, list):
        raise ValueError(f"Agent '{agent_name}' snippet_refs must be a list")
    rows: list[dict[str, Any]] = []
    ordinals: set[int] = set()
    override_targets: set[str] = set()
    for index, raw in enumerate(raw_refs):
        mode, target_key, ordinal = _validate_snippet_ref_meta(raw, index, agent_name, ordinals, override_targets)
        _slug, _version_no, version = await _resolve_snippet_ref_version(session, org_id, state, agent_name, raw)
        rows.append(
            {
                "snippet_version_id": version.id,
                "mode": mode,
                "target_key": target_key,
                "ordinal": ordinal,
            }
        )
    return rows


def _validate_files_rows(agent_name: str, raw_files: Any) -> list[dict[str, Any]]:
    if raw_files is None:
        return []
    if not isinstance(raw_files, list):
        raise ValueError(f"Agent '{agent_name}' files must be a list")
    try:
        return avs._validate_file_rows(raw_files)
    except AgentValidationError as exc:
        raise ValueError(f"Agent '{agent_name}' file definition is invalid: {exc}") from None


def _clean_mcp_rows_for_validation(raw_mcp: Any, agent_name: str) -> list[Mapping[str, Any]]:
    if raw_mcp is None:
        return []
    if not isinstance(raw_mcp, list):
        raise ValueError(f"Agent '{agent_name}' mcp_servers must be a list")
    cleaned: list[Mapping[str, Any]] = []
    for raw in raw_mcp:
        if not isinstance(raw, Mapping):
            raise ValueError(f"Agent '{agent_name}' declares a malformed MCP server reference")
        cleaned.append(raw)
    return cleaned


async def _mcp_server_by_id(session: AsyncSession, org_id: uuid.UUID, raw_id: Any) -> uuid.UUID | None:
    if not isinstance(raw_id, (str, uuid.UUID)):
        return None
    try:
        candidate = uuid.UUID(str(raw_id))
    except (TypeError, ValueError):
        return None
    server = (
        await session.execute(
            select(McpServer).where(
                McpServer.id == candidate,
                McpServer.organisation_id == org_id,
                McpServer.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    return server.id if server is not None else None


async def _mcp_server_by_name(session: AsyncSession, org_id: uuid.UUID, raw: Mapping[str, Any]) -> uuid.UUID | None:
    server_name = raw.get("mcp_server_name", raw.get("name"))
    if not isinstance(server_name, str) or not server_name:
        return None
    server = (
        await session.execute(
            select(McpServer).where(
                McpServer.organisation_id == org_id,
                McpServer.name == server_name,
                McpServer.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    return server.id if server is not None else None


async def _resolve_mcp_server_row(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw: Mapping[str, Any],
) -> Mapping[str, Any]:
    mode = raw.get("mode", "include")
    if not isinstance(mode, str) or mode not in AGENT_VERSION_MCP_MODES:
        raise ValueError(f"Agent '{agent_name}' MCP server mode is invalid")
    if mode == "remove":
        return raw
    server_id = await _mcp_server_by_id(session, org_id, raw.get("mcp_server_id"))
    if server_id is None:
        server_id = await _mcp_server_by_name(session, org_id, raw)
    row = dict(raw)
    if server_id is not None:
        row["mcp_server_id"] = str(server_id)
    return row


async def _resolve_mcp_server_ids(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw_rows: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    return [await _resolve_mcp_server_row(session, org_id, agent_name, raw) for raw in raw_rows]


async def _validate_mcp_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw_mcp: Any,
) -> list[dict[str, Any]]:
    raw_rows = _clean_mcp_rows_for_validation(raw_mcp, agent_name)
    resolved_raw = await _resolve_mcp_server_ids(session, org_id, agent_name, raw_rows)
    try:
        cleaned = await avs._validate_mcp_rows(session, org_id=org_id, rows=list(resolved_raw))
    except AgentValidationError as exc:
        raise ValueError(f"Agent '{agent_name}' MCP server reference is invalid: {exc}") from None
    return cleaned


async def _ensure_mcp_servers_approved(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    rows: list[dict[str, Any]],
) -> None:
    ids = {uuid.UUID(str(row["mcp_server_id"])) for row in rows if row.get("mode") != "remove"}
    if not ids:
        return
    servers = (
        (
            await session.execute(
                select(McpServer).where(
                    McpServer.id.in_(ids),
                    McpServer.organisation_id == org_id,
                    McpServer.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {server.id: server for server in servers}
    for server_id in sorted(ids):
        server = by_id.get(server_id)
        if server is None:
            raise ValueError(f"Agent '{agent_name}' MCP server {server_id} does not exist in this organisation")
        if server.approval_status != "approved":
            raise ValueError(f"Agent '{agent_name}' MCP server {server_id} is not approved")


async def _validate_secret_ref_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    raw_secret_refs: Any,
) -> list[dict[str, Any]]:
    if raw_secret_refs is None:
        return []
    if not isinstance(raw_secret_refs, list):
        raise ValueError(f"Agent '{agent_name}' secret_refs must be a list")
    try:
        cleaned = avs._validate_secret_ref_rows(raw_secret_refs, existing_by_env={})
    except AgentValidationError as exc:
        raise ValueError(f"Agent '{agent_name}' secret reference is invalid: {exc}") from None
    keys: set[str] = set()
    for row in cleaned:
        if row.get("mode") == "remove":
            continue
        raw_key = row.get("secret_key")
        if not isinstance(raw_key, str):
            raise ValueError(f"Agent '{agent_name}' secret reference is missing its secret_key")
        keys.add(raw_key.removeprefix("secretref://"))
    if keys:
        existing = set((await session.execute(select(Secret.key).where(Secret.organisation_id == org_id, Secret.key.in_(keys)))).scalars().all())
        missing = sorted(keys - existing)
        if missing:
            raise ValueError(f"Agent '{agent_name}' secret references missing vault keys: {', '.join(missing)}")
    return cleaned


def _resolve_harness_value(ad: Mapping[str, Any], fallback: Mapping[str, Any], agent_name: str, kind: str) -> str | None:
    raw_harness = ad.get("harness")
    if raw_harness is None:
        harness = _text(fallback.get("harness"))
    elif isinstance(raw_harness, str) and raw_harness in HARNESS_TARGETS:
        harness = raw_harness
    else:
        raise ValueError(f"Agent '{agent_name}' declares an unsupported harness target")
    if kind == "inline_llm" and harness is not None:
        raise ValueError(f"Agent '{agent_name}' inline_llm version must not declare a harness target")
    return harness


def _resolve_model_class_value(ad: Mapping[str, Any], fallback: Mapping[str, Any], agent_name: str) -> str | None:
    raw_model_class = ad.get("model_class")
    if raw_model_class is None:
        return _text(fallback.get("model_class"))
    try:
        return validate_identifier(raw_model_class, "model_class")
    except AgentCompositionError as exc:
        raise ValueError(f"Agent '{agent_name}' model_class is invalid: {exc.detail}") from None


def _resolve_agent_commands_value(ad: Mapping[str, Any], fallback: Mapping[str, Any], agent_name: str) -> list[str] | None:
    raw_commands = ad.get("agent_commands", fallback.get("agent_commands"))
    if raw_commands is None:
        return None
    if not isinstance(raw_commands, list) or any(not isinstance(item, str) or not item for item in raw_commands):
        raise ValueError(f"Agent '{agent_name}' agent_commands must be a list of non-empty strings")
    return list(raw_commands)


def _resolve_schema_values(ad: Mapping[str, Any], fallback: Mapping[str, Any], resolved: bool) -> tuple[Any, Any, str | None, str | None]:
    source = fallback if resolved else ad
    input_schema_id = source.get("input_schema_id") or None
    output_schema_id = source.get("output_schema_id") or None
    input_schema_version = (source.get("input_schema_version") or "latest") if input_schema_id is not None else None
    output_schema_version = (source.get("output_schema_version") or "latest") if output_schema_id is not None else None
    return input_schema_id, output_schema_id, input_schema_version, output_schema_version


def _validated_version_fields(
    ad: Mapping[str, Any],
    *,
    agent_name: str,
    kind: str,
    resolved_agent_fields: Mapping[str, Any] | None,
) -> dict[str, Any]:
    fallback = resolved_agent_fields or {}
    fallback_kind = fallback.get("kind")
    if isinstance(fallback_kind, str) and fallback_kind != kind:
        raise ValueError(f"Agent '{agent_name}' version kind {kind!r} does not match agent kind {fallback_kind!r}")
    harness = _resolve_harness_value(ad, fallback, agent_name, kind)
    model_class = _resolve_model_class_value(ad, fallback, agent_name)
    raw_budget = ad.get("token_budget", fallback.get("token_budget"))
    if raw_budget is not None and (not isinstance(raw_budget, int) or isinstance(raw_budget, bool) or raw_budget <= 0):
        raise ValueError(f"Agent '{agent_name}' token_budget must be a positive integer")
    agent_commands = _resolve_agent_commands_value(ad, fallback, agent_name)
    input_schema_id, output_schema_id, input_schema_version, output_schema_version = _resolve_schema_values(ad, fallback, resolved_agent_fields is not None)
    return {
        "harness": harness,
        "model_class": model_class,
        "prompt_template": ad.get("prompt_template", fallback.get("prompt_template")),
        "agent_commands": agent_commands,
        "token_budget": raw_budget,
        "parameter_schema_id": fallback.get("parameter_schema_id"),
        "input_schema_id": input_schema_id,
        "input_schema_version": input_schema_version,
        "output_schema_id": output_schema_id,
        "output_schema_version": output_schema_version,
        "schema_profile": _schema_profile(ad.get("schema_profile", fallback.get("schema_profile")), agent_name=agent_name),
        "required_environment_capabilities": _parse_capabilities(
            ad.get("required_environment_capabilities", fallback.get("required_environment_capabilities")),
            agent_name=agent_name,
        ),
        "permissions_json": _parse_permissions(ad.get("permissions_json"), agent_name=agent_name),
        "model_backend_id": fallback.get("model_backend_id"),
    }


def _schema_id(value: Any) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _clean_agent_commands_for_pin_check(agent_commands: Any) -> list[str] | None:
    if isinstance(agent_commands, list) and agent_commands and not any(not isinstance(item, str) or not item for item in agent_commands):
        return list(agent_commands)
    return None


def _validate_content_pins(agent_name: str, prompt_template: Any, agent_commands: Any) -> None:
    try:
        validate_agent_git_content_values(
            prompt_template=prompt_template if isinstance(prompt_template, str) else None,
            agent_commands=_clean_agent_commands_for_pin_check(agent_commands),
        )
    except GitContentRefError as exc:
        raise ValueError(f"Agent '{agent_name}' content pin check failed: {exc}") from None


def validate_agent_entry_content_pins(agent_name: str, ad: Mapping[str, Any]) -> None:
    """Apply the same save-time git-content pin gate every Agent write path runs."""
    _validate_content_pins(agent_name, ad.get("prompt_template"), ad.get("agent_commands"))


async def _load_mcp_servers_for_validation(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    rows: list[dict[str, Any]],
) -> dict[str, McpServer]:
    ids = {uuid.UUID(str(row["mcp_server_id"])) for row in rows if row.get("mode") != "remove"}
    if not ids:
        return {}
    servers = (
        (
            await session.execute(
                select(McpServer).where(
                    McpServer.id.in_(ids),
                    McpServer.organisation_id == org_id,
                    McpServer.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {server.id: server for server in servers}
    missing = sorted(str(server_id) for server_id in ids if server_id not in by_id)
    if missing:
        raise ValueError(f"Agent '{agent_name}' MCP server {', '.join(missing)} does not exist in this organisation")
    return {str(server_id): by_id[server_id] for server_id in ids}


def _composition_snippet_inputs(
    agent_name: str,
    snippet_rows: list[dict[str, Any]],
    snippet_state: _SnippetPlanState,
) -> dict[str, SnippetVersionInput]:
    snippets_by_id = {str(snippet.id): snippet for snippet in snippet_state.snippets_by_slug.values()}
    versions_by_id = {version.id: version for version in snippet_state.versions_by_key.values()}
    snippet_inputs: dict[str, SnippetVersionInput] = {}
    for row in snippet_rows:
        version = versions_by_id.get(row["snippet_version_id"])
        if version is None:
            raise ValueError(f"Agent '{agent_name}' snippet reference cannot be resolved for composition validation")
        snippet = snippets_by_id.get(str(version.snippet_id))
        if snippet is None:
            raise ValueError(f"Agent '{agent_name}' snippet definition cannot be resolved for composition validation")
        snippet_inputs[str(version.id)] = SnippetVersionInput(
            id=str(version.id),
            snippet_id=str(snippet.id),
            slug=snippet.slug,
            kind=snippet.kind,
            version_no=version.version_no,
            body=version.body,
            body_sha256=version.body_sha256,
            name=snippet.name,
            config_json=dict(version.config_json or {}),
        )
    return snippet_inputs


def _composition_mcp_operations(mcp_rows: list[dict[str, Any]], servers: Mapping[str, Any]) -> list[McpOperation]:
    mcp_ops: list[McpOperation] = []
    for row in mcp_rows:
        mode = str(row.get("mode") or "include")
        server_id = str(row["mcp_server_id"])
        if mode == "remove":
            mcp_ops.append(McpOperation(mode="remove", mcp_server_id=server_id))
            continue
        server = servers[server_id]
        effective_mode = "repin" if mode in ("override", "repin") else "include"
        mcp_ops.append(
            McpOperation(
                mode=effective_mode,
                mcp_server_id=server_id,
                server=McpServerInput(
                    mcp_server_id=str(server.id),
                    bundle_id=f"mcp-{server.id.hex[:16]}",
                    transport=server.transport,
                    approval_status=server.approval_status,
                    observed_tools_hash=server.tools_hash,
                    command=server.command,
                    endpoint=server.endpoint,
                    args=(),
                    env_refs=None,
                    header_refs=None,
                ),
                tools_hash=row.get("tools_hash"),
                allowed_tools=tuple(str(item) for item in (row.get("allowed_tools_json") or ())),
            )
        )
    return mcp_ops


def _operation_mode(row: Mapping[str, Any]) -> str:
    mode = row.get("mode")
    if mode == "remove":
        return "remove"
    if mode == "override":
        return "override"
    return "include"


def _composition_file_ops(file_rows: list[dict[str, Any]]) -> tuple[FileOperation, ...]:
    return tuple(
        FileOperation(
            path=str(row["path"]),
            mode=_operation_mode(row),
            content=row.get("content"),
            sha256=row.get("sha256"),
        )
        for row in file_rows
    )


def _composition_snippet_ops(snippet_rows: list[dict[str, Any]]) -> tuple[SnippetOperation, ...]:
    return tuple(
        SnippetOperation(
            mode=str(row["mode"]),
            target_key=str(row["target_key"]),
            snippet_version_id=str(row["snippet_version_id"]),
            ordinal=int(row["ordinal"]),
        )
        for row in snippet_rows
    )


def _composition_secret_ops(secret_rows: list[dict[str, Any]]) -> tuple[SecretRefOperation, ...]:
    return tuple(
        SecretRefOperation(
            mode=_operation_mode(row),
            env_var=str(row["env_var"]),
            secret_key=(str(row["secret_key"]) if isinstance(row.get("secret_key"), str) else None),
            purpose=(str(row["purpose"]) if isinstance(row.get("purpose"), str) else None),
        )
        for row in secret_rows
    )


def _field_permissions(fields: Mapping[str, Any]) -> dict[str, str | None]:
    return {str(key): value if isinstance(value, str) else None for key, value in dict(fields["permissions_json"]).items()}


def _validation_version_input(
    org_id: uuid.UUID,
    version_no: int,
    fields: Mapping[str, Any],
    snippet_rows: list[dict[str, Any]],
    file_rows: list[dict[str, Any]],
    mcp_ops: list[McpOperation],
    secret_rows: list[dict[str, Any]],
    *,
    parent_version_id: uuid.UUID | None = None,
) -> AgentVersionInput:
    return AgentVersionInput(
        id=str(uuid.uuid4()),
        agent_id="import-validation",
        organisation_id=str(org_id),
        version_no=version_no,
        status="published",
        kind="harness",
        parent_version_id=str(parent_version_id) if parent_version_id is not None else None,
        harness=str(fields["harness"]) if fields.get("harness") is not None else HARNESS_TARGETS[0],
        model_class=str(fields["model_class"]) if fields.get("model_class") is not None else "builder",
        snippets=_composition_snippet_ops(snippet_rows),
        files=_composition_file_ops(file_rows),
        mcp_servers=tuple(mcp_ops),
        secret_refs=_composition_secret_ops(secret_rows),
        permissions=_field_permissions(fields),
        required_environment_capabilities=tuple(str(item) for item in fields.get("required_environment_capabilities") or ()),
    )


async def _planned_parent_composition_context(
    session: AsyncSession,
    org_id: uuid.UUID,
    planned: PlannedParentVersion,
) -> tuple[dict[str, AgentVersionInput], dict[str, SnippetVersionInput]]:
    servers = await _load_mcp_servers_for_validation(session, org_id, planned.slug, list(planned.mcp_rows))
    parent_input = AgentVersionInput(
        id=str(planned.version_id),
        agent_id=str(planned.agent_id),
        organisation_id=str(org_id),
        version_no=planned.version_no,
        status="published",
        kind=planned.kind,
        parent_version_id=str(planned.parent_version_id) if planned.parent_version_id is not None else None,
        harness=planned.effective_harness,
        model_class=planned.effective_model_class,
        snippets=_composition_snippet_ops(list(planned.snippet_rows)),
        files=_composition_file_ops(list(planned.file_rows)),
        mcp_servers=tuple(_composition_mcp_operations(list(planned.mcp_rows), servers)),
        secret_refs=_composition_secret_ops(list(planned.secret_rows)),
        permissions=_field_permissions(planned.version_fields),
        required_environment_capabilities=tuple(str(item) for item in planned.version_fields.get("required_environment_capabilities") or ()),
    )
    ancestors = {**dict(planned.composition_ancestors), parent_input.id: parent_input}
    snippets = {**dict(planned.parent_snippet_inputs), **dict(planned.snippet_inputs)}
    return ancestors, snippets


async def _parent_composition_context(
    session: AsyncSession,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None = None,
) -> tuple[dict[str, AgentVersionInput], dict[str, SnippetVersionInput]]:
    if parent_version_id is None:
        return {}, {}
    planned = _planned_parent_by_id(planned_parents, parent_version_id)
    if planned is not None:
        return await _planned_parent_composition_context(session, org_id, planned)
    parent_row = await get_agent_version(session, parent_version_id, org_id=org_id)
    if parent_row is None:
        raise ValueError(f"parent_version_id '{parent_version_id}' does not resolve to an agent version in this organisation")
    parent_input, parent_ancestors, parent_snippets, _servers = await avs._build_resolver_inputs(
        session,
        org_id=org_id,
        version=parent_row,
        strict=False,
    )
    ancestors = {**parent_ancestors, parent_input.id: parent_input}
    return ancestors, parent_snippets


async def _validate_composition_contract(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    version_no: int,
    fields: Mapping[str, Any],
    snippet_state: _SnippetPlanState,
    snippet_rows: list[dict[str, Any]],
    file_rows: list[dict[str, Any]],
    mcp_rows: list[dict[str, Any]],
    secret_rows: list[dict[str, Any]],
    *,
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None = None,
    snippet_inputs: Mapping[str, SnippetVersionInput] | None = None,
) -> tuple[dict[str, AgentVersionInput], dict[str, SnippetVersionInput]]:
    """Validate the resolved-composition contract exactly as publish would."""
    if snippet_inputs is None:
        snippet_inputs = _composition_snippet_inputs(agent_name, snippet_rows, snippet_state)
    servers = await _load_mcp_servers_for_validation(session, org_id, agent_name, mcp_rows)
    mcp_ops = _composition_mcp_operations(mcp_rows, servers)
    parent_version_id = fields.get("parent_version_id")
    parent_id = parent_version_id if isinstance(parent_version_id, uuid.UUID) else None
    ancestors, parent_snippets = await _parent_composition_context(session, org_id, parent_id, planned_parents)
    validation_version = _validation_version_input(
        org_id,
        version_no,
        fields,
        snippet_rows,
        file_rows,
        mcp_ops,
        secret_rows,
        parent_version_id=parent_id,
    )
    try:
        resolve_composition(validation_version, ancestors, snippets={**parent_snippets, **snippet_inputs})
    except AgentCompositionError as exc:
        raise ValueError(f"Agent '{agent_name}' composition is invalid: {exc.code}: {exc.detail}") from None
    return ancestors, parent_snippets


def _snippet_definitions_have_secret_refs(raw_definitions: Any) -> bool:
    if not isinstance(raw_definitions, list):
        return False
    for definition in raw_definitions:
        if not isinstance(definition, Mapping):
            continue
        body = definition.get("body")
        if isinstance(body, str) and secret_reference_keys_in_text(body):
            return True
    return False


def _enforce_plan_secret_use(ad: Mapping[str, Any], secret_use_allowed: bool) -> None:
    if secret_use_allowed:
        return
    if ad.get("secret_refs") or _snippet_definitions_have_secret_refs(ad.get("snippets")):
        raise PermissionDenied(
            permission=SECRET_USE_PERMISSION,
            required_role=resolve_required(SECRET_USE_PERMISSION),
            actual_role=None,
            reason="not_granted",
        )


def _plan_publish_flag(ad: Mapping[str, Any], kind: str, agent_name: str) -> bool:
    raw_status = ad.get("agent_version_status")
    if raw_status is None:
        publish = kind == "harness"
    elif raw_status == "draft":
        publish = False
    elif raw_status in ("published", "archived"):
        publish = True
    else:
        raise ValueError(f"Agent '{agent_name}' declares an invalid agent_version_status")
    if publish and kind != "harness":
        raise ValueError(f"Agent '{agent_name}' inline_llm agent version cannot be imported as published")
    return publish


def _validate_published_model(agent_name: str, publish: bool, fields: Mapping[str, Any]) -> None:
    if not publish:
        return
    if fields["harness"] is None or fields["model_class"] is None:
        raise ValueError(f"Agent '{agent_name}' published harness version requires harness and model_class")
    try:
        avs._resolve_model_id(str(fields["model_class"]), version_id=uuid.uuid4())
    except AgentValidationError as exc:
        raise ValueError(f"Agent '{agent_name}' model_class cannot be resolved: {exc}") from None


def _normalise_plan_schema_ids(agent_name: str, fields: dict[str, Any]) -> None:
    for field_name in ("input_schema_id", "output_schema_id"):
        if fields[field_name] is None:
            continue
        parsed = _schema_id(fields[field_name])
        if parsed is None:
            raise ValueError(f"Agent '{agent_name}' {field_name} must be a schema UUID")
        fields[field_name] = parsed


async def _validate_plan_schema_refs(session: AsyncSession, org_id: uuid.UUID, fields: Mapping[str, Any]) -> None:
    for prefix in ("input", "output"):
        field = f"{prefix}_schema_id"
        await avs._validate_schema_pair(
            session,
            org_id=org_id,
            schema_id=fields[field],
            version=fields[f"{prefix}_schema_version"],
            field=field,
        )


async def plan_agent_version_import(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    ad: Mapping[str, Any],
    *,
    created_by: uuid.UUID | None,
    resolved_agent_fields: Mapping[str, Any] | None = None,
    secret_use_allowed: bool = False,
    planned_parents: Mapping[tuple[str, int], PlannedParentVersion] | None = None,
) -> AgentVersionImportPlan | None:
    """Validate one agent entry and return its write-ready version plan.

    Returns ``None`` for a legacy inline agent entry (no versioned fields).
    Raises ValueError with a clear message for any malformed definition,
    unresolved reference, profile violation, secret-key miss or immutable
    version conflict, and ``PermissionDenied`` when the entry declares secret
    references without the caller's effective ``secret.use`` permission.
    """
    if not is_versioned_agent_entry(ad):
        return None
    _enforce_plan_secret_use(ad, secret_use_allowed)
    raw_version = ad.get("agent_version")
    if raw_version is None:
        raise ValueError(f"Agent '{agent_name}' declares versioned content without a positive agent_version")
    version_no = _positive_int(raw_version, field_name="agent version", agent_name=agent_name)
    kind = _version_kind(ad, agent_name)
    raw_source = ad.get("agent_version_source", "import")
    if not isinstance(raw_source, str) or raw_source not in AGENT_VERSION_SOURCES:
        raise ValueError(f"Agent '{agent_name}' declares an invalid agent_version_source")
    publish = _plan_publish_flag(ad, kind, agent_name)
    fields = _validated_version_fields(ad, agent_name=agent_name, kind=kind, resolved_agent_fields=resolved_agent_fields)
    parent_version_id = await _resolve_parent_version_id(session, org_id, agent_name, ad, kind=kind, planned_parents=planned_parents)
    fields["parent_version_id"] = parent_version_id
    inherited_harness, inherited_model_class = await _effective_parent_model_fields(session, org_id, parent_version_id, planned_parents)
    effective_fields: dict[str, Any] = {
        "harness": fields.get("harness") if fields.get("harness") is not None else inherited_harness,
        "model_class": fields.get("model_class") if fields.get("model_class") is not None else inherited_model_class,
        "parent_version_id": parent_version_id,
    }
    _validate_published_model(agent_name, publish, effective_fields)
    is_executable = _parse_is_executable(ad, agent_name)
    _normalise_plan_schema_ids(agent_name, fields)
    await _validate_plan_schema_refs(session, org_id, fields)
    _validate_content_pins(agent_name, fields.get("prompt_template"), ad.get("agent_commands", fields.get("agent_commands")))

    snippet_state = await _plan_snippets(session, org_id, created_by, agent_name, ad.get("snippets"))
    snippet_rows = await _plan_snippet_rows(session, org_id, agent_name, ad.get("snippet_refs"), snippet_state)
    file_rows = _validate_files_rows(agent_name, ad.get("files"))
    mcp_rows = await _validate_mcp_rows(session, org_id, agent_name, ad.get("mcp_servers"))
    if publish:
        await _ensure_mcp_servers_approved(session, org_id, agent_name, mcp_rows)
    secret_rows = await _validate_secret_ref_rows(session, org_id, agent_name, ad.get("secret_refs"))
    composition_fields = {
        **fields,
        "harness": effective_fields["harness"],
        "model_class": effective_fields["model_class"],
    }
    snippet_inputs = _composition_snippet_inputs(agent_name, snippet_rows, snippet_state)
    composition_ancestors, parent_snippet_inputs = await _validate_composition_contract(
        session,
        org_id,
        agent_name,
        version_no,
        composition_fields,
        snippet_state,
        snippet_rows,
        file_rows,
        mcp_rows,
        secret_rows,
        planned_parents=planned_parents,
        snippet_inputs=snippet_inputs,
    )
    return AgentVersionImportPlan(
        version_no=version_no,
        source=raw_source,
        kind=kind,
        publish=publish,
        version_fields=fields,
        new_snippets=tuple(snippet_state.new_snippets),
        new_snippet_versions=tuple(snippet_state.new_versions),
        snippet_rows=tuple(snippet_rows),
        file_rows=tuple(file_rows),
        mcp_rows=tuple(mcp_rows),
        secret_ref_rows=tuple(secret_rows),
        is_executable=is_executable,
        effective_harness=effective_fields["harness"],
        effective_model_class=effective_fields["model_class"],
        snippet_inputs=snippet_inputs,
        composition_ancestors=composition_ancestors,
        parent_snippet_inputs=parent_snippet_inputs,
    )


async def collect_imported_agent_slugs(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    exclude_agent_id: uuid.UUID | None = None,
) -> set[str]:
    """Return the slugs already assigned to live agents in ``org_id``."""
    stmt = select(Agent.slug).where(
        Agent.organisation_id == org_id,
        Agent.slug.is_not(None),
    )
    if exclude_agent_id is not None:
        stmt = stmt.where(Agent.id != exclude_agent_id)
    return {str(slug) for slug in (await session.execute(stmt)).scalars().all()}


def derive_imported_agent_slug(agent_name: str, declared_slug: Any, taken_slugs: Collection[str]) -> str:
    """Return the org-unique slug an imported agent is assigned.

    Shared by :func:`ensure_imported_agent_slug` (the write path) and library
    preflight's planned-parent resolution so both agree on the slug an install
    will actually assign, including the ``-2``/``-3`` org-collision suffix.
    """
    slug = "".join(ch if (ch.isalnum() or ch == "-") else "-" for ch in agent_name.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug[:64].strip("-") or "agent"
    chosen = slug
    if isinstance(declared_slug, str) and declared_slug:
        with contextlib.suppress(AgentCompositionError):
            chosen = validate_identifier(declared_slug, "agent slug")
    if chosen in taken_slugs:
        suffix = 2
        while True:
            stem = chosen[: 64 - len(str(suffix)) - 1].rstrip("-")
            trial = f"{stem}-{suffix}"
            if trial not in taken_slugs:
                chosen = trial
                break
            suffix += 1
    return chosen


async def ensure_imported_agent_slug(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent: Agent,
    declared_slug: Any,
) -> str:
    """Assign a valid, org-unique slug to an imported agent before publishing."""
    taken = await collect_imported_agent_slugs(
        session,
        org_id,
        exclude_agent_id=getattr(agent, "id", None),
    )
    chosen = derive_imported_agent_slug(str(getattr(agent, "name", "") or ""), declared_slug, taken)
    agent.slug = chosen
    await session.flush()
    return chosen


async def apply_agent_version_plan(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    created_by: uuid.UUID | None,
    agent: Agent,
    plan: AgentVersionImportPlan,
    ad: Mapping[str, Any],
    warnings: list[str] | None = None,
    secret_use_actor: SecretUseActor | None = None,
) -> AgentVersion:
    """Apply an already-validated import plan, materialising rows and publishing.

    Any failure after this point (including publish validation) deliberately
    propagates so the caller's transaction or savepoint rolls back every row
    and attribute change this function made.
    """
    snippet_workspace_id = agent.workspace_id
    if plan.new_snippets and snippet_workspace_id is None and session.get_bind().dialect.name == "postgresql":
        from farna.db.crud.workspace import ensure_default_workspace

        snippet_workspace = await ensure_default_workspace(session, org_id=org_id, created_by=created_by)
        snippet_workspace_id = snippet_workspace.id
    for snippet in plan.new_snippets:
        snippet.workspace_id = snippet_workspace_id
        snippet.visibility = snippet.visibility or "org"
        session.add(snippet)
    for snippet_version in plan.new_snippet_versions:
        session.add(snippet_version)
    await session.flush()
    version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=org_id,
        agent_id=agent.id,
        version_no=plan.version_no,
        status="draft",
        kind=plan.kind,
        source=plan.source,
        created_by=created_by,
        **plan.version_fields,
    )
    session.add(version)
    await session.flush()
    for row in plan.snippet_rows:
        session.add(
            AgentVersionSnippet(
                organisation_id=org_id,
                agent_version_id=version.id,
                snippet_version_id=row["snippet_version_id"],
                mode=row["mode"],
                target_key=row["target_key"],
                ordinal=row["ordinal"],
            )
        )
    for row in plan.file_rows:
        session.add(AgentVersionFile(organisation_id=org_id, agent_version_id=version.id, **row))
    for row in plan.mcp_rows:
        session.add(AgentVersionMcpServer(organisation_id=org_id, agent_version_id=version.id, **row))
    for row in plan.secret_ref_rows:
        session.add(AgentVersionSecretRef(organisation_id=org_id, agent_version_id=version.id, **row))
    if plan.is_executable is not None:
        agent.is_executable = plan.is_executable
    await session.flush()
    if plan.publish:
        await ensure_imported_agent_slug(session, org_id, agent, ad.get("slug"))
        await avs.publish_agent_version_service(
            session,
            org_id=org_id,
            account_id=created_by,
            agent_id=agent.id,
            version_id=version.id,
            secret_use_actor=secret_use_actor,
        )
    elif warnings is not None and plan.kind == "harness":
        warnings.append(f"Agent '{agent.name}' harness agent version {plan.version_no} was imported as a draft and is not published.")
    return version


async def materialize_agent_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    created_by: uuid.UUID | None,
    agent: Agent,
    ad: Mapping[str, Any],
    resolved_agent_fields: Mapping[str, Any] | None = None,
    warnings: list[str] | None = None,
    plan: AgentVersionImportPlan | None = None,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
) -> AgentVersion | None:
    """Validate and materialise a portable or library-imported agent version."""
    if plan is None:
        plan = await plan_agent_version_import(
            session,
            org_id,
            getattr(agent, "name", "Imported Agent"),
            ad,
            created_by=created_by,
            resolved_agent_fields=resolved_agent_fields,
            secret_use_allowed=secret_use_allowed,
        )
    if plan is None:
        return None
    return await apply_agent_version_plan(
        session,
        org_id=org_id,
        created_by=created_by,
        agent=agent,
        plan=plan,
        ad=ad,
        warnings=warnings,
        secret_use_actor=secret_use_actor,
    )


# ---------------------------------------------------------------------------
# Export projection
# ---------------------------------------------------------------------------


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def _export_resolved_snippets(
    session: AsyncSession,
    org_id: uuid.UUID,
    resolved_json: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[Mapping[str, Any]] = []
    for key in ("roleSnippets", "guidanceSnippets"):
        raw_entries = resolved_json.get(key)
        if isinstance(raw_entries, list):
            entries.extend(entry for entry in raw_entries if isinstance(entry, Mapping))
    version_ids: set[uuid.UUID] = set()
    for entry in entries:
        parsed = _schema_id(entry.get("snippetVersionId"))
        if parsed is not None:
            version_ids.add(parsed)
    rows_by_id = await _load_export_snippet_versions(session, org_id, version_ids)
    definitions: dict[uuid.UUID, dict[str, Any]] = {}
    refs: list[dict[str, Any]] = []
    for ordinal, entry in enumerate(entries):
        parsed = _schema_id(entry.get("snippetVersionId"))
        if parsed is None or parsed not in rows_by_id:
            continue
        sv, snippet = rows_by_id[parsed]
        definitions[parsed] = _export_snippet_definition(sv, snippet)
        refs.append(
            {
                "snippet_version_id": str(sv.id),
                "slug": snippet.slug,
                "kind": snippet.kind,
                "version": sv.version_no,
                "mode": "include",
                "target_key": str(entry.get("targetKey") or snippet.slug),
                "ordinal": ordinal,
            }
        )
    return list(definitions.values()), refs


def _direct_snippet_defs(snippets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    defs_by_version: dict[str, dict[str, Any]] = {}
    for snippet in snippets:
        if not isinstance(snippet, dict):
            continue
        copied = dict(snippet)
        if "body_sha256" not in copied and isinstance(copied.get("body"), str):
            copied["body_sha256"] = _sha256_text(copied["body"])
        version_id = copied.get("snippet_version_id")
        if isinstance(version_id, str):
            defs_by_version[version_id] = copied
    return defs_by_version


def _ref_attr(ref: Any, name: str) -> Any:
    if isinstance(ref, Mapping):
        return ref.get(name)
    return getattr(ref, name, None)


def _direct_snippet_ref(ref: Any, ordinal_fallback: int, defs_by_version: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    version_id = _ref_attr(ref, "snippet_version_id")
    version_id_text = str(version_id) if version_id is not None else ""
    definition = defs_by_version.get(version_id_text, {})
    ordinal = _ref_attr(ref, "ordinal")
    target_key = _ref_attr(ref, "target_key")
    return {
        "snippet_version_id": version_id_text or None,
        "slug": definition.get("slug", target_key),
        "kind": definition.get("kind"),
        "version": definition.get("version", 1),
        "mode": _ref_attr(ref, "mode") or "include",
        "target_key": target_key or definition.get("slug"),
        "ordinal": ordinal if isinstance(ordinal, int) else ordinal_fallback,
    }


def _export_direct_snippets(refs: list[Any], snippets: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    defs_by_version = _direct_snippet_defs(snippets)
    exported_refs: list[dict[str, Any]] = []
    for ref in refs:
        if not isinstance(ref, dict) and not hasattr(ref, "mode"):
            continue
        exported_refs.append(_direct_snippet_ref(ref, len(exported_refs), defs_by_version))
    return list(defs_by_version.values()), exported_refs


def _export_snippet_definition(sv: SnippetVersion, snippet: Snippet) -> dict[str, Any]:
    return {
        "snippet_version_id": str(sv.id),
        "id": str(snippet.id),
        "slug": snippet.slug,
        "kind": snippet.kind,
        "version": sv.version_no,
        "body": sv.body,
        "body_sha256": sv.body_sha256,
        "config_json": dict(sv.config_json or {}),
        "name": snippet.name,
    }


async def _load_export_snippet_versions(
    session: AsyncSession,
    org_id: uuid.UUID,
    version_ids: set[uuid.UUID],
) -> dict[uuid.UUID, tuple[SnippetVersion, Snippet]]:
    if not version_ids:
        return {}
    rows = (
        await session.execute(
            select(SnippetVersion, Snippet)
            .join(Snippet, Snippet.id == SnippetVersion.snippet_id)
            .where(
                SnippetVersion.id.in_(version_ids),
                SnippetVersion.organisation_id == org_id,
                Snippet.organisation_id == org_id,
                Snippet.deleted_at.is_(None),
            )
        )
    ).all()
    return {sv.id: (sv, snippet) for sv, snippet in rows}


async def _export_child_snippets(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = (
        (
            await session.execute(
                select(AgentVersionSnippet)
                .where(
                    AgentVersionSnippet.organisation_id == org_id,
                    AgentVersionSnippet.agent_version_id == version.id,
                )
                .order_by(AgentVersionSnippet.ordinal, AgentVersionSnippet.id)
            )
        )
        .scalars()
        .all()
    )
    rows_by_id = await _load_export_snippet_versions(session, org_id, {row.snippet_version_id for row in rows})
    definitions: dict[uuid.UUID, dict[str, Any]] = {}
    refs: list[dict[str, Any]] = []
    for row in rows:
        pair = rows_by_id.get(row.snippet_version_id)
        if pair is None:
            continue
        sv, snippet = pair
        definitions[sv.id] = _export_snippet_definition(sv, snippet)
        refs.append(
            {
                "snippet_version_id": str(sv.id),
                "slug": snippet.slug,
                "kind": snippet.kind,
                "version": sv.version_no,
                "mode": row.mode or "include",
                "target_key": row.target_key,
                "ordinal": row.ordinal,
            }
        )
    return list(definitions.values()), refs


async def _db_files(session: AsyncSession, org_id: uuid.UUID, version: AgentVersion) -> list[dict[str, Any]]:
    rows = (await session.execute(select(AgentVersionFile).where(AgentVersionFile.organisation_id == org_id, AgentVersionFile.agent_version_id == version.id).order_by(AgentVersionFile.path))).scalars().all()
    return [
        {
            "path": row.path,
            "mode": row.mode or "include",
            "content": row.content,
            "sha256": row.sha256,
        }
        for row in rows
    ]


async def _export_files(session: AsyncSession, org_id: uuid.UUID, version: AgentVersion, resolved_json: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    resolved_files = resolved_json.get("files") if isinstance(resolved_json, dict) else None
    if isinstance(resolved_files, list):
        files: list[dict[str, Any]] = []
        for item in resolved_files:
            if not isinstance(item, Mapping):
                continue
            content = item.get("content")
            if not isinstance(content, str):
                continue
            sha = item.get("sha256") if isinstance(item.get("sha256"), str) else _sha256_text(content)
            files.append({"path": str(item.get("path") or ""), "mode": "include", "content": content, "sha256": sha})
        return files
    return await _db_files(session, org_id, version)


def _resolved_mcp_rows(resolved_mcp: list[Any]) -> list[dict[str, Any]]:
    raw_rows: list[dict[str, Any]] = []
    for item in resolved_mcp:
        if not isinstance(item, Mapping):
            continue
        raw_rows.append(
            {
                "mcp_server_id": str(item.get("mcpServerId") or ""),
                "mode": "include",
                "tools_hash": item.get("toolsHash"),
                "allowed_tools": item.get("allowedTools"),
            }
        )
    return raw_rows


async def _db_mcp_rows(session: AsyncSession, org_id: uuid.UUID, version: AgentVersion) -> list[dict[str, Any]]:
    rows = (await session.execute(select(AgentVersionMcpServer).where(AgentVersionMcpServer.organisation_id == org_id, AgentVersionMcpServer.agent_version_id == version.id).order_by(AgentVersionMcpServer.mcp_server_id))).scalars().all()
    return [
        {
            "mcp_server_id": str(row.mcp_server_id),
            "mode": row.mode or "include",
            "tools_hash": row.tools_hash,
            "allowed_tools": row.allowed_tools_json,
        }
        for row in rows
    ]


def _mcp_row_ids(raw_rows: list[dict[str, Any]]) -> set[uuid.UUID]:
    ids: set[uuid.UUID] = set()
    for row in raw_rows:
        parsed = _schema_id(row.get("mcp_server_id"))
        if parsed is not None:
            ids.add(parsed)
    return ids


async def _mcp_server_names(session: AsyncSession, org_id: uuid.UUID, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    servers = (await session.execute(select(McpServer).where(McpServer.organisation_id == org_id, McpServer.id.in_(ids)))).scalars().all()
    return {server.id: server.name for server in servers}


def _attach_mcp_server_names(raw_rows: list[dict[str, Any]], names: Mapping[uuid.UUID, str]) -> None:
    for row in raw_rows:
        parsed = _schema_id(row.get("mcp_server_id"))
        if parsed is not None and parsed in names:
            row["mcp_server_name"] = names[parsed]


async def _db_export_mcp_servers(session: AsyncSession, org_id: uuid.UUID, version: AgentVersion) -> list[dict[str, Any]]:
    raw_rows = await _db_mcp_rows(session, org_id, version)
    names = await _mcp_server_names(session, org_id, _mcp_row_ids(raw_rows))
    _attach_mcp_server_names(raw_rows, names)
    return raw_rows


async def _export_mcp_servers(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
    resolved_json: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    resolved_mcp = resolved_json.get("mcpServers") if isinstance(resolved_json, dict) else None
    if isinstance(resolved_mcp, list):
        raw_rows = _resolved_mcp_rows(resolved_mcp)
        names = await _mcp_server_names(session, org_id, _mcp_row_ids(raw_rows))
        _attach_mcp_server_names(raw_rows, names)
        return raw_rows
    return await _db_export_mcp_servers(session, org_id, version)


async def _db_secret_refs(session: AsyncSession, org_id: uuid.UUID, version: AgentVersion) -> list[dict[str, Any]]:
    rows_db = (await session.execute(select(AgentVersionSecretRef).where(AgentVersionSecretRef.organisation_id == org_id, AgentVersionSecretRef.agent_version_id == version.id).order_by(AgentVersionSecretRef.env_var))).scalars().all()
    return [
        {
            "env_var": row.env_var,
            "mode": row.mode or "include",
            "secret_key": row.secret_key,
            "purpose": row.purpose,
        }
        for row in rows_db
    ]


async def _export_secret_refs(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
    resolved_json: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    resolved_refs = resolved_json.get("secretRefs") if isinstance(resolved_json, dict) else None
    if isinstance(resolved_refs, list):
        rows: list[dict[str, Any]] = []
        for item in resolved_refs:
            if not isinstance(item, Mapping):
                continue
            reference = item.get("reference")
            rows.append(
                {
                    "env_var": item.get("envVar"),
                    "mode": "include",
                    "secret_key": reference,
                    "purpose": item.get("purpose"),
                }
            )
        return rows
    return await _db_secret_refs(session, org_id, version)


def _export_resolved_overrides(
    version: AgentVersion,
    resolved_json: Mapping[str, Any] | None,
) -> tuple[Any, Any, dict[str, Any], list[str]]:
    model_class = version.model_class
    harness = version.harness
    capabilities = list(version.required_environment_capabilities or [])
    permissions = dict(version.permissions_json or {})
    if resolved_json is None:
        return model_class, harness, permissions, capabilities
    model = resolved_json.get("model")
    if isinstance(model, Mapping) and isinstance(model.get("modelClass"), str):
        model_class = model.get("modelClass")
    resolved_harness = resolved_json.get("harness")
    if isinstance(resolved_harness, str):
        harness = resolved_harness
    resolved_permissions = resolved_json.get("permissions")
    if isinstance(resolved_permissions, Mapping):
        permissions = dict(resolved_permissions)
    resolved_caps = resolved_json.get("requiredEnvironmentCapabilities")
    if isinstance(resolved_caps, list):
        capabilities = [str(item) for item in resolved_caps]
    return model_class, harness, permissions, capabilities


async def _export_parent_extends(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> dict[str, Any] | None:
    if version.parent_version_id is None:
        return None
    parent = await get_agent_version(session, version.parent_version_id, org_id=org_id)
    if parent is None:
        raise ValueError(f"Agent version '{version.id}' parent '{version.parent_version_id}' cannot be exported because it is missing")
    parent_agent = (
        await session.execute(
            select(Agent).where(
                Agent.id == parent.agent_id,
                Agent.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if parent_agent is None or not isinstance(parent_agent.slug, str) or not parent_agent.slug:
        raise ValueError(f"Agent version '{version.id}' parent agent cannot be exported because it is missing or has no slug")
    return {"agent": parent_agent.slug, "version": parent.version_no}


def _version_or_agent_field(version: AgentVersion, agent: Agent, attr: str) -> Any:
    value = getattr(version, attr)
    return value if value is not None else getattr(agent, attr, None)


async def _export_child_version_payload(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> dict[str, Any]:
    snippet_defs, snippet_refs = await _export_child_snippets(session, org_id, version)
    return {
        "snippet_defs": snippet_defs,
        "snippet_refs": snippet_refs,
        "files": await _db_files(session, org_id, version),
        "mcp_servers": await _db_export_mcp_servers(session, org_id, version),
        "secret_refs": await _db_secret_refs(session, org_id, version),
        "model_class": version.model_class,
        "harness": version.harness,
        "permissions": dict(version.permissions_json or {}),
        "capabilities": list(version.required_environment_capabilities or []),
    }


async def _export_root_version_payload(
    session: AsyncSession,
    org_id: uuid.UUID,
    version: AgentVersion,
    refs: list[Any],
    snippets: list[dict[str, Any]],
    resolved_json: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if resolved_json is not None:
        snippet_defs, snippet_refs = await _export_resolved_snippets(session, org_id, resolved_json)
    else:
        snippet_defs, snippet_refs = _export_direct_snippets(refs, snippets)
    model_class, harness, permissions, capabilities = _export_resolved_overrides(version, resolved_json)
    return {
        "snippet_defs": snippet_defs,
        "snippet_refs": snippet_refs,
        "files": await _export_files(session, org_id, version, resolved_json),
        "mcp_servers": await _export_mcp_servers(session, org_id, version, resolved_json),
        "secret_refs": await _export_secret_refs(session, org_id, version, resolved_json),
        "model_class": model_class,
        "harness": harness,
        "permissions": permissions,
        "capabilities": capabilities,
    }


async def export_agent_version_fields(
    session: AsyncSession,
    agent: Agent,
    version: AgentVersion,
    refs: list[Any],
    snippets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project a published/archived agent version into portable bundle fields."""
    org_id = agent.organisation_id
    resolved_json = version.resolved_json if isinstance(version.resolved_json, Mapping) else None
    if version.parent_version_id is not None:
        payload = await _export_child_version_payload(session, org_id, version)
    else:
        payload = await _export_root_version_payload(session, org_id, version, refs, snippets, resolved_json)
    fields: dict[str, Any] = {
        "kind": version.kind,
        "agent_version_id": str(version.id),
        "agent_version": version.version_no,
        "agent_version_source": version.source,
        "agent_version_status": version.status,
        "slug": getattr(agent, "slug", None),
        "is_executable": bool(getattr(agent, "is_executable", True)),
        "parent_version_id": str(version.parent_version_id) if version.parent_version_id is not None else None,
        "harness": payload["harness"],
        "model_class": payload["model_class"],
        "prompt_template": _version_or_agent_field(version, agent, "prompt_template"),
        "token_budget": _version_or_agent_field(version, agent, "token_budget"),
        "agent_commands": _version_or_agent_field(version, agent, "agent_commands"),
        "schema_profile": version.schema_profile,
        "required_environment_capabilities": payload["capabilities"],
        "permissions_json": payload["permissions"],
        "snippets": payload["snippet_defs"],
        "snippet_refs": payload["snippet_refs"],
        "files": payload["files"],
        "mcp_servers": payload["mcp_servers"],
        "secret_refs": payload["secret_refs"],
    }
    parent_extends = await _export_parent_extends(session, org_id, version)
    if parent_extends is not None:
        fields["extends"] = parent_extends
    return fields
