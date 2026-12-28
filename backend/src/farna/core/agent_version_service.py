"""Business service for versioned Farna Agents: drafts, publish, preview and export."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.agent_bundle import AgentBundleError, verify_bundle_bytes
from farna.core.agent_composition import (
    CAPABILITY_RE,
    HARNESS_TARGETS,
    MAX_EXTENDS_DEPTH,
    MAX_FILE_BYTES,
    AgentCompositionError,
    AgentIdentity,
    AgentVersionInput,
    FileOperation,
    McpOperation,
    McpServerInput,
    SecretRefOperation,
    SnippetOperation,
    SnippetVersionInput,
    _expand_permissions,
    assert_no_literal_secret,
    normalise_secret_reference,
    validate_agent_file_path,
    validate_identifier,
)
from farna.core.agent_resolution import AgentResolution, preview_agent_version, resolve_agent_version
from farna.core.audit_logger import append_audit_event
from farna.core.model_class_registry import (
    ModelClassResolutionError,
    _model_for_class,
    _read_registry,
)
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK
from farna.core.secret_use import (
    SURFACE_AGENT_VERSION_SECRET_REF,
    SecretUseActor,
    agent_delivery_digest,
    agent_secret_bindings,
    enforce_secret_use,
    record_secret_ref_stamps,
    resolve_effective_agent_secret_refs,
)
from farna.db.crud.agent_errors import AgentConflictError, AgentNotFoundError, AgentValidationError
from farna.db.crud.agent_version import (
    AgentVersionChildren,
    children_for_version,
    children_for_versions,
    create_agent_version,
    get_agent,
    get_agent_version,
    lock_agent,
    lock_agent_version,
    next_version_no,
    replace_agent_version_children,
    update_agent_version_fields,
    version_is_parent_of_another,
)
from farna.db.crud.parameter_schema import get_owned_schema
from farna.db.crud.snippet import get_snippet, get_snippet_version_by_id
from farna.db.models.agent import AGENT_KINDS, Agent
from farna.db.models.agent_version import (
    AGENT_VERSION_FILE_MODES,
    AGENT_VERSION_MCP_MODES,
    AGENT_VERSION_SECRET_REF_MODES,
    AGENT_VERSION_SNIPPET_MODES,
    AGENT_VERSION_SOURCES,
    AgentVersion,
    AgentVersionSnippet,
)
from farna.db.models.mcp_server import McpServer
from farna.db.models.model_backend import ModelBackend
from farna.db.models.schema import SchemaVersion
from farna.db.models.secret import Secret
from farna.db.models.snippet import Snippet, SnippetVersion
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.db.runner_binding_constraints import BindingValidationError, validate_target_env_var
from farna.settings import get_settings

_log = logging.getLogger(__name__)

_AGENT_NOT_FOUND = "Agent not found"
_AGENT_VERSION_NOT_FOUND = "Agent version not found"
_VALID_SCHEMA_PROFILES = ("verbatim", "provider-strict", "runtime-sdk")
_SCALAR_FIELDS = (
    "kind",
    "parent_version_id",
    "harness",
    "model_class",
    "model_backend_id",
    "prompt_template",
    "agent_commands",
    "token_budget",
    "parameter_schema_id",
    "input_schema_id",
    "input_schema_version",
    "output_schema_id",
    "output_schema_version",
    "schema_profile",
    "required_environment_capabilities",
    "permissions_json",
)
_MASK = SENSITIVE_VALUE_MASK


def _validation(message: str) -> AgentValidationError:
    return AgentValidationError(message)


def _composition_validation(exc: AgentCompositionError) -> AgentValidationError:
    return AgentValidationError(f"{exc.code}: {exc.detail}")


def _validate_capabilities(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise _validation("required_environment_capabilities must be a list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not CAPABILITY_RE.fullmatch(item):
            raise _validation("required_environment_capabilities entries must be bounded capability tokens")
        result.append(item)
    return result


def _validate_permissions(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _validation("permissions_json must be an object")
    try:
        _expand_permissions(dict(value))
    except AgentCompositionError as exc:
        raise _composition_validation(exc) from None
    return {str(key): item for key, item in value.items()}


def _validate_agent_commands(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise _validation("agent_commands must be a list of strings")
    for item in value:
        if not isinstance(item, str):
            raise _validation("agent_commands entries must be strings")
    return list(value)


async def _schema_version_exists(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    schema_id: uuid.UUID,
    version: str,
) -> bool:
    existing = (
        await session.execute(
            select(SchemaVersion.id).where(
                SchemaVersion.schema_id == schema_id,
                SchemaVersion.version == version,
                SchemaVersion.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    return existing is not None


async def _validate_schema_pair(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    schema_id: uuid.UUID | None,
    version: str | None,
    field: str,
) -> tuple[uuid.UUID | None, str | None]:
    if schema_id is None:
        return None, None
    resolved_version = version or "latest"
    if not await _schema_version_exists(session, org_id=org_id, schema_id=schema_id, version=resolved_version):
        raise _validation(f"{field} references a schema version that does not exist in this organisation")
    return schema_id, resolved_version


async def _validate_parameter_schema(session: AsyncSession, *, org_id: uuid.UUID, schema_id: uuid.UUID | None) -> uuid.UUID | None:
    if schema_id is None:
        return None
    schema = await get_owned_schema(session, schema_id, org_id)
    if schema is None or schema.deleted_at is not None:
        raise _validation("parameter_schema_id references a parameter schema that does not exist in this organisation")
    return schema_id


async def _validate_model_backend(session: AsyncSession, *, org_id: uuid.UUID, backend_id: uuid.UUID | None) -> uuid.UUID | None:
    if backend_id is None:
        return None
    existing = (await session.execute(select(ModelBackend.id).where(ModelBackend.id == backend_id, ModelBackend.organisation_id == org_id))).scalar_one_or_none()
    if existing is None:
        raise _validation("model_backend_id references a model backend that does not exist in this organisation")
    return backend_id


async def _validate_parent_chain(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    kind: str,
    current_version_id: uuid.UUID | None,
) -> uuid.UUID | None:
    if parent_version_id is None:
        return None
    if current_version_id is not None and parent_version_id == current_version_id:
        raise _validation("An agent version cannot extend itself")
    cursor: uuid.UUID | None = parent_version_id
    seen: set[uuid.UUID] = set()
    depth = 0
    while cursor is not None:
        if cursor in seen:
            raise _validation("agent_parent_cycle: extends chain contains a cycle")
        seen.add(cursor)
        depth += 1
        if depth > MAX_EXTENDS_DEPTH:
            raise _validation("agent_parent_depth_exceeded: extends chain exceeds the depth cap")
        parent = await get_agent_version(session, cursor, org_id=org_id)
        if parent is None:
            raise _validation("parent_version_id references an agent version that does not exist in this organisation")
        if parent.status != "published":
            raise _validation("agent_version_unpublished: parent_version_id must reference a published agent version")
        if parent.kind != kind:
            raise _validation("agent_kind_mismatch: parent version has a different kind")
        cursor = parent.parent_version_id
    return parent_version_id


async def _clean_scalar_payload(  # NOSONAR S3776 - one scalar payload cleaning pass over documented version fields
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent: Agent,
    payload: Mapping[str, Any],
    existing: AgentVersion | None,
) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    kind = payload.get("kind", existing.kind if existing is not None else agent.kind)
    if kind not in AGENT_KINDS:
        raise _validation("kind must be inline_llm or harness")
    if existing is not None and kind != existing.kind:
        raise _validation("An agent version kind cannot be changed")
    if kind != agent.kind:
        raise _validation("Agent version kind must match the agent identity kind")
    if "kind" in payload:
        cleaned["kind"] = kind
    if "parent_version_id" in payload:
        raw_parent = payload["parent_version_id"]
        parent_id = uuid.UUID(str(raw_parent)) if raw_parent is not None else None
        cleaned["parent_version_id"] = await _validate_parent_chain(
            session,
            org_id=org_id,
            parent_version_id=parent_id,
            kind=kind,
            current_version_id=existing.id if existing is not None else None,
        )
    if "harness" in payload:
        harness = payload["harness"]
        if harness is not None and harness not in HARNESS_TARGETS:
            raise _validation("harness target is not supported")
        cleaned["harness"] = harness
    if "model_class" in payload:
        model_class = payload["model_class"]
        if model_class is not None:
            try:
                model_class = validate_identifier(model_class, "model_class")
            except AgentCompositionError as exc:
                raise _composition_validation(exc) from None
        cleaned["model_class"] = model_class
    if "model_backend_id" in payload:
        raw_backend = payload["model_backend_id"]
        cleaned["model_backend_id"] = await _validate_model_backend(
            session,
            org_id=org_id,
            backend_id=uuid.UUID(str(raw_backend)) if raw_backend is not None else None,
        )
    if "prompt_template" in payload:
        prompt = payload["prompt_template"]
        if prompt is not None and not isinstance(prompt, str):
            raise _validation("prompt_template must be a string or null")
        cleaned["prompt_template"] = prompt
    if "agent_commands" in payload:
        raw_commands = payload["agent_commands"]
        cleaned["agent_commands"] = None if raw_commands is None else _validate_agent_commands(raw_commands)
    if "token_budget" in payload:
        budget = payload["token_budget"]
        if budget is not None and (not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0):
            raise _validation("token_budget must be a positive integer")
        cleaned["token_budget"] = budget
    if "parameter_schema_id" in payload:
        raw_parameter = payload["parameter_schema_id"]
        cleaned["parameter_schema_id"] = await _validate_parameter_schema(
            session,
            org_id=org_id,
            schema_id=uuid.UUID(str(raw_parameter)) if raw_parameter is not None else None,
        )
    await _clean_schema_fields(session, org_id=org_id, payload=payload, existing=existing, cleaned=cleaned)
    if "schema_profile" in payload:
        profile = payload["schema_profile"]
        if profile is not None and profile not in _VALID_SCHEMA_PROFILES:
            raise _validation("schema_profile is invalid")
        cleaned["schema_profile"] = profile
    if "required_environment_capabilities" in payload:
        cleaned["required_environment_capabilities"] = _validate_capabilities(payload["required_environment_capabilities"])
    if "permissions_json" in payload:
        cleaned["permissions_json"] = _validate_permissions(payload["permissions_json"])
    unknown = set(payload) - set(_SCALAR_FIELDS) - {"snippets", "files", "mcp_servers", "secret_refs"}
    if unknown:
        raise _validation(f"Unsupported agent version fields: {sorted(unknown)}")
    return cleaned


async def _clean_schema_fields(  # NOSONAR S3776 - one schema reference cleaning pass over documented schema fields
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    payload: Mapping[str, Any],
    existing: AgentVersion | None,
    cleaned: dict[str, Any],
) -> None:
    for prefix in ("input", "output"):
        id_key = f"{prefix}_schema_id"
        version_key = f"{prefix}_schema_version"
        id_present = id_key in payload
        version_present = version_key in payload
        if not id_present and not version_present:
            continue
        existing_id = getattr(existing, id_key) if existing is not None else None
        existing_version = getattr(existing, version_key) if existing is not None else None
        raw_id = payload.get(id_key, existing_id)
        schema_id = uuid.UUID(str(raw_id)) if raw_id is not None else None
        version = payload.get(version_key, existing_version)
        resolved_id, resolved_version = await _validate_schema_pair(
            session,
            org_id=org_id,
            schema_id=schema_id,
            version=version,
            field=id_key,
        )
        if id_present:
            cleaned[id_key] = resolved_id
            cleaned[version_key] = resolved_version
        else:
            cleaned[version_key] = resolved_version


async def _inherited_snippet_version_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    target_key: str,
) -> uuid.UUID | None:
    cursor = parent_version_id
    for _ in range(MAX_EXTENDS_DEPTH + 1):
        if cursor is None:
            return None
        version = await get_agent_version(session, cursor, org_id=org_id)
        if version is None:
            return None
        children = await children_for_version(session, org_id=org_id, version_id=version.id)
        for row in children.snippets:
            if row.target_key != target_key:
                continue
            if row.mode == "remove":
                return None
            return row.snippet_version_id
        cursor = version.parent_version_id
    return None


async def _validate_snippet_rows(  # NOSONAR S3776 - one snippet-row validation pass over documented operation arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    rows: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    ordinals: set[int] = set()
    override_keys: set[str] = set()
    for raw in rows:
        mode = raw.get("mode")
        target_key = raw.get("target_key")
        ordinal = raw.get("ordinal", 0)
        if mode not in AGENT_VERSION_SNIPPET_MODES:
            raise _validation("snippet mode is invalid")
        if not isinstance(target_key, str) or not target_key or len(target_key) > 255:
            raise _validation("snippet target_key must be 1..255 characters")
        if not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 0:
            raise _validation("snippet ordinal must be a non-negative integer")
        if ordinal in ordinals:
            raise _validation("snippet ordinals must be unique within one version")
        ordinals.add(ordinal)
        if mode in ("override", "remove"):
            if target_key in override_keys:
                raise _validation(f"snippet target {target_key} has more than one override or remove operation")
            override_keys.add(target_key)
        raw_snippet_version_id = raw.get("snippet_version_id")
        snippet_version_id: uuid.UUID | None = None
        if raw_snippet_version_id is not None:
            try:
                snippet_version_id = uuid.UUID(str(raw_snippet_version_id))
            except (TypeError, ValueError):
                raise _validation("snippet_version_id must be a UUID") from None
        elif mode == "remove":
            snippet_version_id = await _inherited_snippet_version_id(
                session,
                org_id=org_id,
                parent_version_id=parent_version_id,
                target_key=target_key,
            )
            if snippet_version_id is None:
                raise _validation("agent_snippet_remove_target_missing: removed snippet target is not inherited")
        else:
            raise _validation("snippet_version_id is required for this snippet mode")
        version_row = await get_snippet_version_by_id(session, snippet_version_id, org_id=org_id)
        if version_row is None:
            raise _validation("snippet_version_id references a snippet version that does not exist in this organisation")
        snippet_row = await get_snippet(session, version_row.snippet_id, org_id=org_id)
        if snippet_row is None:
            raise _validation("snippet_version_id references a deleted snippet")
        cleaned.append(
            {
                "snippet_version_id": snippet_version_id,
                "mode": mode,
                "target_key": target_key,
                "ordinal": ordinal,
            }
        )
    return cleaned


def _normalise_file_text(content: Any, path: str) -> str:
    if not isinstance(content, str):
        raise _validation(f"file {path} content must be a string")
    if content.startswith("\ufeff"):
        raise _validation(f"file {path} content must not start with a UTF-8 BOM")
    if "\x00" in content:
        raise _validation(f"file {path} content must not contain a NUL character")
    normalised = content.replace("\r\n", "\n").replace("\r", "\n")
    try:
        encoded = normalised.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _validation(f"file {path} content must be valid UTF-8 text") from exc
    if len(encoded) > MAX_FILE_BYTES:
        raise _validation(f"file {path} content exceeds the size cap")
    if not normalised.strip():
        raise _validation(f"file {path} content must not be empty")
    try:
        assert_no_literal_secret(normalised, subject=f"file {path}")
    except AgentCompositionError as exc:
        raise _composition_validation(exc) from None
    return normalised


def _validate_file_rows(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in rows:
        path = raw.get("path")
        mode = raw.get("mode") or "include"
        if mode not in AGENT_VERSION_FILE_MODES:
            raise _validation("file mode is invalid")
        try:
            validated_path = validate_agent_file_path(path)
        except AgentCompositionError as exc:
            raise _composition_validation(exc) from None
        key = validated_path.lower()
        if key in seen:
            raise _validation(f"file path {validated_path} is declared more than once")
        seen.add(key)
        if mode == "remove":
            cleaned.append({"path": validated_path, "mode": "remove", "content": None, "sha256": None})
            continue
        normalised = _normalise_file_text(raw.get("content"), validated_path)
        digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
        declared = raw.get("sha256")
        if declared is not None and declared != digest:
            raise _validation(f"file {validated_path} content does not match its declared sha256")
        cleaned.append({"path": validated_path, "mode": mode, "content": normalised, "sha256": digest})
    return cleaned


async def _validate_mcp_rows(  # NOSONAR S3776 - one MCP-row validation pass over documented operation arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    rows: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()
    for raw in rows:
        mode = raw.get("mode") or "include"
        if mode not in AGENT_VERSION_MCP_MODES:
            raise _validation("MCP server mode is invalid")
        try:
            server_id = uuid.UUID(str(raw.get("mcp_server_id")))
        except (TypeError, ValueError):
            raise _validation("mcp_server_id must be a UUID") from None
        if server_id in seen:
            raise _validation(f"MCP server {server_id} is referenced more than once")
        seen.add(server_id)
        if mode == "remove":
            cleaned.append(
                {
                    "mcp_server_id": server_id,
                    "mode": "remove",
                    "tools_hash": None,
                    "allowed_tools_json": None,
                }
            )
            continue
        server = (await session.execute(select(McpServer).where(McpServer.id == server_id, McpServer.organisation_id == org_id))).scalar_one_or_none()
        if server is None:
            raise _validation("mcp_server_id references an MCP server that does not exist in this organisation")
        tools_hash = raw.get("tools_hash")
        if tools_hash is not None and (not isinstance(tools_hash, str) or len(tools_hash) != 64):
            raise _validation("MCP tools_hash must be a 64-character hex digest")
        allowed = raw.get("allowed_tools")
        allowed_tools: list[str] | None = None
        if allowed is not None:
            if not isinstance(allowed, list) or any(not isinstance(item, str) or not item for item in allowed):
                raise _validation("MCP allowed_tools must be a list of tool names")
            if len(set(allowed)) != len(allowed):
                raise _validation("MCP allowed_tools entries must be unique")
            allowed_tools = list(allowed)
        cleaned.append(
            {
                "mcp_server_id": server_id,
                "mode": mode,
                "tools_hash": tools_hash,
                "allowed_tools_json": allowed_tools,
            }
        )
    return cleaned


def _validate_secret_ref_rows(  # NOSONAR S3776 - one secret-ref row validation pass over documented operation arms
    rows: list[Mapping[str, Any]],
    *,
    existing_by_env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    existing = existing_by_env or {}
    for raw in rows:
        mode = raw.get("mode") or "include"
        if mode not in AGENT_VERSION_SECRET_REF_MODES:
            raise _validation("secret reference mode is invalid")
        raw_env_var = raw.get("env_var")
        if not isinstance(raw_env_var, str):
            raise _validation("secret reference env_var must be a string")
        try:
            env_var = validate_target_env_var(raw_env_var)
        except BindingValidationError:
            raise _validation("secret reference env_var is invalid or reserved") from None
        if env_var in seen:
            raise _validation(f"secret reference env_var {env_var} is declared more than once")
        seen.add(env_var)
        if mode == "remove":
            cleaned.append({"env_var": env_var, "mode": "remove", "secret_key": None, "purpose": None})
            continue
        raw_secret_key = raw.get("secret_key")
        if raw_secret_key == _MASK:
            stored = existing.get(env_var)
            if stored is None:
                raise _validation("masked secret reference cannot create a new binding")
            secret_key = stored
        else:
            if not isinstance(raw_secret_key, str) or _MASK in raw_secret_key:
                raise _validation("secret_key must be a secret reference or the exact mask for an existing binding")
            try:
                secret_key = normalise_secret_reference(raw_secret_key, field=f"secret reference {env_var}")
            except AgentCompositionError as exc:
                raise _composition_validation(exc) from None
        purpose = raw.get("purpose")
        if purpose is not None and (not isinstance(purpose, str) or len(purpose) > 255):
            raise _validation("secret reference purpose must be at most 255 characters")
        cleaned.append({"env_var": env_var, "mode": mode, "secret_key": secret_key, "purpose": purpose})
    return cleaned


def _child_rows(payload: Mapping[str, Any], collection: str) -> list[Mapping[str, Any]]:
    raw_rows = payload[collection]
    if not isinstance(raw_rows, list):
        raise _validation(f"{collection} must be a list")
    validated: list[Mapping[str, Any]] = []
    for index, raw in enumerate(raw_rows):
        if not isinstance(raw, Mapping):
            raise _validation(f"{collection}[{index}] must be an object")
        validated.append(raw)
    return validated


async def _prepare_children(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
    payload: Mapping[str, Any],
    existing_children: AgentVersionChildren | None = None,
) -> dict[str, list[dict[str, Any]]]:
    prepared: dict[str, list[dict[str, Any]]] = {}
    if "snippets" in payload:
        prepared["snippets"] = await _validate_snippet_rows(
            session,
            org_id=org_id,
            parent_version_id=parent_version_id,
            rows=_child_rows(payload, "snippets"),
        )
    if "files" in payload:
        prepared["files"] = _validate_file_rows(_child_rows(payload, "files"))
    if "mcp_servers" in payload:
        prepared["mcp_servers"] = await _validate_mcp_rows(
            session,
            org_id=org_id,
            rows=_child_rows(payload, "mcp_servers"),
        )
    if "secret_refs" in payload:
        existing_map = {}
        if existing_children is not None:
            existing_map = {row.env_var: row.secret_key for row in existing_children.secret_refs if row.secret_key is not None}
        prepared["secret_refs"] = _validate_secret_ref_rows(
            _child_rows(payload, "secret_refs"),
            existing_by_env=existing_map,
        )
    return prepared


def _payload_secret_envs(entries: Any) -> tuple[set[str], set[str]]:
    included: set[str] = set()
    removed: set[str] = set()
    for entry in entries:
        target = str(entry["env_var"])
        if entry.get("mode") == "remove":
            removed.add(target)
        else:
            included.add(target)
    return included, removed


def _clears_existing_secret_refs(
    payload: Mapping[str, Any],
    existing_children: AgentVersionChildren | None,
) -> bool:
    """True when ``payload`` clears or removes existing secret-reference bindings."""
    if "secret_refs" not in payload or existing_children is None:
        return False
    existing_envs = {row.env_var for row in existing_children.secret_refs if row.mode != "remove"}
    if not existing_envs:
        return False
    entries = payload.get("secret_refs")
    if not entries:
        return True
    included, removed = _payload_secret_envs(entries)
    return bool((removed | (existing_envs - included)) & existing_envs)


def _children_digest_snapshot(
    existing: AgentVersionChildren | None,
    prepared: Mapping[str, Any],
) -> SimpleNamespace:
    return SimpleNamespace(
        snippets=prepared.get("snippets", existing.snippets if existing is not None else []),
        files=prepared.get("files", existing.files if existing is not None else []),
        mcp_servers=prepared.get("mcp_servers", existing.mcp_servers if existing is not None else []),
        secret_refs=prepared.get("secret_refs", existing.secret_refs if existing is not None else []),
    )


def _version_digest_snapshot(version: AgentVersion, cleaned: Mapping[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=version.id,
        parent_version_id=cleaned.get("parent_version_id", version.parent_version_id),
        kind=cleaned.get("kind", version.kind),
        harness=cleaned.get("harness", version.harness),
        model_class=cleaned.get("model_class", version.model_class),
        model_backend_id=cleaned.get("model_backend_id", version.model_backend_id),
        agent_commands=cleaned.get("agent_commands", version.agent_commands),
        permissions_json=cleaned.get("permissions_json", version.permissions_json) or {},
        required_environment_capabilities=cleaned.get("required_environment_capabilities", version.required_environment_capabilities) or [],
        prompt_template=cleaned.get("prompt_template", version.prompt_template),
    )


def _new_version_digest_snapshot(parent_id: uuid.UUID | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        parent_version_id=parent_id,
        kind=None,
        harness=None,
        model_class=None,
        model_backend_id=None,
        agent_commands=None,
        permissions_json={},
        required_environment_capabilities=[],
        prompt_template=None,
    )


def _bindings_for_state(chain_versions: list[Any], children_map: Mapping[uuid.UUID, Any]) -> set[Any]:
    effective = resolve_effective_agent_secret_refs([children_map[row.id].secret_refs for row in chain_versions])
    digest = agent_delivery_digest(chain_versions, children_map)
    return agent_secret_bindings(effective, delivery_digest=digest)


async def _proposed_create_bindings(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    prepared: Mapping[str, Any],
) -> set[Any]:
    chain: list[Any] = []
    children_map: dict[uuid.UUID, Any] = {}
    if parent_id is not None:
        parent = await get_agent_version(session, parent_id, org_id=org_id)
        assert parent is not None
        chain, children_map, _ = await _chain_secret_state(session, org_id=org_id, version=parent)
    snapshot = _new_version_digest_snapshot(parent_id)
    children_map[snapshot.id] = _children_digest_snapshot(None, prepared)
    return _bindings_for_state([*chain, snapshot], children_map)


def _proposed_update_bindings(
    *,
    version: AgentVersion,
    cleaned: Mapping[str, Any],
    existing_children: AgentVersionChildren,
    prepared: Mapping[str, Any],
    stored_chain: list[Any],
    stored_children_map: Mapping[uuid.UUID, Any],
) -> set[Any]:
    snapshot = _version_digest_snapshot(version, cleaned)
    children_map = dict(stored_children_map)
    children_map[version.id] = _children_digest_snapshot(existing_children, prepared)
    chain = [snapshot if row.id == version.id else row for row in stored_chain]
    return _bindings_for_state(chain, children_map)


async def _audit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    event_type: str,
    resource_type: str,
    resource_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    await append_audit_event(
        session,
        org_id=org_id,
        event_type=event_type,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        resource_id=resource_id,
        payload_json=payload,
    )


async def _emit_version_events(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    version: AgentVersion,
    cleaned: Mapping[str, Any],
    prepared: Mapping[str, list[dict[str, Any]]],
) -> None:
    payload: dict[str, Any] = {
        "agent_id": str(version.agent_id),
        "agent_version_id": str(version.id),
        "version_no": version.version_no,
        "kind": version.kind,
        "parent_version_id": str(version.parent_version_id) if version.parent_version_id else None,
        "snippet_version_ids": [str(row["snippet_version_id"]) for row in prepared.get("snippets", [])],
        "file_count": len(prepared.get("files", [])),
        "mcp_server_ids": [str(row["mcp_server_id"]) for row in prepared.get("mcp_servers", [])],
        "secret_ref_env_vars": [row["env_var"] for row in prepared.get("secret_refs", [])],
    }
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=actor_user_id,
        event_type="agent_version_created" if cleaned.get("_created") else "agent_version_updated",
        resource_type="agent_version",
        resource_id=version.id,
        payload=payload,
    )
    if version.parent_version_id is not None:
        await _audit(
            session,
            org_id=org_id,
            actor_user_id=actor_user_id,
            event_type="agent_parent_pinned",
            resource_type="agent_version",
            resource_id=version.id,
            payload={
                "agent_version_id": str(version.id),
                "parent_version_id": str(version.parent_version_id),
            },
        )
    if "permissions_json" in cleaned:
        permissions = cleaned["permissions_json"]
        await _audit(
            session,
            org_id=org_id,
            actor_user_id=actor_user_id,
            event_type="agent_permission_changed",
            resource_type="agent_version",
            resource_id=version.id,
            payload={
                "agent_version_id": str(version.id),
                "categories": sorted(str(key) for key in permissions),
            },
        )


async def _emit_child_binding_events(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    version: AgentVersion,
    existing_children: AgentVersionChildren | None,
    prepared: Mapping[str, list[dict[str, Any]]],
) -> None:
    if "mcp_servers" in prepared:
        old_ids = {str(row.mcp_server_id) for row in existing_children.mcp_servers if row.mode != "remove"} if existing_children is not None else set()
        new_bound = {str(row["mcp_server_id"]) for row in prepared["mcp_servers"] if row.get("mode") != "remove"}
        explicit_removed = {str(row["mcp_server_id"]) for row in prepared["mcp_servers"] if row.get("mode") == "remove"}
        added = sorted(new_bound - old_ids)
        removed = sorted((old_ids - new_bound) | explicit_removed)
        if added:
            await _audit(
                session,
                org_id=org_id,
                actor_user_id=actor_user_id,
                event_type="agent_mcp_bound",
                resource_type="agent_version",
                resource_id=version.id,
                payload={"agent_version_id": str(version.id), "mcp_server_ids": added},
            )
        if removed:
            await _audit(
                session,
                org_id=org_id,
                actor_user_id=actor_user_id,
                event_type="agent_mcp_unbound",
                resource_type="agent_version",
                resource_id=version.id,
                payload={"agent_version_id": str(version.id), "mcp_server_ids": removed},
            )
    if "secret_refs" in prepared:
        old_envs = {row.env_var for row in existing_children.secret_refs if row.mode != "remove"} if existing_children is not None else set()
        new_bound_envs = {row["env_var"] for row in prepared["secret_refs"] if row.get("mode") != "remove"}
        explicit_removed_envs = {row["env_var"] for row in prepared["secret_refs"] if row.get("mode") == "remove"}
        added_envs = sorted(new_bound_envs - old_envs)
        removed_envs = sorted((old_envs - new_bound_envs) | explicit_removed_envs)
        if added_envs:
            await _audit(
                session,
                org_id=org_id,
                actor_user_id=actor_user_id,
                event_type="agent_secret_ref_bound",
                resource_type="agent_version",
                resource_id=version.id,
                payload={"agent_version_id": str(version.id), "env_vars": added_envs},
            )
        if removed_envs:
            await _audit(
                session,
                org_id=org_id,
                actor_user_id=actor_user_id,
                event_type="agent_secret_ref_unbound",
                resource_type="agent_version",
                resource_id=version.id,
                payload={"agent_version_id": str(version.id), "env_vars": removed_envs},
            )


async def _chain_secret_state(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> tuple[list[AgentVersion], dict[uuid.UUID, AgentVersionChildren], set[Any]]:
    chain = list(reversed(await _load_chain_rows(session, org_id=org_id, version=version)))
    children_map = await children_for_versions(session, org_id=org_id, version_ids=[row.id for row in chain])
    effective = resolve_effective_agent_secret_refs([children_map[row.id].secret_refs for row in chain])
    digest = agent_delivery_digest(chain, children_map)
    return chain, children_map, agent_secret_bindings(effective, delivery_digest=digest)


async def create_draft_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    payload: Mapping[str, Any],
    source: str = "authored",
    secret_use_actor: SecretUseActor | None = None,
) -> tuple[AgentVersion, AgentVersionChildren]:
    """Create a new draft agent version with validated composition children."""
    agent = await lock_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    cleaned = await _clean_scalar_payload(session, org_id=org_id, agent=agent, payload=payload, existing=None)
    kind = cleaned.get("kind", agent.kind)
    cleaned.setdefault("kind", kind)
    cleaned.setdefault("harness", None)
    cleaned.setdefault("model_class", None)
    cleaned.setdefault("model_backend_id", None)
    cleaned.setdefault("prompt_template", None)
    cleaned.setdefault("agent_commands", None)
    cleaned.setdefault("token_budget", None)
    cleaned.setdefault("parameter_schema_id", None)
    cleaned.setdefault("input_schema_id", None)
    cleaned.setdefault("input_schema_version", None)
    cleaned.setdefault("output_schema_id", None)
    cleaned.setdefault("output_schema_version", None)
    cleaned.setdefault("schema_profile", None)
    cleaned.setdefault("required_environment_capabilities", [])
    cleaned.setdefault("permissions_json", {})
    if source not in AGENT_VERSION_SOURCES:
        raise _validation("source is invalid")
    cleaned["source"] = source
    parent_id = cleaned.get("parent_version_id")
    prepared = await _prepare_children(session, org_id=org_id, parent_version_id=parent_id, payload=payload)
    proposed_bindings = await _proposed_create_bindings(session, org_id=org_id, parent_id=parent_id, prepared=prepared)
    await enforce_secret_use(
        session,
        actor=secret_use_actor,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        operation="agent_version.create",
        resource_type="agent_version",
        resource_id=None,
        incoming=proposed_bindings,
        stored=set(),
        is_new_resource=True,
        audit_context={"agent_id": str(agent_id)},
    )
    version_no = await next_version_no(session, org_id=org_id, agent_id=agent_id)
    created = await create_agent_version(
        session,
        org_id=org_id,
        agent_id=agent_id,
        version_no=version_no,
        fields={**cleaned, "created_by": account_id},
    )
    await replace_agent_version_children(
        session,
        org_id=org_id,
        version_id=created.id,
        snippets=prepared.get("snippets", []),
        files=prepared.get("files", []),
        mcp_servers=prepared.get("mcp_servers", []),
        secret_refs=prepared.get("secret_refs", []),
    )
    await session.flush()
    _chain, _children_map, incoming_bindings = await _chain_secret_state(session, org_id=org_id, version=created)
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        resource_id=created.id,
        bindings=incoming_bindings,
    )
    await _emit_version_events(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        version=created,
        cleaned={**cleaned, "_created": True},
        prepared=prepared,
    )
    await _emit_child_binding_events(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        version=created,
        existing_children=None,
        prepared=prepared,
    )
    children = await children_for_version(session, org_id=org_id, version_id=created.id)
    return created, children


async def update_draft_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    payload: Mapping[str, Any],
    secret_use_actor: SecretUseActor | None = None,
) -> tuple[AgentVersion, AgentVersionChildren]:
    """Edit a draft agent version and replace any supplied child-row collections."""
    agent = await lock_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    version = await lock_agent_version(session, version_id, org_id=org_id)
    if version is None or version.agent_id != agent_id:
        raise AgentNotFoundError(_AGENT_VERSION_NOT_FOUND)
    if version.status != "draft":
        raise AgentConflictError("Published and archived agent versions are immutable")
    stored_chain, stored_children_map, stored_bindings = await _chain_secret_state(session, org_id=org_id, version=version)
    existing_children = await children_for_version(session, org_id=org_id, version_id=version.id)
    cleaned = await _clean_scalar_payload(session, org_id=org_id, agent=agent, payload=payload, existing=version)
    parent_id = cleaned.get("parent_version_id", version.parent_version_id)
    prepared = await _prepare_children(
        session,
        org_id=org_id,
        parent_version_id=parent_id,
        payload=payload,
        existing_children=existing_children,
    )
    clearing_secret_refs = _clears_existing_secret_refs(payload, existing_children)
    proposed_bindings = _proposed_update_bindings(
        version=version,
        cleaned=cleaned,
        existing_children=existing_children,
        prepared=prepared,
        stored_chain=stored_chain,
        stored_children_map=stored_children_map,
    )
    await enforce_secret_use(
        session,
        actor=secret_use_actor,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        operation="agent_version.update",
        resource_type="agent_version",
        resource_id=version.id,
        incoming=proposed_bindings,
        stored=stored_bindings,
        always_required_reason="clearing_requires_secret_use" if clearing_secret_refs else None,
        audit_context={"agent_id": str(agent_id), "version_id": str(version.id)},
    )
    if cleaned:
        updates = {key: value for key, value in cleaned.items() if key != "kind"}
        update_agent_version_fields(version, updates)
    await replace_agent_version_children(
        session,
        org_id=org_id,
        version_id=version.id,
        snippets=prepared.get("snippets"),
        files=prepared.get("files"),
        mcp_servers=prepared.get("mcp_servers"),
        secret_refs=prepared.get("secret_refs"),
    )
    await session.flush()
    _incoming_chain, _incoming_children_map, incoming_bindings = await _chain_secret_state(session, org_id=org_id, version=version)
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        resource_id=version.id,
        bindings=incoming_bindings,
    )
    await _emit_version_events(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        version=version,
        cleaned=cleaned,
        prepared=prepared,
    )
    await _emit_child_binding_events(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        version=version,
        existing_children=existing_children,
        prepared=prepared,
    )
    children = await children_for_version(session, org_id=org_id, version_id=version.id)
    return version, children


async def _load_chain_rows(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> list[AgentVersion]:
    chain: list[AgentVersion] = [version]
    seen: set[uuid.UUID] = {version.id}
    cursor = version.parent_version_id
    while cursor is not None:
        if cursor in seen:
            raise _validation("agent_parent_cycle: extends chain contains a cycle")
        if len(chain) > MAX_EXTENDS_DEPTH:
            raise _validation("agent_parent_depth_exceeded: extends chain exceeds the depth cap")
        parent = await get_agent_version(session, cursor, org_id=org_id)
        if parent is None:
            raise _validation("parent_version_id references an agent version that does not exist in this organisation")
        if parent.status != "published":
            raise _validation("agent_version_unpublished: parent_version_id must reference a published agent version")
        if parent.kind != version.kind:
            raise _validation("agent_kind_mismatch: parent version has a different kind")
        seen.add(cursor)
        chain.append(parent)
        cursor = parent.parent_version_id
    return chain


async def _snippet_inputs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    chain_children: Mapping[uuid.UUID, AgentVersionChildren],
) -> dict[str, SnippetVersionInput]:
    ids: set[uuid.UUID] = set()
    for children in chain_children.values():
        for row in children.snippets:
            ids.add(row.snippet_version_id)
    if not ids:
        return {}
    from farna.db.models.snippet import Snippet, SnippetVersion

    rows = (
        await session.execute(
            select(SnippetVersion, Snippet)
            .join(Snippet, Snippet.id == SnippetVersion.snippet_id)
            .where(
                SnippetVersion.id.in_(ids),
                SnippetVersion.organisation_id == org_id,
                Snippet.organisation_id == org_id,
            )
        )
    ).all()
    found: dict[uuid.UUID, SnippetVersionInput] = {}
    for version_row, snippet_row in rows:
        found[version_row.id] = SnippetVersionInput(
            id=str(version_row.id),
            snippet_id=str(snippet_row.id),
            slug=snippet_row.slug,
            kind=snippet_row.kind,
            version_no=version_row.version_no,
            body=version_row.body,
            body_sha256=version_row.body_sha256,
            name=snippet_row.name,
            config_json=dict(version_row.config_json or {}),
        )
    for snippet_version_id in ids:
        if snippet_version_id not in found:
            raise _validation("agent_snippet_missing: a referenced snippet version no longer exists")
    return {str(key): value for key, value in found.items()}


async def _mcp_inputs_from_rows(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    chain_children: Mapping[uuid.UUID, AgentVersionChildren],
    strict: bool,
) -> dict[uuid.UUID, McpServer]:
    ids: set[uuid.UUID] = set()
    for children in chain_children.values():
        for row in children.mcp_servers:
            if row.mode != "remove":
                ids.add(row.mcp_server_id)
    if not ids:
        return {}
    servers = (await session.execute(select(McpServer).where(McpServer.id.in_(ids), McpServer.organisation_id == org_id))).scalars().all()
    found = {server.id: server for server in servers}
    for server_id in ids:
        server = found.get(server_id)
        if server is None or server.deleted_at is not None:
            raise _validation("agent_mcp_missing: a referenced MCP server no longer exists")
        if strict and server.approval_status != "approved":
            raise _validation(f"agent_mcp_unapproved: MCP server {server_id} is not approved")
    return found


def _mcp_server_input(server: McpServer) -> McpServerInput:
    return McpServerInput(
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
    )


def _snippet_operations(rows: list[AgentVersionSnippet]) -> tuple[SnippetOperation, ...]:
    return tuple(
        SnippetOperation(
            mode=row.mode,
            target_key=row.target_key,
            snippet_version_id=str(row.snippet_version_id),
            ordinal=row.ordinal,
        )
        for row in rows
    )


def _file_operations(children: AgentVersionChildren, inherited_paths: set[str]) -> tuple[FileOperation, ...]:
    operations: list[FileOperation] = []
    for row in children.files:
        if row.mode == "remove":
            operations.append(FileOperation(path=row.path, mode="remove"))
            continue
        key = row.path.lower()
        mode = "override" if key in inherited_paths or row.mode == "override" else "include"
        operations.append(FileOperation(path=row.path, mode=mode, content=row.content or "", sha256=row.sha256))
    return tuple(operations)


def _mcp_operations(
    children: AgentVersionChildren,
    servers: Mapping[uuid.UUID, McpServer],
    inherited_ids: set[uuid.UUID],
) -> tuple[McpOperation, ...]:
    operations: list[McpOperation] = []
    for row in children.mcp_servers:
        if row.mode == "remove":
            operations.append(McpOperation(mode="remove", mcp_server_id=str(row.mcp_server_id), server=None))
            continue
        server = servers[row.mcp_server_id]
        mode = "repin" if row.mcp_server_id in inherited_ids or row.mode in ("override", "repin") else "include"
        operations.append(
            McpOperation(
                mode=mode,
                mcp_server_id=str(row.mcp_server_id),
                server=_mcp_server_input(server),
                tools_hash=row.tools_hash,
                allowed_tools=tuple(row.allowed_tools_json or ()),
            )
        )
    return tuple(operations)


def _secret_ref_operations(
    children: AgentVersionChildren,
    inherited_envs: set[str],
) -> tuple[SecretRefOperation, ...]:
    operations: list[SecretRefOperation] = []
    for row in children.secret_refs:
        if row.mode == "remove":
            operations.append(SecretRefOperation(mode="remove", env_var=row.env_var))
            continue
        mode = "override" if row.env_var in inherited_envs or row.mode == "override" else "include"
        operations.append(
            SecretRefOperation(
                mode=mode,
                env_var=row.env_var,
                secret_key=row.secret_key or "",
                purpose=row.purpose,
            )
        )
    return tuple(operations)


async def _build_resolver_inputs(  # NOSONAR S3776 - one resolver-input assembly pass over version, child and ref arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version: AgentVersion,
    strict: bool,
) -> tuple[AgentVersionInput, dict[str, AgentVersionInput], dict[str, SnippetVersionInput], dict[uuid.UUID, McpServer]]:
    chain = await _load_chain_rows(session, org_id=org_id, version=version)
    chain_children = await children_for_versions(session, org_id=org_id, version_ids=[row.id for row in chain])
    snippets = await _snippet_inputs(session, org_id=org_id, chain_children=chain_children)
    servers = await _mcp_inputs_from_rows(session, org_id=org_id, chain_children=chain_children, strict=strict)
    inputs: dict[str, AgentVersionInput] = {}
    inherited_paths: set[str] = set()
    inherited_mcp: set[uuid.UUID] = set()
    inherited_envs: set[str] = set()
    ordered = list(reversed(chain))
    for index, row in enumerate(ordered):
        children = chain_children[row.id]
        is_child = index == len(ordered) - 1
        operations_paths = inherited_paths if is_child else set(inherited_paths)
        operations_mcp = inherited_mcp if is_child else set(inherited_mcp)
        operations_envs = inherited_envs if is_child else set(inherited_envs)
        inputs[str(row.id)] = AgentVersionInput(
            id=str(row.id),
            agent_id=str(row.agent_id),
            organisation_id=str(row.organisation_id),
            version_no=row.version_no,
            status=row.status,
            kind=row.kind,
            parent_version_id=str(row.parent_version_id) if row.parent_version_id else None,
            harness=row.harness,
            model_class=row.model_class,
            snippets=_snippet_operations(children.snippets),
            files=_file_operations(children, operations_paths),
            mcp_servers=_mcp_operations(children, servers, operations_mcp),
            secret_refs=_secret_ref_operations(children, operations_envs),
            permissions=dict(row.permissions_json) if row.permissions_json else None,
            required_environment_capabilities=tuple(row.required_environment_capabilities or []),
        )
        for file_item in children.files:
            key = file_item.path.lower()
            if file_item.mode == "remove":
                inherited_paths.discard(key)
            else:
                inherited_paths.add(key)
        for mcp_item in children.mcp_servers:
            if mcp_item.mode == "remove":
                inherited_mcp.discard(mcp_item.mcp_server_id)
            else:
                inherited_mcp.add(mcp_item.mcp_server_id)
        for ref_item in children.secret_refs:
            if ref_item.mode == "remove":
                inherited_envs.discard(ref_item.env_var)
            else:
                inherited_envs.add(ref_item.env_var)
    current = inputs[str(version.id)]
    ancestors = {key: value for key, value in inputs.items() if key != str(version.id)}
    return current, ancestors, snippets, servers


async def _validate_secret_vault_refs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    chain_children: Mapping[uuid.UUID, AgentVersionChildren],
) -> None:
    keys: set[str] = set()
    for children in chain_children.values():
        for row in children.secret_refs:
            if row.mode == "remove" or row.secret_key is None:
                continue
            keys.add(row.secret_key.removeprefix("secretref://"))
    if not keys:
        return
    existing = set((await session.execute(select(Secret.key).where(Secret.organisation_id == org_id, Secret.key.in_(keys)))).scalars().all())
    missing = sorted(keys - existing)
    if missing:
        raise _validation(f"agent_secret_ref_missing: vault keys not found: {', '.join(missing)}")


async def _pin_mcp_hashes(
    session: AsyncSession,
    *,
    children: AgentVersionChildren,
    servers: Mapping[uuid.UUID, McpServer],
) -> None:
    for row in children.mcp_servers:
        if row.mode == "remove":
            continue
        if row.tools_hash is None:
            row.tools_hash = servers[row.mcp_server_id].tools_hash
    await session.flush()


def _effective_model_class(version: AgentVersion, ancestors: Mapping[str, AgentVersionInput]) -> str:
    if version.model_class:
        return version.model_class
    cursor = str(version.parent_version_id) if version.parent_version_id is not None else None
    seen: set[str] = set()
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        item = ancestors.get(cursor)
        if item is None:
            break
        if item.model_class:
            return item.model_class
        cursor = item.parent_version_id
    raise _validation("agent_model_class_missing: harness agent version must resolve a model class")


def _resolve_model_id(model_class: str, *, version_id: uuid.UUID) -> str:
    try:
        validated = validate_identifier(model_class, "model_class")
        registry = _read_registry(get_settings().model_class_registry_path)
        return _model_for_class(registry, validated, str(version_id))
    except AgentCompositionError as exc:
        raise _composition_validation(exc) from None
    except ModelClassResolutionError as exc:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        raise _validation(detail) from None


def _identity_for(agent: Agent) -> AgentIdentity:
    if not agent.slug:
        raise _validation("agent_slug_required: agent identity must have a slug before publishing versions")
    try:
        slug = validate_identifier(agent.slug, "agent slug")
    except AgentCompositionError as exc:
        raise _composition_validation(exc) from None
    display_name = agent.name if len(agent.name) <= 80 else agent.name[:80]
    purpose = agent.description or agent.name
    if len(purpose) > 120:
        purpose = purpose[:120]
    return AgentIdentity(
        agent_id=str(agent.id),
        agent_version_id="",
        persona_id=slug,
        display_name=display_name,
        purpose=purpose,
    )


def _compose_resolution(
    *,
    current: AgentVersionInput,
    ancestors: Mapping[str, AgentVersionInput],
    snippets: Mapping[str, SnippetVersionInput],
    identity: AgentIdentity,
    resolved_model_id: str,
    preview: bool,
) -> AgentResolution:
    try:
        if preview:
            return preview_agent_version(current, ancestors, snippets=snippets, identity=identity, resolved_model_id=resolved_model_id)
        return resolve_agent_version(current, ancestors, snippets=snippets, identity=identity, resolved_model_id=resolved_model_id)
    except AgentCompositionError as exc:
        raise _composition_validation(exc) from None


async def _resolve_version_artifacts(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent: Agent,
    version: AgentVersion,
    strict: bool,
    preview: bool,
) -> tuple[AgentResolution, AgentVersionChildren, dict[uuid.UUID, McpServer]]:
    chain = await _load_chain_rows(session, org_id=org_id, version=version)
    chain_children = await children_for_versions(session, org_id=org_id, version_ids=[row.id for row in chain])
    if strict:
        await _validate_secret_vault_refs(session, org_id=org_id, chain_children=chain_children)
    current, ancestors, snippets, servers = await _build_resolver_inputs(
        session,
        org_id=org_id,
        version=version,
        strict=strict,
    )
    current = replace(current, status="published")
    model_class = _effective_model_class(version, ancestors)
    resolved_model_id = _resolve_model_id(model_class, version_id=version.id)
    identity = _identity_for(agent)
    identity = AgentIdentity(
        agent_id=identity.agent_id,
        agent_version_id=str(version.id),
        persona_id=identity.persona_id,
        display_name=identity.display_name,
        purpose=identity.purpose,
    )
    resolution = _compose_resolution(
        current=current,
        ancestors=ancestors,
        snippets=snippets,
        identity=identity,
        resolved_model_id=resolved_model_id,
        preview=preview,
    )
    children = chain_children[version.id]
    return resolution, children, servers


async def publish_agent_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
    secret_use_actor: SecretUseActor | None = None,
) -> AgentVersion:
    """Publish a draft agent version and atomically persist its resolved artefacts."""
    agent = await lock_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    version = await lock_agent_version(session, version_id, org_id=org_id)
    if version is None or version.agent_id != agent_id:
        raise AgentNotFoundError(_AGENT_VERSION_NOT_FOUND)
    if version.status != "draft":
        raise AgentConflictError("Only draft agent versions can be published")
    _publish_chain, _publish_children, publish_bindings = await _chain_secret_state(session, org_id=org_id, version=version)
    await enforce_secret_use(
        session,
        actor=secret_use_actor,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        operation="agent_version.publish",
        resource_type="agent_version",
        resource_id=version.id,
        incoming=publish_bindings,
        stored=publish_bindings,
        always_required_reason="publish_requires_secret_use",
        audit_context={"agent_id": str(agent_id), "version_id": str(version.id)},
    )
    await record_secret_ref_stamps(
        session,
        org_id=org_id,
        surface=SURFACE_AGENT_VERSION_SECRET_REF,
        resource_id=version.id,
        bindings=publish_bindings,
    )
    resolution, children, servers = await _resolve_version_artifacts(
        session,
        org_id=org_id,
        agent=agent,
        version=version,
        strict=True,
        preview=False,
    )
    await _pin_mcp_hashes(session, children=children, servers=servers)
    if version.kind == "harness":
        resolved_harness = resolution.resolved_json.get("harness")
        if not isinstance(resolved_harness, str) or not resolved_harness:
            raise _validation("agent_harness_missing: resolved harness agent version has no harness target")
        version.harness = resolved_harness
    resolved_model = resolution.resolved_json.get("model")
    if version.model_class is None and isinstance(resolved_model, Mapping):
        resolved_model_class = resolved_model.get("modelClass")
        if isinstance(resolved_model_class, str) and resolved_model_class:
            version.model_class = resolved_model_class
    version.resolved_json = resolution.resolved_json
    version.resolved_digest = resolution.resolved_digest
    version.bundle_text = resolution.bundle_text
    version.bundle_digest = resolution.bundle_digest
    version.status = "published"
    version.published_at = datetime.now(UTC)
    version.published_by = account_id
    agent.current_version_id = version.id
    await session.flush()
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="agent_version_published",
        resource_type="agent_version",
        resource_id=version.id,
        payload={
            "agent_id": str(agent.id),
            "agent_version_id": str(version.id),
            "version_no": version.version_no,
            "parent_version_id": str(version.parent_version_id) if version.parent_version_id else None,
            "resolved_digest": version.resolved_digest,
            "bundle_digest": version.bundle_digest,
            "harness": version.harness,
            "model_class": version.model_class,
        },
    )
    return version


async def preview_agent_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
) -> AgentResolution:
    """Resolve a version with provenance without persisting any artefacts."""
    agent = await get_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    version = await get_agent_version(session, version_id, org_id=org_id)
    if version is None or version.agent_id != agent_id:
        raise AgentNotFoundError(_AGENT_VERSION_NOT_FOUND)
    resolution, _children, _servers = await _resolve_version_artifacts(
        session,
        org_id=org_id,
        agent=agent,
        version=version,
        strict=False,
        preview=True,
    )
    return resolution


async def archive_agent_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    version_id: uuid.UUID,
) -> AgentVersion:
    """Archive a published agent version and move the current pointer if needed."""
    agent = await lock_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    version = await lock_agent_version(session, version_id, org_id=org_id)
    if version is None or version.agent_id != agent_id:
        raise AgentNotFoundError(_AGENT_VERSION_NOT_FOUND)
    if version.status != "published":
        raise AgentConflictError("Only published agent versions can be archived")
    if await version_is_parent_of_another(session, org_id=org_id, version_id=version.id):
        raise AgentConflictError("Agent version is extended by a child version and cannot be archived")
    version.status = "archived"
    if agent.current_version_id == version.id:
        agent.current_version_id = await _latest_published_excluding(session, org_id=org_id, agent_id=agent.id, exclude_id=version.id)
    await session.flush()
    await _audit(
        session,
        org_id=org_id,
        actor_user_id=account_id,
        event_type="agent_version_archived",
        resource_type="agent_version",
        resource_id=version.id,
        payload={
            "agent_id": str(agent.id),
            "agent_version_id": str(version.id),
            "version_no": version.version_no,
        },
    )
    return version


async def _latest_published_excluding(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    exclude_id: uuid.UUID,
) -> uuid.UUID | None:
    from farna.db.crud.agent_version import latest_published_version_id

    return await latest_published_version_id(session, org_id=org_id, agent_id=agent_id, exclude_id=exclude_id)


async def _resolve_export_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent: Agent,
    version_ref: str | None,
) -> AgentVersion:
    if version_ref is None:
        if agent.current_version_id is None:
            raise AgentNotFoundError("Agent has no current published version")
        version = await get_agent_version(session, agent.current_version_id, org_id=org_id)
    elif version_ref.isdigit():
        result = await session.execute(
            select(AgentVersion).where(
                AgentVersion.agent_id == agent.id,
                AgentVersion.organisation_id == org_id,
                AgentVersion.version_no == int(version_ref),
            )
        )
        version = result.scalar_one_or_none()
    else:
        try:
            requested = uuid.UUID(version_ref)
        except ValueError:
            raise _validation("version must be a version number or UUID") from None
        version = await get_agent_version(session, requested, org_id=org_id)
    if version is None or version.agent_id != agent.id:
        raise AgentNotFoundError(_AGENT_VERSION_NOT_FOUND)
    return version


async def _append_agent_exported_event(
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None,
    actor_role: str | None,
    result: Mapping[str, Any],
) -> None:
    """Append the rich agent_exported event on a fresh audit session (fail-open)."""
    try:
        from farna.core.audit_coverage import audit_session

        async with asynccontextmanager(audit_session)() as audit_session_db, audit_session_db.begin():
            await set_rls_org(audit_session_db, org_id)
            if account_id is not None:
                await set_rls_user_context(audit_session_db, account_id, actor_role or "")
            await append_audit_event(
                audit_session_db,
                org_id=org_id,
                event_type="agent_exported",
                actor_user_id=account_id,
                resource_type="agent_version",
                resource_id=uuid.UUID(str(result["agent_version_id"])),
                payload_json={
                    "agent_id": result["agent_id"],
                    "agent_version_id": result["agent_version_id"],
                    "version_no": result["version_no"],
                    "bundle_digest": result["bundle_digest"],
                },
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "agents.export_audit_failed",
            extra={
                "org_id": str(org_id),
                "agent_version_id": str(result.get("agent_version_id")),
            },
            exc_info=True,
        )


async def export_agent_version_service(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_ref: str | None,
    export_format: str,
    account_id: uuid.UUID | None = None,
    actor_role: str | None = None,
) -> dict[str, Any]:
    """Export a published version as its deterministic flattened .farna file tree."""
    if export_format != "farna":
        raise _validation("format must be farna")
    agent = await get_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError(_AGENT_NOT_FOUND)
    version = await _resolve_export_version(session, org_id=org_id, agent=agent, version_ref=version_ref)
    if version.status not in ("published", "archived") or version.bundle_text is None or version.bundle_digest is None:
        raise AgentConflictError("Agent version is not published")
    try:
        bundle = verify_bundle_bytes(
            version.bundle_text.encode("utf-8"),
            expect_digest=version.bundle_digest,
            agent_version_id=str(version.id),
        )
    except AgentBundleError as exc:
        raise AgentConflictError(f"Stored agent bundle failed verification: {exc.code}") from None
    files = [{"path": item["path"], "content": item["content"]} for item in bundle["files"]]
    snippets = await _export_effective_snippets(session, org_id=org_id, version=version)
    result = {
        "agent_id": str(agent.id),
        "agent_version_id": str(version.id),
        "version_no": version.version_no,
        "format": "farna",
        "bundle_digest": version.bundle_digest,
        "files": files,
        "provenance": {
            "source": version.source,
            "agent_version": {"id": str(version.id), "version": version.version_no},
            "snippets": [{"id": item["id"], "version": item["version"]} for item in snippets],
        },
        "snippets": snippets,
    }
    await _append_agent_exported_event(
        org_id=org_id,
        account_id=account_id,
        actor_role=actor_role,
        result=result,
    )
    return result


def _mask_secret_reference(value: str | None) -> str | None:
    return _MASK if value is not None else None


def _snippet_entry_version_id(entry: Any) -> uuid.UUID | None:
    if not isinstance(entry, Mapping):
        return None
    raw_id = entry.get("snippetVersionId")
    if raw_id is None:
        return None
    try:
        return uuid.UUID(str(raw_id))
    except (TypeError, ValueError):
        return None


def _append_snippet_entries(entries: list[Any], ordered: list[uuid.UUID], seen: set[uuid.UUID]) -> None:
    for entry in entries:
        version_id = _snippet_entry_version_id(entry)
        if version_id is not None and version_id not in seen:
            seen.add(version_id)
            ordered.append(version_id)


def _resolved_snippet_version_ids(resolved_json: Any) -> list[uuid.UUID] | None:
    """Return effective snippet-version ids from a resolved composition.

    Extended child versions store only their own operation rows, so their
    effective snippets include inherited entries (minus removals/overrides)
    flattened in ``resolved_json.roleSnippets`` / ``guidanceSnippets``. Returns
    ``None`` only when the resolved payload predates those lists, signalling
    the direct-children fallback.
    """
    if not isinstance(resolved_json, Mapping):
        return None
    ordered: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    saw_list = False
    for key in ("roleSnippets", "guidanceSnippets"):
        if key not in resolved_json:
            continue
        entries = resolved_json[key]
        if not isinstance(entries, list):
            return None
        saw_list = True
        _append_snippet_entries(entries, ordered, seen)
    return ordered if saw_list else None


async def _export_effective_snippets(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version: AgentVersion,
) -> list[dict[str, Any]]:
    version_ids = _resolved_snippet_version_ids(version.resolved_json)
    if version_ids is None:
        children = await children_for_version(session, org_id=org_id, version_id=version.id)
        version_ids = []
        seen: set[uuid.UUID] = set()
        for row in children.snippets:
            if row.mode == "remove" or row.snippet_version_id in seen:
                continue
            seen.add(row.snippet_version_id)
            version_ids.append(row.snippet_version_id)
    if not version_ids:
        return []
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
    by_id = {snippet_version.id: (snippet_version, snippet) for snippet_version, snippet in rows}
    snippets: list[dict[str, Any]] = []
    for version_id in version_ids:
        pair = by_id.get(version_id)
        if pair is None:
            continue
        snippet_version, snippet = pair
        snippets.append(_export_snippet_version(snippet_version, snippet))
    return snippets


def _export_snippet_version(
    version: SnippetVersion,
    snippet: Snippet,
) -> dict[str, Any]:
    """Project one immutable snippet version into a portable bundle reference."""
    return {
        "id": str(snippet.id),
        "slug": snippet.slug,
        "kind": snippet.kind,
        "version": version.version_no,
        "body": version.body,
        "body_sha256": version.body_sha256,
        "config_json": dict(version.config_json or {}),
    }


def _mask_resolved_json_dict(resolved: dict[str, Any]) -> dict[str, Any]:  # NOSONAR S3776 - one recursive mask pass over resolved JSON values
    refs = resolved.get("secretRefs")
    if isinstance(refs, list):
        for entry in refs:
            if isinstance(entry, dict):
                if "vaultKey" in entry and entry["vaultKey"] is not None:
                    entry["vaultKey"] = _mask_secret_reference(str(entry["vaultKey"]))
                if "reference" in entry and entry["reference"] is not None:
                    entry["reference"] = _mask_secret_reference(str(entry["reference"]))
    return resolved


def mask_version_artifacts(
    version: AgentVersion,
    children: AgentVersionChildren,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return the API-safe resolved_json and secret-ref rows with references masked."""
    resolved: dict[str, Any] | None = None
    if version.resolved_json is not None:
        resolved = _mask_resolved_json_dict(json.loads(json.dumps(version.resolved_json)))
    secret_rows = [
        {
            "env_var": row.env_var,
            "mode": row.mode or "include",
            "secret_key": _mask_secret_reference(row.secret_key),
            "purpose": row.purpose,
        }
        for row in children.secret_refs
    ]
    return resolved, secret_rows


def mask_resolution_json(resolved_json: Mapping[str, Any]) -> dict[str, Any]:
    """Mask secret reference metadata inside a preview resolved model."""
    copied: dict[str, Any] = json.loads(json.dumps(resolved_json))
    return _mask_resolved_json_dict(copied)


__all__ = [
    "AgentVersionChildren",
    "archive_agent_version_service",
    "create_draft_version_service",
    "export_agent_version_service",
    "mask_resolution_json",
    "mask_version_artifacts",
    "preview_agent_version_service",
    "publish_agent_version_service",
    "update_draft_version_service",
]
