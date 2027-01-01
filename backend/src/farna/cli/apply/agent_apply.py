"""Agent and agent-version planning and execution for ``farna-control apply``.

Agents are applied additively by slug and immutable version number. A repeated
declaration with the same canonical content digest is a no-op; the same version
with different content blocks the entity instead of overwriting a published or
archived version. Published references (extends parents, snippet versions, MCP
servers, secret references, model backends, schemas, parameter schemas) are
preflighted at plan time. Nothing is deleted or pruned.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from farna.cli.apply.executor import ApplyHttpError, _find, _record_entity_failure, resolve_entity_workspace_id
from farna.cli.apply.models import (
    AgentEntity,
    AgentVersionEntity,
    ApplyEntityResolutionError,
    EntitySet,
)
from farna.cli.apply.plan import (
    KIND_AGENT,
    KIND_BACKEND,
    KIND_SCHEMA,
    KIND_SNIPPET,
    STATUS_CREATED,
    canonical_hash,
)
from farna.core.agent_composition import HARNESS_TARGETS

if TYPE_CHECKING:
    from farna.cli.apply.executor import ApplyExecutor

_AGENTS = "agents"
_AGENT_COMMANDS = "agent_commands"
_ALLOWED_TOOLS = "allowed_tools"
_ARCHIVED = "archived"
_CONTENT = "content"
_DESCRIPTION = "description"
_ENV_VAR = "env_var"
_HARNESS = "harness"
_INCLUDE = "include"
_INPUT_SCHEMA_ID = "input_schema_id"
_INPUT_SCHEMA_VERSION = "input_schema_version"
_MCP_SERVERS = "mcp_servers"
_MCP_SERVER_ID = "mcp_server_id"
_MODEL_BACKEND_ID = "model_backend_id"
_MODEL_CLASS = "model_class"
_ORDINAL = "ordinal"
_OUTPUT_SCHEMA_ID = "output_schema_id"
_OUTPUT_SCHEMA_VERSION = "output_schema_version"
_PARAMETER_SCHEMA_ID = "parameter_schema_id"
_PARENT_VERSION_ID = "parent_version_id"
_PROMPT_TEMPLATE = "prompt_template"
_PUBLISHED = "published"
_PURPOSE = "purpose"
_REMOVE = "remove"
_REQUIRED_ENVIRONMENT_CAPABILITIES = "required_environment_capabilities"
_SCHEMA_PROFILE = "schema_profile"
_SECRET_REFS = "secret_refs"
_SHA256 = "sha256"
_SNIPPETS = "snippets"
_SNIPPET_VERSION_ID = "snippet_version_id"
_STATUS = "status"
_TARGET_KEY = "target_key"
_TEMPLATE_ID = "template_id"
_TOKEN_BUDGET = "token_budget"
_TOOLS_HASH = "tools_hash"
_VERSIONS = "versions"
_VERSION_NO = "version_no"

_TOOLS_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_CREATE_FIELDS = (_PROMPT_TEMPLATE, _MODEL_BACKEND_ID, _INPUT_SCHEMA_ID, _OUTPUT_SCHEMA_ID)


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _schema_version(schema_id: Any, version: str | None) -> str | None:
    if schema_id is None:
        return None
    return version or "latest"


def content_digest(view: dict[str, Any]) -> str:
    """Canonical digest of an agent version view, excluding publication state."""
    return canonical_hash({key: value for key, value in view.items() if key != _PUBLISHED})


def _valid_tools_hash(value: Any) -> bool:
    return isinstance(value, str) and _TOOLS_HASH_PATTERN.fullmatch(value) is not None


def _sorted_snippet_views(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda entry: (int(entry[_ORDINAL]), str(entry[_TARGET_KEY])))


def _item_mode(item: dict[str, Any]) -> str:
    return str(item.get("mode") or _INCLUDE)


def normalise_live_version(response: dict[str, Any], agent_kind: str) -> dict[str, Any]:
    """Normalise an API AgentVersionResponse into the apply managed-view shape."""
    snippets = [
        {
            "mode": _item_mode(item),
            _TARGET_KEY: str(item[_TARGET_KEY]),
            _SNIPPET_VERSION_ID: None if item.get("mode") == _REMOVE else _as_str(item.get(_SNIPPET_VERSION_ID)),
            _ORDINAL: int(item.get(_ORDINAL, 0)),
        }
        for item in response.get(_SNIPPETS) or []
    ]
    files = [
        {
            "path": str(item["path"]),
            "mode": _item_mode(item),
            _CONTENT: item.get(_CONTENT),
            _SHA256: item.get(_SHA256),
        }
        for item in response.get("files") or []
    ]
    mcp_servers = [
        {
            _MCP_SERVER_ID: str(item[_MCP_SERVER_ID]),
            "mode": _item_mode(item),
            _TOOLS_HASH: item.get(_TOOLS_HASH),
            _ALLOWED_TOOLS: None if item.get(_ALLOWED_TOOLS) is None else sorted(str(tool) for tool in item[_ALLOWED_TOOLS]),
        }
        for item in response.get(_MCP_SERVERS) or []
    ]
    secret_refs = [
        {
            _ENV_VAR: str(item[_ENV_VAR]),
            "mode": _item_mode(item),
            _PURPOSE: None if item.get("mode") == _REMOVE else item.get(_PURPOSE),
        }
        for item in response.get(_SECRET_REFS) or []
    ]
    view: dict[str, Any] = {
        "version": int(response[_VERSION_NO]),
        _PARENT_VERSION_ID: _as_str(response.get(_PARENT_VERSION_ID)),
        _HARNESS: response.get(_HARNESS),
        _MODEL_CLASS: response.get(_MODEL_CLASS),
        _PROMPT_TEMPLATE: response.get(_PROMPT_TEMPLATE),
        _MODEL_BACKEND_ID: _as_str(response.get(_MODEL_BACKEND_ID)),
        _AGENT_COMMANDS: None if response.get(_AGENT_COMMANDS) is None else list(response[_AGENT_COMMANDS]),
        _TOKEN_BUDGET: response.get(_TOKEN_BUDGET),
        _PARAMETER_SCHEMA_ID: _as_str(response.get(_PARAMETER_SCHEMA_ID)),
        _INPUT_SCHEMA_ID: _as_str(response.get(_INPUT_SCHEMA_ID)),
        _INPUT_SCHEMA_VERSION: response.get(_INPUT_SCHEMA_VERSION),
        _OUTPUT_SCHEMA_ID: _as_str(response.get(_OUTPUT_SCHEMA_ID)),
        _OUTPUT_SCHEMA_VERSION: response.get(_OUTPUT_SCHEMA_VERSION),
        _SCHEMA_PROFILE: response.get(_SCHEMA_PROFILE),
        _REQUIRED_ENVIRONMENT_CAPABILITIES: sorted(str(item) for item in response.get(_REQUIRED_ENVIRONMENT_CAPABILITIES) or []),
        "permissions": dict(response.get("permissions_json") or {}),
        _SNIPPETS: _sorted_snippet_views(snippets),
        "files": sorted(files, key=lambda entry: str(entry["path"]).lower()),
        _MCP_SERVERS: sorted(mcp_servers, key=lambda entry: str(entry[_MCP_SERVER_ID])),
        _SECRET_REFS: sorted(secret_refs, key=lambda entry: str(entry[_ENV_VAR])),
    }
    if agent_kind == _HARNESS:
        view[_PUBLISHED] = response.get(_STATUS) == _PUBLISHED
    return view


def _declared_agent_version(entity_set: EntitySet, agent_slug: str, version_no: int) -> tuple[AgentEntity, AgentVersionEntity] | None:
    for agent in entity_set.agents:
        if agent.slug != agent_slug:
            continue
        for version in agent.versions:
            if version.version == version_no:
                return agent, version
    return None


def _declared_snippet_version(entity_set: EntitySet, slug: str, version_no: int) -> bool:
    for snippet in entity_set.snippets:
        if snippet.slug != slug:
            continue
        return any(version.version == version_no for version in snippet.versions)
    return False


@dataclass(frozen=True)
class ResolvedAgentVersion:
    """One fully resolved declared agent version with payload and view parts."""

    agent_kind: str
    entity: AgentVersionEntity
    live_id: str | None
    live_status: str | None
    parent_version_id: str | None
    parent_view_ref: str | None
    view: dict[str, Any]
    payload_snippets: list[dict[str, Any]]
    payload_files: list[dict[str, Any]]
    payload_mcp: list[dict[str, Any]]
    payload_secrets: list[dict[str, Any]]

    def _common_payload(self) -> dict[str, Any]:
        entity = self.entity
        return {
            _PARENT_VERSION_ID: self.parent_version_id,
            _HARNESS: entity.harness,
            _MODEL_CLASS: entity.model_class,
            _MODEL_BACKEND_ID: _as_str(entity.model_backend_id),
            _PROMPT_TEMPLATE: entity.prompt_template,
            _AGENT_COMMANDS: None if entity.agent_commands is None else list(entity.agent_commands),
            _TOKEN_BUDGET: entity.token_budget,
            _PARAMETER_SCHEMA_ID: _as_str(entity.parameter_schema_id),
            _INPUT_SCHEMA_ID: _as_str(entity.input_schema_id),
            _INPUT_SCHEMA_VERSION: _schema_version(entity.input_schema_id, entity.input_schema_version),
            _OUTPUT_SCHEMA_ID: _as_str(entity.output_schema_id),
            _OUTPUT_SCHEMA_VERSION: _schema_version(entity.output_schema_id, entity.output_schema_version),
            _SCHEMA_PROFILE: entity.schema_profile,
            _REQUIRED_ENVIRONMENT_CAPABILITIES: list(entity.required_environment_capabilities),
            "permissions_json": dict(entity.permissions),
            _SNIPPETS: self.payload_snippets,
            "files": self.payload_files,
            _MCP_SERVERS: self.payload_mcp,
            _SECRET_REFS: self.payload_secrets,
        }

    def create_payload(self) -> dict[str, Any]:
        """POST body for a new draft version."""
        return {"kind": self.agent_kind, **self._common_payload()}

    def update_payload(self) -> dict[str, Any]:
        """PATCH body for an existing draft version."""
        return self._common_payload()


def _resolve_parent(  # NOSONAR S3776 - ordered parent reference resolution across extends, name and slug arms
    agent: AgentEntity,
    version: AgentVersionEntity,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    *,
    for_execution: bool,
    agent_blocked: dict[str, str],
) -> tuple[str | None, str | None]:
    if version.extends is None:
        return None, None
    parent_slug = version.extends.agent
    parent_no = version.extends.version
    current_agents: dict[str, dict[str, Any]] = current_entities.get(KIND_AGENT) or {}
    parent_agent = current_agents.get(parent_slug)
    parent_live = (parent_agent.get(_VERSIONS) or {}).get(parent_no) if parent_agent is not None else None
    if parent_live is not None:
        if parent_live.get(_STATUS) != _PUBLISHED:
            msg = f"agent version {parent_slug} v{parent_no} is not published"
            raise ApplyEntityResolutionError(msg)
        if parent_agent is not None and parent_agent.get("kind") != agent.kind:
            msg = f"extends parent {parent_slug} has kind {parent_agent.get('kind')!r}, expected {agent.kind!r}"
            raise ApplyEntityResolutionError(msg)
        parent_id = _as_str(parent_live.get("id"))
        return parent_id, parent_id
    declared = _declared_agent_version(entity_set, parent_slug, parent_no)
    if declared is None:
        msg = f"extends parent agent {parent_slug!r} version {parent_no} not found in target org or apply config"
        raise ApplyEntityResolutionError(msg)
    declared_agent, _declared_version = declared
    if declared_agent.kind != agent.kind:
        msg = f"extends parent {parent_slug} has kind {declared_agent.kind!r}, expected {agent.kind!r}"
        raise ApplyEntityResolutionError(msg)
    if declared_agent.kind != _HARNESS:
        msg = f"declared extends parent agent {parent_slug!r} is inline_llm and cannot be published by apply"
        raise ApplyEntityResolutionError(msg)
    blocked_reason = agent_blocked.get(parent_slug)
    if blocked_reason is not None:
        msg = f"extends parent agent {parent_slug!r} blocked upstream: {blocked_reason}"
        raise ApplyEntityResolutionError(msg)
    if for_execution:
        msg = f"extends parent agent {parent_slug!r} version {parent_no} is not published upstream"
        raise ApplyEntityResolutionError(msg)
    if parent_slug == agent.slug and parent_no > version.version:
        msg = f"extends parent {parent_slug} v{parent_no} cannot be created before v{version.version}"
        raise ApplyEntityResolutionError(msg)
    return None, f"declared:{parent_slug}:{parent_no}"


def _resolve_snippets(  # NOSONAR S3776 - snippet reference resolution across declared and server bundles
    version: AgentVersionEntity,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    *,
    for_execution: bool,
    snippet_blocked: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    current_snippets: dict[str, dict[str, Any]] = current_entities.get(KIND_SNIPPET) or {}
    payload_specs: list[dict[str, Any]] = []
    view_specs: list[dict[str, Any]] = []
    for ref in version.snippets:
        target_key = ref.target_key or ref.snippet
        ordinal = ref.ordinal or 0
        payload_id: str | None = None
        view_id: str | None = None
        if ref.mode != _REMOVE:
            assert ref.version is not None
            snippet_record = current_snippets.get(ref.snippet)
            live_version = (snippet_record.get(_VERSIONS) or {}).get(ref.version) if snippet_record is not None else None
            if live_version is not None:
                payload_id = _as_str(live_version.get("id"))
                view_id = payload_id
            else:
                if not _declared_snippet_version(entity_set, ref.snippet, ref.version):
                    msg = f"snippet {ref.snippet!r} version {ref.version} not found in target org or apply config"
                    raise ApplyEntityResolutionError(msg)
                if ref.snippet in snippet_blocked:
                    msg = f"snippet {ref.snippet!r} blocked upstream"
                    raise ApplyEntityResolutionError(msg)
                if for_execution:
                    msg = f"snippet {ref.snippet!r} version {ref.version} was not created upstream"
                    raise ApplyEntityResolutionError(msg)
                view_id = f"declared:{ref.snippet}:{ref.version}"
        payload_specs.append({"mode": ref.mode, _TARGET_KEY: target_key, _SNIPPET_VERSION_ID: payload_id, _ORDINAL: ordinal})
        view_specs.append({"mode": ref.mode, _TARGET_KEY: target_key, _SNIPPET_VERSION_ID: view_id, _ORDINAL: ordinal})
    return _sorted_snippet_views(payload_specs), _sorted_snippet_views(view_specs)


def _resolve_mcp(  # NOSONAR S3776 - MCP reference resolution across inline, declared and server arms
    version: AgentVersionEntity,
    current_entities: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    context: dict[str, Any] = current_entities.get(_MCP_SERVERS) or {}
    payload_specs: list[dict[str, Any]] = []
    view_specs: list[dict[str, Any]] = []
    for ref in version.mcp_servers:
        error = context.get("error")
        if error:
            msg = f"cannot resolve MCP references: {error}"
            raise ApplyEntityResolutionError(msg)
        by_id: dict[str, dict[str, Any]] = context.get("by_id") or {}
        by_name: dict[str, list[dict[str, Any]]] = context.get("by_name") or {}
        by_bundle_id: dict[str, list[dict[str, Any]]] = context.get("by_bundle_id") or {}
        label = ref.name if ref.name is not None else str(ref.mcp_server_id)
        row: dict[str, Any] | None
        if ref.mcp_server_id is not None:
            row = by_id.get(str(ref.mcp_server_id))
        else:
            assert ref.name is not None
            matches = list(by_name.get(ref.name) or []) or list(by_bundle_id.get(ref.name) or [])
            if len(matches) > 1:
                msg = f"MCP server name {ref.name!r} is ambiguous ({len(matches)} matches)"
                raise ApplyEntityResolutionError(msg)
            row = matches[0] if matches else None
        if row is None:
            msg = f"MCP server {label!r} not found in target org (apply never auto-creates MCP servers)"
            raise ApplyEntityResolutionError(msg)
        server_id = str(row["id"])
        tools_hash: str | None = None
        allowed_tools: list[str] | None = None
        if ref.mode != _REMOVE:
            if row.get("approval_status") != "approved":
                msg = f"MCP server {label!r} is not approved"
                raise ApplyEntityResolutionError(msg)
            if row.get("transport") not in ("stdio", "http"):
                msg = f"MCP server {label!r} transport {row.get('transport')!r} is not supported"
                raise ApplyEntityResolutionError(msg)
            observed = row.get(_TOOLS_HASH)
            if not _valid_tools_hash(observed):
                msg = f"MCP server {label!r} has no valid observed tools_hash"
                raise ApplyEntityResolutionError(msg)
            if ref.tools_hash is not None and ref.tools_hash != observed:
                msg = f"MCP server {label!r} tools_hash does not match the observed server hash"
                raise ApplyEntityResolutionError(msg)
            tools_hash = str(observed)
            if ref.allowed_tools is not None:
                allowed_tools = sorted(ref.allowed_tools)
        spec = {
            _MCP_SERVER_ID: server_id,
            "mode": ref.mode,
            _TOOLS_HASH: tools_hash,
            _ALLOWED_TOOLS: allowed_tools,
        }
        payload_specs.append(dict(spec))
        view_specs.append(dict(spec))
    return sorted(payload_specs, key=lambda entry: entry[_MCP_SERVER_ID]), sorted(view_specs, key=lambda entry: entry[_MCP_SERVER_ID])


def _resolve_files(version: AgentVersionEntity) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    payload_specs: list[dict[str, Any]] = []
    view_specs: list[dict[str, Any]] = []
    for file_spec in sorted(version.files, key=lambda item: item.path.lower()):
        if file_spec.mode == _REMOVE:
            entry = {"path": file_spec.path, "mode": _REMOVE, _CONTENT: None, _SHA256: None}
        else:
            from farna.cli.apply.agent_support import file_sha256

            assert file_spec.content is not None
            entry = {
                "path": file_spec.path,
                "mode": file_spec.mode,
                _CONTENT: file_spec.content,
                _SHA256: file_sha256(file_spec.content),
            }
        payload_specs.append(dict(entry))
        view_specs.append(dict(entry))
    return payload_specs, view_specs


def _resolve_secret_refs(version: AgentVersionEntity) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    payload_specs: list[dict[str, Any]] = []
    view_specs: list[dict[str, Any]] = []
    for ref in sorted(version.secret_refs, key=lambda item: item.env_var):
        if ref.mode == _REMOVE:
            payload_specs.append({_ENV_VAR: ref.env_var, "mode": _REMOVE, "secret_key": None, _PURPOSE: None})
            view_entry = ref.managed_view()
            view_entry[_PURPOSE] = None
            view_specs.append(view_entry)
            continue
        payload_specs.append({_ENV_VAR: ref.env_var, "mode": ref.mode, "secret_key": ref.secret_key, _PURPOSE: ref.purpose})
        view_specs.append(ref.managed_view())
    return payload_specs, view_specs


def _effective_version_fields(  # NOSONAR S3776 - one effective-field merge pass over inherited and declared version fields
    agent: AgentEntity,
    version: AgentVersionEntity,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    *,
    _seen: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[str | None, str | None]:
    """Resolve effective harness/model_class through an extends chain.

    The server persists the effective inherited harness and model_class on the
    version row, so the desired view must use the same effective values or a
    child that omits them would look permanently different from its live row.
    """
    harness = version.harness
    model_class = version.model_class
    if version.extends is None or (harness is not None and model_class is not None):
        return harness, model_class
    key = (agent.slug, version.version)
    if key in _seen:
        return harness, model_class
    seen = _seen | {key}
    parent_slug = version.extends.agent
    parent_no = version.extends.version
    current_agents: dict[str, dict[str, Any]] = current_entities.get(KIND_AGENT) or {}
    parent_agent = current_agents.get(parent_slug)
    parent_live = (parent_agent.get(_VERSIONS) or {}).get(parent_no) if parent_agent is not None else None
    parent_harness: str | None = None
    parent_model: str | None = None
    if parent_live is not None and isinstance(parent_live.get("view"), dict):
        parent_view = parent_live["view"]
        parent_harness = parent_view.get(_HARNESS) if isinstance(parent_view.get(_HARNESS), str) else None
        parent_model = parent_view.get(_MODEL_CLASS) if isinstance(parent_view.get(_MODEL_CLASS), str) else None
    if parent_harness is None or parent_model is None:
        declared = _declared_agent_version(entity_set, parent_slug, parent_no)
        if declared is not None:
            declared_agent, declared_version = declared
            declared_harness, declared_model = _effective_version_fields(
                declared_agent,
                declared_version,
                entity_set,
                current_entities,
                _seen=seen,
            )
            parent_harness = parent_harness if parent_harness is not None else declared_harness
            parent_model = parent_model if parent_model is not None else declared_model
    return (
        harness if harness is not None else parent_harness,
        model_class if model_class is not None else parent_model,
    )


def _resolve_version(
    agent: AgentEntity,
    version: AgentVersionEntity,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    *,
    for_execution: bool,
    agent_blocked: dict[str, str],
    snippet_blocked: set[str],
) -> ResolvedAgentVersion:
    current_agents: dict[str, dict[str, Any]] = current_entities.get(KIND_AGENT) or {}
    current_agent = current_agents.get(agent.slug)
    live_version = (current_agent.get(_VERSIONS) or {}).get(version.version) if current_agent is not None else None
    parent_id, parent_view = _resolve_parent(
        agent,
        version,
        entity_set,
        current_entities,
        for_execution=for_execution,
        agent_blocked=agent_blocked,
    )
    payload_snippets, view_snippets = _resolve_snippets(
        version,
        entity_set,
        current_entities,
        for_execution=for_execution,
        snippet_blocked=snippet_blocked,
    )
    payload_mcp, view_mcp = _resolve_mcp(version, current_entities)
    payload_files, view_files = _resolve_files(version)
    payload_secrets, view_secrets = _resolve_secret_refs(version)
    effective_harness, effective_model_class = _effective_version_fields(agent, version, entity_set, current_entities)
    if agent.kind == _HARNESS:
        if not isinstance(effective_harness, str) or effective_harness not in HARNESS_TARGETS:
            msg = f"agent version {version.version} must resolve a supported harness target"
            raise ApplyEntityResolutionError(msg)
        if not isinstance(effective_model_class, str) or not effective_model_class:
            msg = f"agent version {version.version} must resolve a model class"
            raise ApplyEntityResolutionError(msg)
    view: dict[str, Any] = {
        "version": version.version,
        _PARENT_VERSION_ID: parent_view,
        _HARNESS: effective_harness,
        _MODEL_CLASS: effective_model_class,
        _PROMPT_TEMPLATE: version.prompt_template,
        _MODEL_BACKEND_ID: _as_str(version.model_backend_id),
        _AGENT_COMMANDS: None if version.agent_commands is None else list(version.agent_commands),
        _TOKEN_BUDGET: version.token_budget,
        _PARAMETER_SCHEMA_ID: _as_str(version.parameter_schema_id),
        _INPUT_SCHEMA_ID: _as_str(version.input_schema_id),
        _INPUT_SCHEMA_VERSION: _schema_version(version.input_schema_id, version.input_schema_version),
        _OUTPUT_SCHEMA_ID: _as_str(version.output_schema_id),
        _OUTPUT_SCHEMA_VERSION: _schema_version(version.output_schema_id, version.output_schema_version),
        _SCHEMA_PROFILE: version.schema_profile,
        _REQUIRED_ENVIRONMENT_CAPABILITIES: sorted(version.required_environment_capabilities),
        "permissions": dict(version.permissions),
        _SNIPPETS: view_snippets,
        "files": view_files,
        _MCP_SERVERS: view_mcp,
        _SECRET_REFS: view_secrets,
    }
    if agent.kind == _HARNESS:
        view[_PUBLISHED] = True
    return ResolvedAgentVersion(
        agent_kind=agent.kind,
        entity=version,
        live_id=_as_str(live_version.get("id")) if live_version is not None else None,
        live_status=_as_str(live_version.get(_STATUS)) if live_version is not None else None,
        parent_version_id=parent_id,
        parent_view_ref=parent_view,
        view=view,
        payload_snippets=payload_snippets,
        payload_files=payload_files,
        payload_mcp=payload_mcp,
        payload_secrets=payload_secrets,
    )


def ordered_agent_entities(agents: list[AgentEntity]) -> list[AgentEntity]:
    """Topologically order agent entities by declared extends dependencies."""
    by_slug = {agent.slug: agent for agent in agents}
    ordered: list[AgentEntity] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(agent: AgentEntity) -> None:
        if agent.slug in visited:
            return
        if agent.slug in visiting:
            msg = f"agent extends cycle detected at {agent.slug!r}"
            raise ApplyEntityResolutionError(msg)
        visiting.add(agent.slug)
        dependencies = sorted({version.extends.agent for version in agent.versions if version.extends is not None and version.extends.agent != agent.slug and version.extends.agent in by_slug})
        for dependency in dependencies:
            visit(by_slug[dependency])
        visiting.remove(agent.slug)
        visited.add(agent.slug)
        ordered.append(agent)

    for agent in agents:
        visit(agent)
    return ordered


def _derived_identity_fields(agent: AgentEntity) -> dict[str, Any]:
    first = min(agent.versions, key=lambda item: item.version)
    return {
        _PROMPT_TEMPLATE: first.prompt_template,
        _MODEL_BACKEND_ID: first.model_backend_id,
        _INPUT_SCHEMA_ID: first.input_schema_id,
        _INPUT_SCHEMA_VERSION: first.input_schema_version,
        _OUTPUT_SCHEMA_ID: first.output_schema_id,
        _OUTPUT_SCHEMA_VERSION: first.output_schema_version,
        _AGENT_COMMANDS: first.agent_commands,
        _TOKEN_BUDGET: first.token_budget,
        _PARAMETER_SCHEMA_ID: first.parameter_schema_id,
        _SCHEMA_PROFILE: first.schema_profile,
        _REQUIRED_ENVIRONMENT_CAPABILITIES: list(first.required_environment_capabilities),
    }


def _identity_create_missing(agent: AgentEntity) -> tuple[list[str], dict[str, Any]]:
    derived = _derived_identity_fields(agent)
    missing: list[str] = []
    for field_name in _REQUIRED_CREATE_FIELDS:
        value = getattr(agent, field_name)
        if value is None:
            value = derived.get(field_name)
        if value is None or (field_name == _PROMPT_TEMPLATE and not str(value).strip()):
            missing.append(field_name)
    return missing, derived


def _identity_reference_ids(agent: AgentEntity, current_entities: dict[str, Any]) -> str | None:
    derived = _derived_identity_fields(agent)
    backends: dict[str, dict[str, Any]] = current_entities.get(KIND_BACKEND) or {}
    backend_ids = {str(item.get("id")) for item in backends.values() if isinstance(item, dict) and item.get("id") is not None}
    model_backend_id = agent.model_backend_id or derived.get(_MODEL_BACKEND_ID)
    if model_backend_id is not None and str(model_backend_id) not in backend_ids:
        return f"model_backend_id {model_backend_id} not found in this organisation (apply never auto-creates model backends)"
    schemas: dict[str, dict[str, Any]] = current_entities.get(KIND_SCHEMA) or {}
    schema_ids = {str(item.get("id")) for item in schemas.values() if isinstance(item, dict) and item.get("id") is not None}
    for field_name in (_INPUT_SCHEMA_ID, _OUTPUT_SCHEMA_ID):
        schema_id = getattr(agent, field_name) or derived.get(field_name)
        if schema_id is not None and str(schema_id) not in schema_ids:
            return f"{field_name} {schema_id} not found in this organisation"
    return _parameter_schema_reference(agent.parameter_schema_id or derived.get(_PARAMETER_SCHEMA_ID), current_entities)


def _parameter_schema_reference(schema_id: Any, current_entities: dict[str, Any]) -> str | None:
    if schema_id is None:
        return None
    error = current_entities.get("parameter_schemas_error")
    if error:
        return f"cannot resolve parameter_schema_id references: {error}"
    known: dict[str, Any] = current_entities.get("parameter_schemas") or {}
    if str(schema_id) not in known:
        return f"parameter_schema_id {schema_id} not found in this organisation"
    return None


def _version_reference_ids(version: AgentVersionEntity, current_entities: dict[str, Any]) -> str | None:
    backends: dict[str, dict[str, Any]] = current_entities.get(KIND_BACKEND) or {}
    backend_ids = {str(item.get("id")) for item in backends.values() if isinstance(item, dict) and item.get("id") is not None}
    if version.model_backend_id is not None and str(version.model_backend_id) not in backend_ids:
        return f"model_backend_id {version.model_backend_id} not found in this organisation (apply never auto-creates model backends)"
    schemas: dict[str, dict[str, Any]] = current_entities.get(KIND_SCHEMA) or {}
    schema_ids = {str(item.get("id")) for item in schemas.values() if isinstance(item, dict) and item.get("id") is not None}
    for field_name in (_INPUT_SCHEMA_ID, _OUTPUT_SCHEMA_ID):
        schema_id = getattr(version, field_name)
        if schema_id is not None and str(schema_id) not in schema_ids:
            return f"{field_name} {schema_id} not found in this organisation"
    return _parameter_schema_reference(version.parameter_schema_id, current_entities)


def _plan_one_agent(  # NOSONAR S3776 - one agent planning step over parent, version and ref arms
    agent: AgentEntity,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    agent_blocked: dict[str, str],
    snippet_blocked: set[str],
) -> tuple[dict[str, Any] | None, str | None]:
    current_agents: dict[str, dict[str, Any]] = current_entities.get(KIND_AGENT) or {}
    current = current_agents.get(agent.slug)
    if current is not None and current.get("kind") != agent.kind:
        return None, f"agent {agent.slug!r} exists with kind {current.get('kind')!r}; agent kind is immutable via apply"
    identity_missing, _derived = _identity_create_missing(agent)
    if current is None and agent.kind == "inline_llm" and identity_missing:
        return None, f"agent {agent.slug!r} cannot be created: missing inline identity fields {identity_missing}; inline agents require them"
    identity_reference_error = _identity_reference_ids(agent, current_entities)
    if identity_reference_error is not None:
        return None, f"agent {agent.slug!r}: {identity_reference_error}"
    live_versions: dict[int, dict[str, Any]] = (current.get(_VERSIONS) or {}) if current is not None else {}
    live_max = max(live_versions, default=0)
    missing_numbers = sorted(version.version for version in agent.versions if version.version not in live_versions)
    expected = list(range(live_max + 1, live_max + 1 + len(missing_numbers)))
    if missing_numbers != expected:
        return None, f"agent version numbers must be contiguous from {live_max + 1}; missing declared versions are {missing_numbers}"
    views: list[dict[str, Any]] = []
    for version in sorted(agent.versions, key=lambda item: item.version):
        reference_error = _version_reference_ids(version, current_entities)
        if reference_error is not None:
            return None, f"agent version {version.version}: {reference_error}"
        try:
            resolved = _resolve_version(
                agent,
                version,
                entity_set,
                current_entities,
                for_execution=False,
                agent_blocked=agent_blocked,
                snippet_blocked=snippet_blocked,
            )
        except ApplyEntityResolutionError as exc:
            return None, f"agent version {version.version}: {exc}"
        live = live_versions.get(version.version)
        if live is not None:
            status = str(live.get(_STATUS) or "draft")
            content_equal = content_digest(live["view"]) == content_digest(resolved.view)
            if not content_equal and status in (_PUBLISHED, _ARCHIVED):
                return None, f"agent version {version.version} exists with different content - published agent versions are immutable via apply"
            if content_equal and status == _ARCHIVED:
                return None, f"agent version {version.version} is archived and cannot be republished via apply"
        views.append(resolved.view)
    return {"name": agent.name, _DESCRIPTION: agent.description, "kind": agent.kind, _VERSIONS: views}, None


def build_desired_views(
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    desired: dict[str, list[tuple[str, dict[str, Any]]]],
    blocked: list[tuple[str, str, str]],
    blocked_keys: set[tuple[str, str]],
    *,
    snippet_blocked: set[str] | None = None,
) -> tuple[dict[str, list[tuple[str, dict[str, Any]]]], list[tuple[str, str, str]]]:
    """Plan-phase resolution for agent entities."""
    snippet_blocked_slugs = snippet_blocked or set()
    agent_blocked: dict[str, str] = {}
    ordered = ordered_agent_entities(entity_set.agents)
    for agent in ordered:
        if (KIND_AGENT, agent.slug) in blocked_keys:
            continue
        view, reason = _plan_one_agent(agent, entity_set, current_entities, agent_blocked, snippet_blocked_slugs)
        if reason is not None:
            agent_blocked[agent.slug] = reason
            blocked.append((KIND_AGENT, agent.slug, reason))
            continue
        assert view is not None
        desired[KIND_AGENT].append((agent.slug, view))
    return desired, blocked


def _rest_create_payload(agent: AgentEntity, derived: dict[str, Any], workspace_id: str) -> dict[str, Any]:
    prompt_template = agent.prompt_template if agent.prompt_template is not None else derived.get(_PROMPT_TEMPLATE)
    model_backend_id = agent.model_backend_id if agent.model_backend_id is not None else derived.get(_MODEL_BACKEND_ID)
    input_schema_id = agent.input_schema_id if agent.input_schema_id is not None else derived.get(_INPUT_SCHEMA_ID)
    output_schema_id = agent.output_schema_id if agent.output_schema_id is not None else derived.get(_OUTPUT_SCHEMA_ID)
    payload: dict[str, Any] = {
        "name": agent.name,
        "workspace_id": workspace_id,
        _DESCRIPTION: agent.description,
        "is_executable": agent.is_executable,
        "kind": agent.kind,
        "slug": agent.slug,
        _PROMPT_TEMPLATE: prompt_template,
        _MODEL_BACKEND_ID: _as_str(model_backend_id),
        _INPUT_SCHEMA_ID: _as_str(input_schema_id),
        _INPUT_SCHEMA_VERSION: agent.input_schema_version or derived.get(_INPUT_SCHEMA_VERSION),
        _OUTPUT_SCHEMA_ID: _as_str(output_schema_id),
        _OUTPUT_SCHEMA_VERSION: agent.output_schema_version or derived.get(_OUTPUT_SCHEMA_VERSION),
        _REQUIRED_ENVIRONMENT_CAPABILITIES: list(agent.required_environment_capabilities or derived.get(_REQUIRED_ENVIRONMENT_CAPABILITIES) or []),
        _TEMPLATE_ID: _as_str(agent.template_id),
        "prompt_always_visible": agent.prompt_always_visible,
    }
    optional = {
        _AGENT_COMMANDS: agent.agent_commands if agent.agent_commands is not None else derived.get(_AGENT_COMMANDS),
        _TOKEN_BUDGET: agent.token_budget if agent.token_budget is not None else derived.get(_TOKEN_BUDGET),
        "max_input_length": agent.max_input_length,
        _PARAMETER_SCHEMA_ID: _as_str(agent.parameter_schema_id or derived.get(_PARAMETER_SCHEMA_ID)),
        _SCHEMA_PROFILE: agent.schema_profile or derived.get(_SCHEMA_PROFILE),
    }
    payload.update({key: value for key, value in optional.items() if value is not None})
    return payload


def _mcp_create_arguments(agent: AgentEntity, derived: dict[str, Any], workspace_id: str) -> dict[str, Any]:
    prompt_template = agent.prompt_template if agent.prompt_template is not None else derived.get(_PROMPT_TEMPLATE)
    arguments: dict[str, Any] = {
        "name": agent.name,
        "workspace_id": workspace_id,
        _PROMPT_TEMPLATE: "" if prompt_template is None else str(prompt_template),
        _DESCRIPTION: agent.description,
        "kind": agent.kind,
        "slug": agent.slug,
        "is_executable": agent.is_executable,
        _REQUIRED_ENVIRONMENT_CAPABILITIES: list(agent.required_environment_capabilities or derived.get(_REQUIRED_ENVIRONMENT_CAPABILITIES) or []),
    }
    optional = {
        _AGENT_COMMANDS: agent.agent_commands if agent.agent_commands is not None else derived.get(_AGENT_COMMANDS),
        _MODEL_BACKEND_ID: _as_str(agent.model_backend_id or derived.get(_MODEL_BACKEND_ID)),
        _INPUT_SCHEMA_ID: _as_str(agent.input_schema_id or derived.get(_INPUT_SCHEMA_ID)),
        _OUTPUT_SCHEMA_ID: _as_str(agent.output_schema_id or derived.get(_OUTPUT_SCHEMA_ID)),
        _PARAMETER_SCHEMA_ID: _as_str(agent.parameter_schema_id or derived.get(_PARAMETER_SCHEMA_ID)),
        _TEMPLATE_ID: _as_str(agent.template_id),
    }
    arguments.update({key: value for key, value in optional.items() if value is not None})
    return arguments


def _unsupported_mcp_identity_fields(agent: AgentEntity, derived: dict[str, Any] | None = None) -> list[str]:
    derived_fields = derived if derived is not None else _derived_identity_fields(agent)
    fields: list[str] = []
    for name in (_SCHEMA_PROFILE, _TOKEN_BUDGET):
        value = getattr(agent, name)
        if value is None:
            value = derived_fields.get(name)
        if value is not None:
            fields.append(name)
    if agent.max_input_length is not None:
        fields.append("max_input_length")
    if agent.prompt_always_visible:
        fields.append("prompt_always_visible")
    for name in (_INPUT_SCHEMA_VERSION, _OUTPUT_SCHEMA_VERSION):
        value = getattr(agent, name)
        if value is None:
            value = derived_fields.get(name)
        if value is not None and value != "latest":
            fields.append(name)
    return fields


def _mcp_create_identity(executor: ApplyExecutor, agent: AgentEntity, derived: dict[str, Any], workspace_id: str) -> dict[str, Any]:
    unsupported = _unsupported_mcp_identity_fields(agent, derived)
    if unsupported:
        msg = f"agent {agent.slug!r} declares identity fields not supported by the MCP create_agent fallback: {unsupported}"
        raise ValueError(msg)
    if agent.kind == "inline_llm":
        missing, _ = _identity_create_missing(agent)
        if missing:
            msg = f"agent {agent.slug!r} cannot be created: missing inline identity fields {missing}"
            raise ValueError(msg)
    result = executor.call_mcp_tool("create_agent", _mcp_create_arguments(agent, derived, workspace_id))
    if "id" not in result:
        msg = f"MCP create_agent for {agent.slug!r} returned no agent id"
        raise ValueError(msg)
    return {
        "id": result["id"],
        "name": result.get("name", agent.name),
        _DESCRIPTION: result.get(_DESCRIPTION, agent.description),
    }


def _create_agent_identity(executor: ApplyExecutor, agent: AgentEntity, workspace_id: str) -> dict[str, Any]:
    missing, derived = _identity_create_missing(agent)
    if not missing:
        try:
            return executor._post("/agents", _rest_create_payload(agent, derived, workspace_id))
        except ApplyHttpError as exc:
            if exc.status_code not in (401, 403):
                raise
            return _mcp_create_identity(executor, agent, derived, workspace_id)
    return _mcp_create_identity(executor, agent, derived, workspace_id)


def _version_record(response: dict[str, Any], agent_kind: str) -> dict[str, Any]:
    return {
        "id": str(response["id"]),
        _STATUS: str(response.get(_STATUS) or "draft"),
        _VERSION_NO: int(response[_VERSION_NO]),
        "view": normalise_live_version(response, agent_kind),
    }


def _store_version(current_entities: dict[str, Any], agent_id: str, agent_kind: str, response: dict[str, Any]) -> dict[str, Any]:
    record = _version_record(response, agent_kind)
    agent_versions: dict[str, dict[str, Any]] = current_entities.setdefault("agent_versions", {})
    agent_versions.setdefault(agent_id, {})[str(record[_VERSION_NO])] = {
        "id": record["id"],
        _STATUS: record[_STATUS],
        "kind": agent_kind,
    }
    return record


def _apply_agent_version(  # NOSONAR S3776 - one version apply step over create, update and publish arms
    executor: ApplyExecutor,
    entity_set: EntitySet,
    agent: AgentEntity,
    version: AgentVersionEntity,
    current_entities: dict[str, Any],
    current_agent: dict[str, Any],
    status: str,  # NOSONAR S1172 - retained parameter keeps the existing caller call contract
) -> None:
    agent_id = str(current_agent["id"])
    live = (current_agent.get(_VERSIONS) or {}).get(version.version)
    resolved = _resolve_version(
        agent,
        version,
        entity_set,
        current_entities,
        for_execution=True,
        agent_blocked={},
        snippet_blocked=set(),
    )
    if live is not None:
        status_text = str(live.get(_STATUS) or "draft")
        content_equal = content_digest(live["view"]) == content_digest(resolved.view)
        if content_equal and status_text == _ARCHIVED:
            msg = f"agent version {version.version} is archived and cannot be republished via apply"
            raise ValueError(msg)
        if not content_equal:
            if status_text in (_PUBLISHED, _ARCHIVED):
                msg = f"agent version {version.version} exists with different content - published agent versions are immutable via apply"
                raise ValueError(msg)
            response = executor._patch(f"/agents/{agent_id}/versions/{live['id']}", resolved.update_payload())
            live = _store_version(current_entities, agent_id, agent.kind, response)
    else:
        response = executor._post(f"/agents/{agent_id}/versions", resolved.create_payload())
        if int(response[_VERSION_NO]) != version.version:
            msg = f"agent version allocation mismatch: declared {version.version}, server allocated {response['version_no']}"
            raise ValueError(msg)
        live = _store_version(current_entities, agent_id, agent.kind, response)
    if agent.kind == _HARNESS and live[_STATUS] == "draft":
        live_id = live["id"]
        response = executor._post(f"/agents/{agent_id}/versions/{live_id}/publish")
        live = _store_version(current_entities, agent_id, agent.kind, response)
    current_agent.setdefault(_VERSIONS, {})[version.version] = live


def _agent_metadata_patch_payload(current_agent: dict[str, Any], agent: AgentEntity) -> dict[str, Any]:
    """Build the PATCH body for agent metadata, including AgentUpdate's required current fields."""
    payload: dict[str, Any] = {
        _REQUIRED_ENVIRONMENT_CAPABILITIES: list(current_agent.get(_REQUIRED_ENVIRONMENT_CAPABILITIES) or []),
        _TEMPLATE_ID: current_agent.get(_TEMPLATE_ID),
    }
    if current_agent.get("name") != agent.name:
        payload["name"] = agent.name
    if current_agent.get(_DESCRIPTION) != agent.description:
        payload[_DESCRIPTION] = agent.description
    return payload


def _apply_one_agent(  # NOSONAR S3776 - one agent apply orchestration step over plan, diff and apply arms
    executor: ApplyExecutor,
    agent: AgentEntity,
    status: str,
    entity_set: EntitySet,
    current_entities: dict[str, Any],
) -> str:
    current_agents: dict[str, dict[str, Any]] = current_entities.setdefault(KIND_AGENT, {})
    if status == STATUS_CREATED:
        response = _create_agent_identity(executor, agent, resolve_entity_workspace_id(agent, current_entities))
        agent_id = str(response["id"])
        current_agent: dict[str, Any] = {
            "id": agent_id,
            "slug": agent.slug,
            "name": response.get("name", agent.name),
            _DESCRIPTION: response.get(_DESCRIPTION, agent.description),
            "kind": agent.kind,
            _REQUIRED_ENVIRONMENT_CAPABILITIES: list(response.get(_REQUIRED_ENVIRONMENT_CAPABILITIES) or agent.required_environment_capabilities or []),
            _TEMPLATE_ID: response.get(_TEMPLATE_ID, agent.template_id),
            _VERSIONS: {},
        }
        current_agents[agent.slug] = current_agent
        current_entities.setdefault(_AGENTS, {})[agent.name] = agent_id
        current_entities.setdefault("agent_slugs", {})[agent.slug] = agent_id
        current_entities.setdefault("agent_slug_by_id", {})[agent_id] = agent.slug
    else:
        existing_agent = current_agents.get(agent.slug)
        if existing_agent is None:
            msg = f"agent {agent.slug!r} is missing from the fetched state"
            raise KeyError(msg)
        current_agent = existing_agent
        agent_id = str(current_agent["id"])
        metadata_changed = current_agent.get("name") != agent.name or current_agent.get(_DESCRIPTION) != agent.description
        if metadata_changed:
            patch_payload = _agent_metadata_patch_payload(current_agent, agent)
            try:
                response = executor._patch(f"/agents/{agent_id}", patch_payload)
            except ApplyHttpError as exc:
                if exc.status_code in (401, 403):
                    msg = "agent identity metadata update uses the REST PATCH /agents route, which requires a JWT in this deployment (an org API key can create via MCP and manage versions, but cannot patch identity metadata)"
                    raise ValueError(msg) from exc
                raise
            _update_agent_name_map(
                current_agent,
                current_entities,
                agent_id,
                current_agent.get("name"),
                response.get("name", agent.name),
            )
            current_agent[_DESCRIPTION] = response.get(_DESCRIPTION, agent.description)
    try:
        for version in sorted(agent.versions, key=lambda item: item.version):
            _apply_agent_version(executor, entity_set, agent, version, current_entities, current_agent, status)
    except Exception:
        if status == STATUS_CREATED:
            _remove_created_agent_state(current_entities, current_agents, agent, agent_id)
        raise
    return agent_id


def _remove_created_agent_state(
    current_entities: dict[str, Any],
    current_agents: dict[str, dict[str, Any]],
    agent: AgentEntity,
    agent_id: str,
) -> None:
    """Roll back in-memory maps for a newly created agent whose version/publish failed."""
    current_agents.pop(agent.slug, None)
    agents_map = current_entities.get(_AGENTS)
    if isinstance(agents_map, dict):
        stale_names = [name for name, value in agents_map.items() if str(value) == agent_id]
        for name in stale_names:
            agents_map.pop(name, None)
    slugs_map = current_entities.get("agent_slugs")
    if isinstance(slugs_map, dict) and str(slugs_map.get(agent.slug)) == agent_id:
        slugs_map.pop(agent.slug, None)
    slug_by_id = current_entities.get("agent_slug_by_id")
    if isinstance(slug_by_id, dict) and slug_by_id.get(agent_id) == agent.slug:
        slug_by_id.pop(agent_id, None)
    versions_map = current_entities.get("agent_versions")
    if isinstance(versions_map, dict):
        versions_map.pop(agent_id, None)


def _update_agent_name_map(
    current_agent: dict[str, Any],
    current_entities: dict[str, Any],
    agent_id: str,
    old_name: Any,
    new_name: Any,
) -> None:
    current_agent["name"] = new_name
    agents_map = current_entities.setdefault(_AGENTS, {})
    if isinstance(old_name, str) and agents_map.get(old_name) == agent_id:
        agents_map.pop(old_name, None)
    if isinstance(new_name, str) and new_name:
        agents_map[new_name] = agent_id


def apply_agents(  # NOSONAR S3776 - apply command orchestration over entity plan and apply order
    executor: ApplyExecutor,
    entities: dict[str, list[tuple[str, Any]]],
    entity_set: EntitySet,
    current_entities: dict[str, Any],
    report: dict[str, list[dict[str, Any]]],
) -> None:
    """Create/update agents and their immutable versions per the plan report."""
    statuses: dict[str, str] = {}
    for report_status in (STATUS_CREATED, "updated"):
        for entry in report[report_status]:
            if entry["kind"] == KIND_AGENT:
                statuses[entry["name"]] = report_status
    if not statuses:
        return
    for agent in ordered_agent_entities(entity_set.agents):
        status = statuses.get(agent.slug)
        if status is None:
            continue
        entry = next(item for item in report[status] if item["kind"] == KIND_AGENT and item["name"] == agent.slug)
        entity: AgentEntity | None = None
        try:
            entity = _find(entities[KIND_AGENT], agent.slug)
            assert isinstance(entity, AgentEntity)
            _apply_one_agent(executor, entity, status, entity_set, current_entities)
        except (ApplyHttpError, httpx.HTTPError, KeyError, ValueError) as exc:
            _record_entity_failure(
                report,
                status,
                entry,
                kind=KIND_AGENT,
                displayed_name=entity.slug if entity is not None else entry["name"],
                exc=exc,
                entity_label="agent",
            )


__all__ = [
    "apply_agents",
    "build_desired_views",
    "content_digest",
    "normalise_live_version",
    "ordered_agent_entities",
]
