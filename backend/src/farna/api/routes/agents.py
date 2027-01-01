"""Agent CRUD REST API."""

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, ClassVar, TypeVar, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import (
    MSG_FEATURE_NOT_AVAILABLE,
    MSG_NOT_FOUND,
    MSG_RESOURCE_ALREADY_EXISTS,
)
from farna.api.db_error_handling import (
    handle_db_errors,
    raise_lock_timeout_conflict_if,
    raise_session_contract_error,
)
from farna.api.dependencies import get_db_session, require_permission, require_permission_any_credential
from farna.api.pagination_params import validate_page
from farna.auth.dependencies import get_current_tenant_user, set_rls_credential_scope_for_principal
from farna.auth.jwt import TenantPrincipal
from farna.core.agent_catalogue import agent_content_diverged
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event
from farna.core.feature_flags import resolve_farna_agents
from farna.core.line_diff import iter_line_diffs
from farna.core.prompt_optimizer import (
    LLMCallable,
    OptimizationFailedError,
    OptimizationResult,
    PromptOptimizer,
)
from farna.core.schema_registry.rendering import SchemaProfile
from farna.core.secret_use import actor_from_principal, enforce_agent_row_secret_use
from farna.core.secrets_backend import create_secrets_backend
from farna.db.crud.agent import (
    add_prompt_version,
    create_agent,
    delete_agent,
    get_agent,
    get_check_results_with_defs,
    get_prompt_version,
    list_agents,
    rollback_prompt_version,
    update_agent,
)
from farna.db.crud.agent_query import list_agents_by_kind
from farna.db.crud.agent_runner_binding import (
    delete_binding,
    list_bindings_for_agent,
    replace_agent_bindings,
)
from farna.db.crud.agent_version import FROZEN_CONTENT_FIELDS, agent_names_by_id
from farna.db.crud.parameter_schema import get_owned_schema
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline
from farna.db.models.schema import SchemaVersion
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import get_settings
from farna.util import sanitise_log_value as _sanitise_log_value
from farna.util.uuid import coerce_uuid

_CODE_AGENT_LIST = "agent.list"
_CODE_MODEL_BACKEND_BINDING_MANAGE = "model_backend.binding.manage"
_MSG_DATABASE_OPERATION_FAILED = "Database operation failed"
_MSG_DATABASE_OPERATION_FAILED_PLEASE = "Database operation failed. Please try again."
_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE = "An unexpected error occurred. Please try again."
_MSG_AGENT_NOT_FOUND = "Agent not found"
_MSG_BINDING_NOT_FOUND = "Binding not found"
_CODE_AGENT_UPDATE = "agent.update"
_CODE_AGENTS_UPDATE_AGENT_ENDPOINT = "agents.update_agent_endpoint"
_CODE_AGENTS_OPTIMIZE_PROMPT = "agents.optimize_prompt"

_CODE_AGENTS_CREATE_AGENT_ENDPOINT = "agents.create_agent_endpoint"
_CODE_AGENTS_APPLY_OPTIMIZED_PROMPT = "agents.apply_optimized_prompt"
_CODE_AGENTS_ROLLBACK_PROMPT = "agents.rollback_prompt"
_CODE_AGENTS_DELETE_AGENT_ENDPOINT = "agents.delete_agent_endpoint"
_CODE_AGENTS_REPLACE_BINDINGS_ENDPOINT = "agents.replace_bindings_endpoint"


_log = logging.getLogger(__name__)
_T = TypeVar("_T")

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])


def _resolve_prompt_template(agent: Any, version: str) -> str | None:
    """Resolve a prompt version label to its template.

    ``"current"`` resolves to the agent's active ``prompt_template``. Any other
    label must exist in ``prompt_version_history``; an unknown label returns
    ``None``. Empty templates resolve to ``""`` (kept distinct from unknown).
    """
    if version == "current":
        return cast("str | None", agent.prompt_template)
    for entry in agent.prompt_version_history or []:
        if entry.get("version") == version:
            tpl = cast("str | None", entry.get("template"))
            return tpl or ""
    return None


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    workspace_id: uuid.UUID | None = Field(None, description="Workspace this agent belongs to (required).")
    description: str | None = None
    is_executable: bool = True
    input_schema_id: uuid.UUID
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID
    output_schema_version: str | None = None
    prompt_template: str = Field(min_length=1)
    model_backend_id: uuid.UUID
    connector_type_refs: ClassVar[list[dict[str, Any]]] = []
    checks: ClassVar[list[dict[str, Any]]] = []
    retry_policy: ClassVar[dict[str, Any]] = {}
    token_budget: int | None = Field(default=None, ge=0)
    max_input_length: int | None = Field(default=None, ge=0)
    library_id: uuid.UUID | None = None
    prompt_always_visible: bool = False
    required_environment_capabilities: list[str]
    # FAR-3056: ``Agent.template_id`` is a UUID FK to ``composite_templates.id``.
    # Typing this as ``str`` let a free-form value such as "opencode" through
    # Pydantic and then get silently downgraded to NULL by the CRUD's lenient
    # ``coerce_uuid``. A ``uuid.UUID`` field makes a non-UUID a loud 422 instead.
    template_id: uuid.UUID | None
    agent_commands: list[str] | None = Field(default=None)
    # FAR-900: Agent-level default schema_profile.  Absent/None = verbatim.
    schema_profile: SchemaProfile | None = None
    # FAR-3313: the parameter schema (``parameter_schemas.id``) whose sets and
    # overrides the pipeline editor offers for this agent. Persisted when
    # non-null; ``None`` leaves the agent unbound.
    parameter_schema_id: uuid.UUID | None = None
    kind: str | None = Field(default=None, pattern=r"^(inline_llm|harness)$")
    slug: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class AgentUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_executable: bool | None = None
    prompt_template: str | None = None
    model_backend_id: uuid.UUID | None = None
    connector_type_refs: list[dict[str, Any]] | None = None
    checks: list[dict[str, Any]] | None = None
    retry_policy: dict[str, Any] | None = None
    token_budget: int | None = Field(default=None, ge=0)
    max_input_length: int | None = Field(default=None, ge=0)
    prompt_always_visible: bool | None = None
    required_environment_capabilities: list[str]
    # FAR-3056: see AgentCreate — a UUID FK, never a free-form string.
    template_id: uuid.UUID | None
    agent_commands: list[str] | None = Field(default=None)
    # FAR-900: Agent-level default schema_profile.
    schema_profile: SchemaProfile | None = None
    # Agent input/output schema (re)assignment and detachment. ``None`` detaches
    # the current binding (both id and version clear together); a UUID
    # (re)binds. Matching the create semantics, an omitted version resolves to
    # the org's "latest" placeholder version.
    input_schema_id: uuid.UUID | None = None
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID | None = None
    output_schema_version: str | None = None
    # FAR-3313: parameter schema (re)assignment. ``None`` detaches the binding;
    # an omitted field leaves the stored value unchanged (the endpoint builds
    # updates with ``exclude_unset=True``).
    parameter_schema_id: uuid.UUID | None = None
    slug: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class CatalogueSourceResponse(BaseModel):
    """Immutable "based on" provenance of an Agent copy from the Agents catalogue."""

    identifier: str
    version: str
    digest: str
    provenance_class: str


class AgentResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    description: str | None
    is_executable: bool
    input_schema_id: uuid.UUID | None
    input_schema_version: str | None
    output_schema_id: uuid.UUID | None
    output_schema_version: str | None
    prompt_template: str
    prompt_version_history: list[dict[str, Any]]
    model_backend_id: uuid.UUID | None
    connector_type_refs: list[dict[str, Any]]
    checks: list[dict[str, Any]] | None
    retry_policy: dict[str, Any]
    token_budget: int | None
    max_input_length: int | None
    library_id: uuid.UUID | None
    prompt_always_visible: bool
    required_environment_capabilities: list[str]
    template_id: uuid.UUID | None
    agent_commands: list[str] | None
    catalogue_source: CatalogueSourceResponse | None = None
    diverged_from_source: bool = False
    # The parameter schema whose sets/overrides the pipeline editor offers for
    # this agent (the Agent model already carries it). Optional on the wire so
    # older pinned payloads that omit it still validate.
    parameter_schema_id: uuid.UUID | None = None
    # FAR-900: Agent-level default schema_profile.  NULL = verbatim.
    schema_profile: str | None = None
    kind: str = "inline_llm"
    slug: str | None = None
    visibility: str = "org"
    owner_team_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    current_version_id: uuid.UUID | None = None
    current_version_no: int | None = None
    current_version_status: str | None = None
    current_version_digest: str | None = None
    current_version_parent_no: int | None = None
    current_version_parent_agent_id: uuid.UUID | None = None
    current_version_parent_agent_name: str | None = None
    current_version_harness: str | None = None
    used_by_count: int | None = None
    created_by: uuid.UUID = Field(validation_alias="account_id")
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @field_validator(
        "current_version_no",
        "current_version_parent_no",
        "used_by_count",
        mode="before",
    )
    @classmethod
    def _coerce_int_version_metadata(cls, value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    @field_validator(
        "current_version_status",
        "current_version_digest",
        "current_version_harness",
        "current_version_parent_agent_name",
        mode="before",
    )
    @classmethod
    def _coerce_str_version_metadata(cls, value: Any) -> str | None:
        return value if isinstance(value, str) else None

    @field_validator("current_version_parent_agent_id", mode="before")
    @classmethod
    def _coerce_parent_agent_id(cls, value: Any) -> uuid.UUID | None:
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError:
                return None
        return None

    @field_validator("catalogue_source", mode="before")
    @classmethod
    def _normalise_catalogue_source(cls, value: Any) -> Any:
        if value is None or isinstance(value, (dict, CatalogueSourceResponse)):
            return value
        return None

    @field_validator("diverged_from_source", mode="before")
    @classmethod
    def _normalise_diverged_flag(cls, value: Any) -> bool:
        return value if isinstance(value, bool) else False

    @field_validator("current_version_id", mode="before")
    @classmethod
    def _normalise_current_version_id(cls, value: Any) -> Any:
        if isinstance(value, uuid.UUID):
            return value
        try:
            return uuid.UUID(value) if isinstance(value, str) else None
        except ValueError:
            return None

    @model_validator(mode="after")
    def _derive_diverged_from_source(self) -> "AgentResponse":
        source = self.catalogue_source
        if source is None:
            return self.model_copy(update={"diverged_from_source": False})
        diverged = agent_content_diverged(
            name=self.name,
            description=self.description,
            is_executable=self.is_executable,
            prompt_template=self.prompt_template,
            model_backend_id=self.model_backend_id,
            input_schema_id=self.input_schema_id,
            input_schema_version=self.input_schema_version,
            output_schema_id=self.output_schema_id,
            output_schema_version=self.output_schema_version,
            template_id=self.template_id,
            parameter_schema_id=self.parameter_schema_id,
            schema_profile=self.schema_profile,
            agent_commands=self.agent_commands,
            required_environment_capabilities=self.required_environment_capabilities,
            connector_type_refs=self.connector_type_refs,
            checks=self.checks,
            retry_policy=self.retry_policy,
            token_budget=self.token_budget,
            max_input_length=self.max_input_length,
            prompt_always_visible=self.prompt_always_visible,
            source_digest=source.digest,
        )
        return self.model_copy(update={"diverged_from_source": diverged})

    @field_validator("connector_type_refs", mode="before")
    @classmethod
    def _normalise_legacy_connector_refs(cls, value: Any) -> Any:
        """Accept bare-string connector refs stored by older library installs.

        FAR-2238: library agent content (e.g. ``PR Review Agent``) was seeded
        with ``connector_type_refs: ["github"]``.  Those rows failed response
        validation, which surfaced as a 422 on ``GET /api/v1/agents`` and broke
        the whole list.  A bare string is read as a ref with no declared
        capabilities.
        """
        if isinstance(value, list):
            return [{"connector_type": v, "capabilities": []} if isinstance(v, str) else v for v in value]
        return value


class AgentListResponse(BaseModel):
    items: list[AgentResponse]
    total: int
    page: int
    page_size: int


async def _build_agent_response(session: AsyncSession, agent: Any, *, org_id: uuid.UUID) -> AgentResponse:
    """Build the response, reading the frozen current version when farna_agents is on."""
    response = AgentResponse.model_validate(agent)
    if not hasattr(agent, "current_version_id"):
        return response
    version_id = agent.current_version_id
    if not isinstance(version_id, uuid.UUID):
        return response
    if not await resolve_farna_agents(org_id=org_id, session=session):
        return response
    version = await session.get(AgentVersion, version_id)
    if version is None:
        return response
    if version.status != "published":
        return response
    if version.prompt_template is None:
        return response
    return response.model_copy(update={field: getattr(version, field) for field in FROZEN_CONTENT_FIELDS})


class PromptOptimizeRequest(BaseModel):
    check_result_ids: list[uuid.UUID] = Field(min_length=1)
    model_backend_id: uuid.UUID | None = None


class PromptOptimizeResponse(BaseModel):
    suggested_prompt: str
    rationale: str
    analysis: str
    version: str


class ApplyOptimizedPromptRequest(BaseModel):
    suggested_prompt: str = Field(min_length=1)
    rationale: str | None = None
    optimize_version: str | None = None
    check_result_ids: list[uuid.UUID] | None = None


class PromptVersionListEntry(BaseModel):
    version: str
    created_at: str
    notes: str
    optimized_from: str | None = None
    check_result_ids: ClassVar[list[str]] = []


class PromptVersionDetail(BaseModel):
    version: str
    template: str
    created_at: str
    notes: str
    optimized_from: str | None = None
    check_result_ids: ClassVar[list[str]] = []


class PromptDiffRequest(BaseModel):
    version_a: str
    version_b: str


class DiffLine(BaseModel):
    type: str  # "added" | "removed" | "unchanged"
    content: str
    line_number_a: int | None = None
    line_number_b: int | None = None


class PromptDiffResponse(BaseModel):
    version_a: str
    version_b: str
    lines: list[DiffLine]


class PromptRollbackResponse(BaseModel):
    agent: AgentResponse
    message: str


async def _resolve_schema_binding(
    session: AsyncSession,
    *,
    schema_id: uuid.UUID | None,
    version: str | None,
    org_id: uuid.UUID,
) -> tuple[uuid.UUID | None, str | None]:
    """Validate a requested input/output schema ref for an agent PATCH.

    Mirrors the create path: an omitted version resolves to the org's ``latest``
    placeholder version, and a ``None`` schema id is a detach (carries no
    version). A non-``None`` id whose ``(id, version)`` pair does not resolve to
    a schema version owned by *this* org is refused with 422 — the same
    boundary the create endpoint enforces through its IntegrityError mapping.
    """
    if schema_id is None:
        return None, None
    resolved_version = version or "latest"
    result = await session.execute(
        select(SchemaVersion)
        .where(
            SchemaVersion.schema_id == schema_id,
            SchemaVersion.version == resolved_version,
            SchemaVersion.organisation_id == org_id,
        )
        .limit(1)
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Referenced schema version not found. Verify the IDs are correct.",
        )
    return schema_id, resolved_version


async def _resolve_parameter_schema_ref(
    session: AsyncSession,
    *,
    schema_id: uuid.UUID | None,
    org_id: uuid.UUID,
) -> uuid.UUID | None:
    """Validate an agent's ``parameter_schema_id`` reference for this org.

    ``None`` is an unbound agent (allowed). A non-``None`` id must name an
    existing, non-deleted ``ParameterSchema`` owned by the caller's
    organisation; a missing or foreign id is refused with 422 (the same
    boundary ``_resolve_schema_binding`` enforces for input/output schemas),
    so a bad reference is a clear validation error rather than a raw FK
    collision or a cross-tenant pointer.
    """
    if schema_id is None:
        return None
    schema = await get_owned_schema(session, schema_id, org_id)
    if schema is None or schema.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Referenced parameter schema not found. Verify the ID is correct.",
        )
    return schema_id


def _normalise_schema_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """Drop ``input_schema_version``/``output_schema_version`` sent without an id.

    A version-only entry cannot be bound to any schema (the (id, version, org)
    FK needs the id), so it is dropped rather than silently applied. Id-only
    entries are left for the route to resolve to ``latest``.
    """
    for id_key, version_key in (
        ("input_schema_id", "input_schema_version"),
        ("output_schema_id", "output_schema_version"),
    ):
        if id_key not in updates:
            updates.pop(version_key, None)
    return updates


def _validate_generic_agent(
    name: str,
    is_executable: bool,
    description: str | None,
    checks: list[dict[str, Any]],
    library_id: uuid.UUID | None,
) -> None:
    """Validate criteria for generic (non-library) agents.

    Library-sourced agents (those with a ``library_id``) inherit trust and
    documentation from their source — they bypass generic-agent checks.

    Generic user-defined agents are experimental per PRD §8.2 and must
    satisfy the following criteria before they can execute in a pipeline:
      - An executable generic agent MUST have a ``description`` so other
        pipeline authors can understand its purpose.
      - A non-executable agent (template or blueprint) MUST also have a
        ``description``, since it serves as documentation for future agents.
      - Executable generic agents with *novel schema pairs* (no matching
        library primitive) SHOULD define at least one check for quality
        assurance.  In alpha this is a logged advisory; in production it
        becomes a hard requirement (see PRD §15 — "require check rubric
        before production promotion").
    """
    if library_id is not None:
        return

    if is_executable and not description:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(f"Generic agent '{name}' has no description. User-defined executable Agent definitions must include a description so that pipeline authors can understand the Agent definition's purpose."),
        )

    if not is_executable and not description:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(f"Non-executable agent '{name}' has no description. Template and blueprint Agent definitions must include a description that documents the intended use of the Agent definition."),
        )

    if is_executable and not checks:
        _log.warning(
            "Generic executable agent '%s' has no check definitions. Per PRD §8.2, generic agents are experimental and require an check rubric before production promotion. Consider adding at least one check before deploying this agent in a production pipeline.",
            _sanitise_log_value(name),
        )


def _validate_agent_git_content(
    prompt_template: str | None = None,
    agent_commands: list[str] | None = None,
) -> None:
    """Save-time pin gate for git-sourced content refs on Agent rows (FAR-220).

    REST wrapper: delegates to the shared core helper
    (:func:`farna.core.pipeline_engine.git_content.validate_agent_git_content_values`,
    also called by the MCP ``create_agent`` tool so that surface cannot bypass
    the gate) and converts the typed :class:`GitContentRefError` to HTTP 422.
    The three fail-closed codes and their messages live in the shared helper.
    """
    from farna.core.pipeline_engine.git_content import GitContentRefError
    from farna.core.pipeline_engine.git_content import (
        validate_agent_git_content_values as _validate_agent_git_content_values,
    )

    try:
        _validate_agent_git_content_values(prompt_template=prompt_template, agent_commands=agent_commands)
    except GitContentRefError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None


def _graph_node_references(graph: list[Any] | None) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    direct_ids: set[uuid.UUID] = set()
    version_ids: set[uuid.UUID] = set()
    for node in graph or []:
        if not isinstance(node, dict):
            continue
        agent_id = coerce_uuid(node.get("agent_id"))
        if agent_id is not None:
            direct_ids.add(agent_id)
        version_id = coerce_uuid(node.get("agent_version_id"))
        if version_id is not None:
            version_ids.add(version_id)
    return direct_ids, version_ids


async def _version_agent_map(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_ids: set[uuid.UUID],
) -> dict[uuid.UUID, uuid.UUID]:
    if not version_ids:
        return {}
    rows = (
        await session.execute(
            select(AgentVersion.id, AgentVersion.agent_id).where(
                AgentVersion.organisation_id == org_id,
                AgentVersion.id.in_(version_ids),
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}


def _referenced_agent_ids(
    direct_ids: set[uuid.UUID],
    version_ids: set[uuid.UUID],
    version_agents: dict[uuid.UUID, uuid.UUID],
) -> set[uuid.UUID]:
    referenced = set(direct_ids)
    for version_id in version_ids:
        agent_id = version_agents.get(version_id)
        if agent_id is not None:
            referenced.add(agent_id)
    return referenced


async def _agent_usage_counts(session: AsyncSession, *, org_id: uuid.UUID) -> dict[uuid.UUID, int]:
    rows = (await session.execute(select(Pipeline.graph_nodes_json).where(Pipeline.organisation_id == org_id, Pipeline.archived_at.is_(None)))).scalars().all()
    pipelines = [_graph_node_references(graph) for graph in rows]
    all_version_ids: set[uuid.UUID] = set()
    for _, version_ids in pipelines:
        all_version_ids.update(version_ids)
    version_agents = await _version_agent_map(session, org_id=org_id, version_ids=all_version_ids)
    counts: dict[uuid.UUID, int] = {}
    for direct_ids, version_ids in pipelines:
        for agent_id in _referenced_agent_ids(direct_ids, version_ids, version_agents):
            counts[agent_id] = counts.get(agent_id, 0) + 1
    return counts


async def _agent_versions_by_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_ids: set[uuid.UUID],
) -> dict[uuid.UUID, AgentVersion]:
    if not version_ids:
        return {}
    rows = (await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == org_id, AgentVersion.id.in_(version_ids)))).scalars().all()
    return {version.id: version for version in rows}


async def _parent_version_metadata_by_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_ids: set[uuid.UUID],
) -> dict[uuid.UUID, tuple[int, uuid.UUID]]:
    if not version_ids:
        return {}
    rows = (
        await session.execute(
            select(AgentVersion.id, AgentVersion.version_no, AgentVersion.agent_id).where(
                AgentVersion.organisation_id == org_id,
                AgentVersion.id.in_(version_ids),
            )
        )
    ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


def _parent_version_ids(versions_by_id: dict[uuid.UUID, AgentVersion]) -> set[uuid.UUID]:
    parent_ids: set[uuid.UUID] = set()
    for version in versions_by_id.values():
        if version.parent_version_id is not None:
            parent_ids.add(version.parent_version_id)
    return parent_ids


def _agent_version_fields(
    agent: Agent,
    *,
    versions_by_id: dict[uuid.UUID, AgentVersion],
    parent_metadata: dict[uuid.UUID, tuple[int, uuid.UUID]],
    parent_agent_names: dict[uuid.UUID, str],
    usage: dict[uuid.UUID, int],
) -> dict[str, Any]:
    current_version_id = getattr(agent, "current_version_id", None)
    version = versions_by_id.get(current_version_id) if current_version_id is not None else None
    if version is None:
        return {
            "current_version_no": None,
            "current_version_status": None,
            "current_version_digest": None,
            "current_version_parent_no": None,
            "current_version_parent_agent_id": None,
            "current_version_parent_agent_name": None,
            "current_version_harness": None,
            "used_by_count": usage.get(agent.id, 0),
        }
    parent_meta = parent_metadata.get(version.parent_version_id) if version.parent_version_id is not None else None
    parent_no = parent_meta[0] if parent_meta is not None else None
    parent_agent_id = parent_meta[1] if parent_meta is not None else None
    return {
        "current_version_no": version.version_no,
        "current_version_status": version.status,
        "current_version_digest": version.bundle_digest or version.resolved_digest,
        "current_version_parent_no": parent_no,
        "current_version_parent_agent_id": parent_agent_id,
        "current_version_parent_agent_name": parent_agent_names.get(parent_agent_id) if parent_agent_id is not None else None,
        "current_version_harness": version.harness,
        "used_by_count": usage.get(agent.id, 0),
    }


async def _agent_version_metadata(
    session: AsyncSession,
    agents: list[Agent],
    *,
    org_id: uuid.UUID,
) -> dict[uuid.UUID, dict[str, Any]]:
    usage = await _agent_usage_counts(session, org_id=org_id)
    version_ids: set[uuid.UUID] = {current_version_id for agent in agents if (current_version_id := getattr(agent, "current_version_id", None)) is not None}
    versions_by_id = await _agent_versions_by_id(session, org_id=org_id, version_ids=version_ids)
    parent_metadata = await _parent_version_metadata_by_id(session, org_id=org_id, version_ids=_parent_version_ids(versions_by_id))
    parent_agent_names = await agent_names_by_id(session, org_id=org_id, agent_ids={parent_agent_id for _, parent_agent_id in parent_metadata.values()})
    return {
        agent.id: _agent_version_fields(
            agent,
            versions_by_id=versions_by_id,
            parent_metadata=parent_metadata,
            parent_agent_names=parent_agent_names,
            usage=usage,
        )
        for agent in agents
    }


@router.get("")
@handle_db_errors("agents.list_agents_endpoint")
async def list_agents_endpoint(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    catalogue_only: bool = Query(default=False),
    kind: str | None = Query(default=None),
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    # FAR-681 QA: any-credential so declarative apply can resolve agent
    # name-refs with an mk_ org API key (the other five apply-moved list
    # endpoints share this pattern). Credential semantic change vs the former
    # JWT-only gate: an mk_ bearer that used to get 401 (token rejected) now
    # PASSES authentication and gets 403 only when its clamped org role is
    # below the agent.list floor.
    principal: TenantPrincipal = require_permission_any_credential(_CODE_AGENT_LIST),
) -> AgentListResponse:
    validate_page(page)
    if kind is not None and kind not in ("inline_llm", "harness"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid agent kind filter")
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_credential_scope_for_principal(session, principal)
            if workspace_id is not None:
                await require_workspace_open(
                    session,
                    workspace_id=workspace_id,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    org_role=principal.org_role,
                )
            if kind is None:
                result = await list_agents(
                    session,
                    org_id=principal.organisation_id,
                    page=page,
                    page_size=page_size,
                    catalogue_only=catalogue_only,
                    workspace_id=workspace_id,
                )
            else:
                result = await list_agents_by_kind(
                    session,
                    org_id=principal.organisation_id,
                    kind=kind,
                    page=page,
                    page_size=page_size,
                    catalogue_only=catalogue_only,
                    workspace_id=workspace_id,
                )
            metadata = await _agent_version_metadata(session, result.items, org_id=principal.organisation_id)
    except ProgrammingError:
        _log.exception("agents.list_agents_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.list_agents_endpoint")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error listing agents")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    items = [AgentResponse.model_validate(agent).model_copy(update=metadata.get(agent.id, {})) for agent in result.items]
    return AgentListResponse(
        items=items,
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


def _is_duplicate_agent_slug_error(exc: IntegrityError) -> bool:
    orig = exc.orig
    constraint = getattr(orig, "constraint_name", None) or ""
    detail = f"{exc} {constraint} {orig}".lower()
    if "uq_agents_org_slug_live" in detail:
        return True
    return "unique" in detail and "agents" in detail and "slug" in detail


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("agent_created", "agent", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_AGENTS_CREATE_AGENT_ENDPOINT)
async def create_agent_endpoint(
    req: AgentCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("agent.create"),
) -> AgentResponse:
    _validate_generic_agent(
        name=req.name,
        is_executable=req.is_executable,
        description=req.description,
        checks=req.checks,
        library_id=req.library_id,
    )
    # FAR-220: git-sourced content refs on Agent rows get the SAME save-time pin
    # gate the pipeline graph gets (an Agent's prompt/commands never pass
    # through the graph validator, only through here / the linked pipeline).
    _validate_agent_git_content(prompt_template=req.prompt_template, agent_commands=req.agent_commands)
    workspace_id = require_workspace_id(req.workspace_id)
    response: AgentResponse
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await require_workspace_open(
                session,
                workspace_id=workspace_id,
                org_id=principal.organisation_id,
                account_id=principal.account_id,
                org_role=principal.org_role,
            )
            input_ver = req.input_schema_version or "latest"
            output_ver = req.output_schema_version or "latest"
            parameter_schema_id = await _resolve_parameter_schema_ref(
                session,
                schema_id=req.parameter_schema_id,
                org_id=principal.organisation_id,
            )
            agent = await create_agent(
                session,
                org_id=principal.organisation_id,
                workspace_id=workspace_id,
                name=req.name,
                account_id=principal.account_id,
                input_schema_id=req.input_schema_id,
                input_schema_version=input_ver,
                output_schema_id=req.output_schema_id,
                output_schema_version=output_ver,
                # The CRUD helper is shared with library/import paths that still
                # hand it raw strings, so it is typed ``str | None``; a validated
                # UUID serialises losslessly and ``coerce_uuid`` parses it back.
                template_id=str(req.template_id) if req.template_id is not None else None,
                agent_commands=req.agent_commands,
                prompt_template=req.prompt_template,
                model_backend_id=req.model_backend_id,
                is_executable=req.is_executable,
                description=req.description,
                connector_type_refs=req.connector_type_refs,
                checks=req.checks,
                retry_policy=req.retry_policy,
                token_budget=req.token_budget,
                max_input_length=req.max_input_length,
                library_id=req.library_id,
                prompt_always_visible=req.prompt_always_visible,
                required_environment_capabilities=req.required_environment_capabilities,
                schema_profile=req.schema_profile,
                parameter_schema_id=parameter_schema_id,
                kind=req.kind or "inline_llm",
            )
            agent.kind = req.kind or "inline_llm"
            if req.slug is not None:
                agent.slug = req.slug
            await session.flush()
            await session.refresh(agent)
            response = await _build_agent_response(session, agent, org_id=principal.organisation_id)
    except IntegrityError as exc:
        _log.exception(_CODE_AGENTS_CREATE_AGENT_ENDPOINT)
        if _is_duplicate_agent_slug_error(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An agent with slug '{req.slug}' already exists in this organisation",
            ) from None
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Referenced schema version or model backend not found. Verify the IDs are correct.",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_CREATE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_AGENTS_CREATE_AGENT_ENDPOINT)
        _log.exception("Database operation failed during agent creation")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error creating agent")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    return response


@router.get("/{agent_id}")
@handle_db_errors("agents.get_agent_endpoint")
async def get_agent_endpoint(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_LIST),
) -> AgentResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            metadata = await _agent_version_metadata(session, [agent], org_id=principal.organisation_id) if agent is not None else {}
    except ProgrammingError:
        _log.exception("agents.get_agent_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.get_agent_endpoint")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error getting agent")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None or agent.organisation_id != principal.organisation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
    return AgentResponse.model_validate(agent).model_copy(update=metadata.get(agent.id, {}))


async def _run_org_scoped_query(  # noqa: UP047 - Python 3.11 preflight AST cannot parse PEP 695 syntax
    session: AsyncSession,
    principal: TenantPrincipal,
    op: Callable[[], Awaitable[_T]],
    *,
    code: str,
    with_user_context: bool = False,
) -> _T:
    """Run ``op`` inside an org-scoped transaction, mapping DB failures."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            if with_user_context:
                await set_rls_user_context(session, principal.account_id, principal.org_role)
            return await op()
    except ProgrammingError:
        _log.exception(code)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, code)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None


async def _load_owned_agent_for_update(
    session: AsyncSession,
    *,
    agent_id: uuid.UUID,
    principal: TenantPrincipal,
) -> Agent:
    """Load the agent for a PATCH, enforcing the caller's org ownership."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            if agent is None or agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_NOT_FOUND)
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error updating agent")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
    return agent


async def _apply_schema_binding_updates(
    session: AsyncSession,
    updates: dict[str, Any],
    *,
    org_id: uuid.UUID,
) -> None:
    """Validate and resolve the PATCH's explicit schema-id keys in place."""
    # Schema (re)assignment / detachment on PATCH (feat-schemas): an explicit
    # schema-id key is validated and resolved before the write so a bad ref is
    # a 422, not a 409 FK collision.
    for id_key, version_key in (
        ("input_schema_id", "input_schema_version"),
        ("output_schema_id", "output_schema_version"),
    ):
        if id_key in updates:
            schema_id, resolved_version = await _resolve_schema_binding(
                session,
                schema_id=updates[id_key],
                version=updates.get(version_key),
                org_id=org_id,
            )
            updates[id_key] = schema_id
            updates[version_key] = resolved_version


async def _write_agent_patch(
    session: AsyncSession,
    *,
    agent_id: uuid.UUID,
    updates: dict[str, Any],
    principal: TenantPrincipal,
) -> AgentResponse:
    """Apply the PATCH and return the response, mapping write-path failures."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await _apply_schema_binding_updates(session, updates, org_id=principal.organisation_id)
            # FAR-3313: an explicit ``parameter_schema_id`` (a UUID to
            # (re)assign, or an explicit ``null`` to clear) is validated
            # against this org before the write; an omitted key is absent from
            # ``updates`` and therefore leaves the stored value unchanged.
            if "parameter_schema_id" in updates:
                updates["parameter_schema_id"] = await _resolve_parameter_schema_ref(
                    session,
                    schema_id=updates["parameter_schema_id"],
                    org_id=principal.organisation_id,
                )
            await enforce_agent_row_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                agent_id=agent_id,
                updates=updates,
            )
            updated = await update_agent(session, agent_id, updates, actor_account_id=principal.account_id)
            if updated is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
            await session.refresh(updated)
            return await _build_agent_response(session, updated, org_id=principal.organisation_id)
    except IntegrityError:
        _log.exception(_CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        raise_lock_timeout_conflict_if(exc, _CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error updating agent (write path)")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None


@router.patch("/{agent_id}", dependencies=[Depends(audited("agent_updated", "agent", principal_dep=get_current_tenant_user))])
@handle_db_errors(_CODE_AGENTS_UPDATE_AGENT_ENDPOINT)
async def update_agent_endpoint(
    agent_id: uuid.UUID,
    req: AgentUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_UPDATE),
) -> AgentResponse:
    agent = await _load_owned_agent_for_update(session, agent_id=agent_id, principal=principal)

    merged_name = req.name if req.name is not None else agent.name
    merged_is_executable = req.is_executable if req.is_executable is not None else agent.is_executable
    merged_description = req.description if req.description is not None else agent.description
    merged_checks = req.checks if req.checks is not None else (agent.checks or [])
    _validate_generic_agent(
        name=merged_name,
        is_executable=merged_is_executable,
        description=merged_description,
        checks=merged_checks,
        library_id=agent.library_id,
    )

    updates = req.model_dump(exclude_unset=True)
    _normalise_schema_updates(updates)
    # FAR-220: validate whichever content fields this PATCH actually sets.
    # Previously persisted values are re-checked only when re-saved (a PATCH of
    # an unrelated field must not retroactively fail because an OLD prompt
    # carried a ref); run-time rendering stays fail-closed regardless.
    if "prompt_template" in updates or "agent_commands" in updates:
        _validate_agent_git_content(
            prompt_template=updates.get("prompt_template"),
            agent_commands=updates.get("agent_commands"),
        )
    return await _write_agent_patch(session, agent_id=agent_id, updates=updates, principal=principal)


def _require_check_result_ids(req: PromptOptimizeRequest) -> None:
    """Reject an optimize request with no check results to learn from."""
    if not req.check_result_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one check_result_id is required",
        )


def _require_owned_agent(agent: Agent | None, principal: TenantPrincipal) -> Agent:
    """Resolve a loaded agent, enforcing the caller's org ownership."""
    if agent is None or agent.organisation_id != principal.organisation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
    return agent


def _resolve_source_template_or_404(agent: Agent, version: str) -> str:
    """Resolve a prompt version label to its template, or 404."""
    source_template = _resolve_prompt_template(agent, version)
    if source_template is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Prompt version {version} not found",
        )
    return source_template


def _flatten_message_content(content: Any) -> str:
    """Flatten a LangChain message's list-or-scalar content to plain text."""
    if isinstance(content, list):
        texts = [p.get("text", "") if isinstance(p, dict) else str(p) for p in content]
        return "".join(texts)
    return str(content)


async def _run_prompt_optimization(
    source_template: str,
    check_results: list[dict[str, Any]] | None,
    check_defs: dict[str, Any] | None,
    llm_call: LLMCallable,
) -> OptimizationResult:
    """Run the optimizer, mapping its failure modes to HTTP responses."""
    try:
        optimizer = PromptOptimizer(llm_call)
        return await optimizer.optimize(source_template, check_results, check_defs)
    except OptimizationFailedError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Prompt optimization failed: LLM call failed after retries",
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error during prompt optimization")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Prompt optimization failed unexpectedly",
        ) from None


@router.post("/{agent_id}/prompts/{version}/optimize")
@handle_db_errors(_CODE_AGENTS_OPTIMIZE_PROMPT)
async def optimize_prompt(
    agent_id: uuid.UUID,
    version: str,
    req: PromptOptimizeRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_UPDATE),
) -> PromptOptimizeResponse:
    _require_check_result_ids(req)
    agent = _require_owned_agent(
        await _run_org_scoped_query(
            session,
            principal,
            lambda: get_agent(session, agent_id),
            code=_CODE_AGENTS_OPTIMIZE_PROMPT,
        ),
        principal,
    )
    source_template = _resolve_source_template_or_404(agent, version)

    check_results, check_defs = await _run_org_scoped_query(
        session,
        principal,
        lambda: get_check_results_with_defs(session, req.check_result_ids, principal.organisation_id),
        code=_CODE_AGENTS_OPTIMIZE_PROMPT,
    )

    if not check_results:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No check results found for the given IDs",
        )

    backend_id = req.model_backend_id or agent.model_backend_id

    mb_result = await _run_org_scoped_query(
        session,
        principal,
        lambda: session.execute(
            select(ModelBackend).where(
                ModelBackend.id == backend_id,
                ModelBackend.organisation_id == principal.organisation_id,
            )
        ),
        code=_CODE_AGENTS_OPTIMIZE_PROMPT,
        with_user_context=True,
    )
    mb = mb_result.scalar_one_or_none()
    if mb is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Model backend not found",
        )

    settings = get_settings()
    secrets_backend = create_secrets_backend(fernet_key=settings.fernet_key, session=session)
    try:
        raw_creds = await secrets_backend.get_secret(str(mb.id))
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to decrypt model backend credentials",
        ) from None

    creds: dict[str, Any] = json.loads(raw_creds)
    from farna.core.model_backend_hub import _build_backend

    backend = _build_backend(mb.provider, mb.model_id, creds, mb.default_params or {})

    async def _llm_call(messages: list[BaseMessage]) -> str:
        reply = await backend.invoke(messages)
        return _flatten_message_content(reply.content)

    result = await _run_prompt_optimization(source_template, check_results, check_defs, _llm_call)

    history = list(agent.prompt_version_history or [])
    next_version = f"v{len(history) + 1}"

    return PromptOptimizeResponse(
        suggested_prompt=result.suggested_prompt,
        rationale=result.rationale,
        analysis=result.analysis,
        version=next_version,
    )


@router.post(
    "/{agent_id}/prompts/{version}/apply",
    dependencies=[Depends(audited("agent_prompt_applied", "agent", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_AGENTS_APPLY_OPTIMIZED_PROMPT)
async def apply_optimized_prompt(
    agent_id: uuid.UUID,
    version: str,
    req: ApplyOptimizedPromptRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_UPDATE),
) -> AgentResponse:
    if version == "current":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Version label 'current' is reserved",
        )
    # The optimized prompt becomes the agent's prompt_template AND a stored
    # prompt version, so the same save-time git-content pin gate applies.
    _validate_agent_git_content(prompt_template=req.suggested_prompt)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            existing_agent = await get_agent(session, agent_id)
            if existing_agent is None or existing_agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_NOT_FOUND)
            await enforce_agent_row_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                agent_id=agent_id,
                updates={"prompt_template": req.suggested_prompt},
            )
            agent = await add_prompt_version(
                session,
                agent_id,
                new_template=req.suggested_prompt,
                notes=req.rationale,
                version_label=version,
                optimized_from=req.optimize_version,
                check_result_ids=req.check_result_ids,
                actor_account_id=principal.account_id,
            )
    except IntegrityError:
        _log.exception(_CODE_AGENTS_APPLY_OPTIMIZED_PROMPT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_APPLY_OPTIMIZED_PROMPT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        # FAR-1825: ``add_prompt_version`` bounds the agent-row lock, so 55P03
        # is reachable here — a busy row is a 409 conflict, not the 503 below.
        raise_session_contract_error(exc, _CODE_AGENTS_APPLY_OPTIMIZED_PROMPT)
        raise_lock_timeout_conflict_if(exc, _CODE_AGENTS_APPLY_OPTIMIZED_PROMPT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error applying optimized prompt")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
    return AgentResponse.model_validate(agent)


@router.get("/{agent_id}/prompts")
@handle_db_errors("agents.list_prompt_versions")
async def list_prompt_versions(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_LIST),
) -> list[PromptVersionListEntry]:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
    except ProgrammingError:
        _log.exception("agents.list_prompt_versions")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.list_prompt_versions")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error listing prompt versions")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None or agent.organisation_id != principal.organisation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)

    history = list(agent.prompt_version_history or [])
    return [
        PromptVersionListEntry(
            version=e["version"],
            created_at=e["created_at"],
            notes=e.get("notes", ""),
            optimized_from=e.get("optimized_from"),
            check_result_ids=e.get("check_result_ids", []),
        )
        for e in reversed(history)
    ]


@router.get("/{agent_id}/prompts/{version}")
@handle_db_errors("agents.get_prompt_version_endpoint")
async def get_prompt_version_endpoint(
    agent_id: uuid.UUID,
    version: str,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_LIST),
) -> PromptVersionDetail:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            if agent is None or agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
            entry = await get_prompt_version(session, agent_id, version)
    except ProgrammingError:
        _log.exception("agents.get_prompt_version_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.get_prompt_version_endpoint")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error getting prompt version")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Version not found")
    return PromptVersionDetail(
        version=entry["version"],
        template=entry.get("template", ""),
        created_at=entry.get("created_at", ""),
        notes=entry.get("notes", ""),
        optimized_from=entry.get("optimized_from"),
        check_result_ids=entry.get("check_result_ids", []),
    )


@router.put(
    "/{agent_id}/prompts/rollback/{version}",
    dependencies=[Depends(audited("agent_prompt_rolled_back", "agent", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_AGENTS_ROLLBACK_PROMPT)
async def rollback_prompt(
    agent_id: uuid.UUID,
    version: str,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_UPDATE),
) -> PromptRollbackResponse:
    from farna.core.pipeline_engine.git_content import GitContentRefError

    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            existing_agent = await get_agent(session, agent_id)
            if existing_agent is None or existing_agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_NOT_FOUND)
            target_template = next(
                (entry.get("template") for entry in (existing_agent.prompt_version_history or []) if isinstance(entry, Mapping) and entry.get("version") == version),
                None,
            )
            if target_template:
                await enforce_agent_row_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    agent_id=agent_id,
                    updates={"prompt_template": target_template},
                )
            if version == "current":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Version label 'current' is reserved",
                )
            agent = await rollback_prompt_version(session, agent_id, version, actor_account_id=principal.account_id)
    except IntegrityError:
        _log.exception(_CODE_AGENTS_ROLLBACK_PROMPT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_ROLLBACK_PROMPT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except GitContentRefError as exc:
        # FAR-220: the restored template carried an unpinned git content ref;
        # the CRUD gate failed closed before any mutation. Surface 422 instead
        # of the generic-handler 500 (same mapping as the Agent save paths).
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    except SQLAlchemyError as exc:
        # FAR-1825: ``rollback_prompt_version`` bounds the agent-row lock, so
        # 55P03 is reachable here — a busy row is a 409 conflict, not the 503
        # below.
        raise_session_contract_error(exc, _CODE_AGENTS_ROLLBACK_PROMPT)
        raise_lock_timeout_conflict_if(exc, _CODE_AGENTS_ROLLBACK_PROMPT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error rolling back prompt")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent or version not found",
        )
    return PromptRollbackResponse(
        agent=AgentResponse.model_validate(agent),
        message=f"Rolled back to {version}",
    )


@router.post("/{agent_id}/prompts/diff")
@handle_db_errors("agents.diff_prompt_versions")
async def diff_prompt_versions(
    agent_id: uuid.UUID,
    req: PromptDiffRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_LIST),
) -> PromptDiffResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
    except ProgrammingError:
        _log.exception("agents.diff_prompt_versions")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.diff_prompt_versions")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error diffing prompt versions")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if agent is None or agent.organisation_id != principal.organisation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)

    template_a = _resolve_prompt_template(agent, req.version_a)
    template_b = _resolve_prompt_template(agent, req.version_b)

    if template_a is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Version {req.version_a} not found",
        )
    if template_b is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Version {req.version_b} not found",
        )

    lines_a = template_a.splitlines(keepends=True)
    lines_b = template_b.splitlines(keepends=True)

    diff_lines = [
        DiffLine(
            type=kind,
            content=content,
            line_number_a=line_a,
            line_number_b=line_b,
        )
        for kind, content, line_a, line_b in iter_line_diffs(lines_a, lines_b)
    ]

    return PromptDiffResponse(version_a=req.version_a, version_b=req.version_b, lines=diff_lines)


@router.delete(
    "/{agent_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("agent_deleted", "agent", principal_dep=get_current_tenant_user, fail_closed=True))],
)
@handle_db_errors(_CODE_AGENTS_DELETE_AGENT_ENDPOINT)
async def delete_agent_endpoint(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("agent.delete"),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            existing_agent = await get_agent(session, agent_id)
            if existing_agent is None or existing_agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_NOT_FOUND)
            deleted = await delete_agent(session, agent_id)
    except IntegrityError:
        _log.exception(_CODE_AGENTS_DELETE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_AGENTS_DELETE_AGENT_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_AGENTS_DELETE_AGENT_ENDPOINT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error deleting agent")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)


# ---------------------------------------------------------------------------
# Per-agent Model Backend runner bindings (FAR-592 / D6)
# ---------------------------------------------------------------------------


class BindingSpec(BaseModel):
    model_backend_id: uuid.UUID
    target_env_var: str = Field(min_length=1)
    source_field: str = Field(min_length=1)


class BindingsReplaceRequest(BaseModel):
    """Wholesale replacement set for the agent's runner bindings."""

    bindings: list[BindingSpec]


class AgentBindingResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    agent_id: uuid.UUID
    model_backend_id: uuid.UUID
    target_env_var: str
    source_field: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AgentBindingListResponse(BaseModel):
    items: list[AgentBindingResponse]


@router.get("/{agent_id}/bindings")
@handle_db_errors("agents.list_bindings_endpoint")
async def list_bindings_endpoint(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_AGENT_LIST),
) -> AgentBindingListResponse:
    """List the agent's runner bindings (agent.list permission)."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            if agent is None or agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
            bindings = await list_bindings_for_agent(session, agent_id, org_id=principal.organisation_id)
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.list_bindings_endpoint")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error listing agent bindings")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    return AgentBindingListResponse(items=[AgentBindingResponse.model_validate(b) for b in bindings])


@router.put(
    "/{agent_id}/bindings",
    dependencies=[Depends(audited("agent_bindings_replaced", "agent", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_AGENTS_REPLACE_BINDINGS_ENDPOINT)
async def replace_bindings_endpoint(
    agent_id: uuid.UUID,
    req: BindingsReplaceRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_MODEL_BACKEND_BINDING_MANAGE),
) -> AgentBindingListResponse:
    """Replace the agent's runner bindings (elevated, audit-logged).

    Validates every ``target_env_var`` (valid / not reserved / unique per
    agent) and ``source_field`` (against the referenced backend's known
    credential fields) at SAVE time; the referenced backend must be visible to
    the org. VALUES ARE NEVER LOGGED.
    """
    from farna.db.runner_binding_constraints import BindingValidationError

    specs = [
        {
            "_backend_id": spec.model_backend_id,
            "_account_id": principal.account_id,
            "target_env_var": spec.target_env_var,
            "source_field": spec.source_field,
        }
        for spec in req.bindings
    ]
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            if agent is None or agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
            # Audit diff carries env-var NAMES only — never values (values are
            # not stored on the binding row at all; the credential stays
            # encrypted in the referenced backend).
            before_rows = await list_bindings_for_agent(session, agent_id, org_id=principal.organisation_id)
            before_targets = {row.target_env_var for row in before_rows}
            after_targets = {spec["target_env_var"] for spec in specs}
            created = await replace_agent_bindings(
                session,
                org_id=principal.organisation_id,
                agent_id=agent_id,
                bindings_specs=specs,
            )
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="agent_runner_binding.updated",
                actor_user_id=principal.account_id,
                resource_type="agent",
                resource_id=agent_id,
                payload_json={
                    "binding_count_before": len(before_targets),
                    "binding_count_after": len(after_targets),
                    "added": sorted(after_targets - before_targets),
                    "removed": sorted(before_targets - after_targets),
                    "operation": "replace",
                },
            )
    except IntegrityError:
        _log.exception(_CODE_AGENTS_REPLACE_BINDINGS_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=MSG_RESOURCE_ALREADY_EXISTS,
        ) from None
    except BindingValidationError as exc:
        _log.warning("agents.replace_bindings_endpoint: invalid binding pair", extra={"error": str(exc)})
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid binding: reserved or malformed target_env_var, or unknown source_field",
        ) from None
    except SQLAlchemyError as exc:
        # FAR-1825: ``replace_agent_bindings`` bounds the agent-row lock, so
        # 55P03 is reachable here — a busy row is a 409 conflict, not the 503
        # below.
        raise_session_contract_error(exc, _CODE_AGENTS_REPLACE_BINDINGS_ENDPOINT)
        raise_lock_timeout_conflict_if(exc, _CODE_AGENTS_REPLACE_BINDINGS_ENDPOINT)
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error replacing agent bindings")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
    return AgentBindingListResponse(items=[AgentBindingResponse.model_validate(b) for b in created])


@router.delete(
    "/{agent_id}/bindings/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("agent_binding_deleted", "agent_binding", principal_dep=get_current_tenant_user, fail_closed=True))],
)
@handle_db_errors("agents.delete_binding_endpoint")
async def delete_binding_endpoint(
    agent_id: uuid.UUID,
    binding_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_CODE_MODEL_BACKEND_BINDING_MANAGE),
) -> None:
    """Delete one of the agent's binding rows (elevated, audit-logged).

    The delete is SCOPED to the agent (a binding from a different agent under
    the same org is a 404, never a cross-agent delete), and the audit event is
    appended ONLY for a committed delete — inside the transaction, BEFORE any
    404 raise — so a nonexistent or foreign binding can never leave a phantom
    audit trail.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            agent = await get_agent(session, agent_id)
            if agent is None or agent.organisation_id != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_AGENT_NOT_FOUND)
            deleted = await delete_binding(session, binding_id=binding_id, agent_id=agent_id)
            if not deleted:
                # Raised inside the transaction: RLS-scoped miss -> rollback
                # and NO audit row (the delete never happened).
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_BINDING_NOT_FOUND)
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                event_type="agent_runner_binding.deleted",
                actor_user_id=principal.account_id,
                resource_type="agent",
                resource_id=agent_id,
                payload_json={"binding_id": str(binding_id), "operation": "delete"},
            )
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "agents.delete_binding_endpoint")
        _log.exception(_MSG_DATABASE_OPERATION_FAILED)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_MSG_DATABASE_OPERATION_FAILED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        _log.exception("Unexpected error deleting agent binding")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=_MSG_UNEXPECTED_ERROR_OCCURRED_PLEASE,
        ) from None
