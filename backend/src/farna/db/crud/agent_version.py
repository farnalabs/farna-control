"""Frozen inline agent-version artefacts and legacy dual-write helpers.

The canonicalisation in this module is the frozen backfill/resolver seam for
``inline_llm`` agents: every frozen field an inline snapshot overlays is copied
into a published ``agent_versions`` row and digested canonically. The data
migration ``0401_farna_agent_backfill`` carries a self-contained copy of the
same canonicalisation (migrations never import application modules); a test
pins the two implementations to identical output.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_errors import AgentNotFoundError
from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.agent import Agent
from farna.db.models.agent_version import (
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
)
from farna.db.soft_delete import include_soft_deleted

INLINE_AGENT_KIND = "inline_llm"
RESOLVED_MODEL_SCHEMA_VERSION = 1
RUNNER_BUNDLE_SCHEMA_VERSION = 1
FROZEN_BACKFILL_SCHEMA = "farna-agent-resolved-v1"
FARNA_AGENTS_FLAG = "farna_agents"
SLUG_MAX_LENGTH = 255
DEFAULT_AGENT_SLUG = "agent"
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_PURGE_SETTING_SQL = text("SELECT set_config('app.agent_versions_purge', :value, true)")

FROZEN_CONTENT_FIELDS: tuple[str, ...] = (
    "prompt_template",
    "model_backend_id",
    "agent_commands",
    "token_budget",
    "parameter_schema_id",
    "input_schema_id",
    "input_schema_version",
    "output_schema_id",
    "output_schema_version",
    "schema_profile",
    "required_environment_capabilities",
)


@dataclass(frozen=True)
class InlineVersionArtifacts:
    """The canonical resolved model and runner-bundle projection for one version."""

    resolved_json: dict[str, Any]
    resolved_digest: str
    bundle_text: str
    bundle_digest: str


class InlineVersionContent(NamedTuple):
    """The frozen inline content fields copied onto a published version."""

    prompt_template: str
    model_backend_id: uuid.UUID | str | None = None
    agent_commands: list[str] | None = None
    token_budget: int | None = None
    parameter_schema_id: uuid.UUID | str | None = None
    input_schema_id: uuid.UUID | str | None = None
    input_schema_version: str | None = None
    output_schema_id: uuid.UUID | str | None = None
    output_schema_version: str | None = None
    schema_profile: str | None = None
    required_environment_capabilities: list[str] | None = None


def slugify_agent_name(name: str) -> str:
    """Return a deterministic lowercase slug base for an agent name."""
    slug = _SLUG_NON_ALNUM_RE.sub("-", name.lower()).strip("-")
    slug = slug[:SLUG_MAX_LENGTH].strip("-")
    return slug or DEFAULT_AGENT_SLUG


def collision_safe_slug(base: str, taken: set[str]) -> str:
    """Return a slug unique against ``taken``, appending ``-2``, ``-3``, ... on collision."""
    candidate_base = base or DEFAULT_AGENT_SLUG
    if candidate_base not in taken:
        return candidate_base
    suffix_number = 2
    while True:
        suffix = f"-{suffix_number}"
        prefix = candidate_base[: SLUG_MAX_LENGTH - len(suffix)].rstrip("-")
        candidate = f"{prefix}{suffix}"
        if candidate not in taken:
            return candidate
        suffix_number += 1


def canonical_json_text(payload: Any) -> str:
    """Canonical UTF-8 JSON text: sorted keys, compact separators, no escaping of non-ASCII."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    """Lowercase hex SHA-256 digest of the UTF-8 bytes of ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _uuid_str(value: uuid.UUID | str | None) -> str | None:
    if value is None:
        return None
    return str(value)


def _normalised_schema_pair(
    schema_id: uuid.UUID | str | None,
    schema_version: str | None,
) -> tuple[uuid.UUID | str | None, str | None]:
    if schema_id is None or schema_version is None:
        return None, None
    return schema_id, schema_version


def build_inline_version_artifacts(
    *,
    agent_id: uuid.UUID | str,
    version_id: uuid.UUID | str,
    organisation_id: uuid.UUID | str,
    version_no: int,
    source: str,
    content: InlineVersionContent,
) -> InlineVersionArtifacts:
    """Build the frozen canonical resolved model and runner bundle for an inline version."""
    capabilities = list(content.required_environment_capabilities or [])
    commands = list(content.agent_commands) if content.agent_commands is not None else None
    input_schema_id, input_schema_version = _normalised_schema_pair(content.input_schema_id, content.input_schema_version)
    output_schema_id, output_schema_version = _normalised_schema_pair(content.output_schema_id, content.output_schema_version)
    resolved = {
        "schema_version": RESOLVED_MODEL_SCHEMA_VERSION,
        "kind": INLINE_AGENT_KIND,
        "agent_id": str(agent_id),
        "organisation_id": str(organisation_id),
        "parent_version_id": None,
        "harness": None,
        "model_class": None,
        "model_backend_id": _uuid_str(content.model_backend_id),
        "prompt_template": content.prompt_template,
        "agent_commands": commands,
        "token_budget": content.token_budget,
        "parameter_schema_id": _uuid_str(content.parameter_schema_id),
        "input_schema_id": _uuid_str(input_schema_id),
        "input_schema_version": input_schema_version,
        "output_schema_id": _uuid_str(output_schema_id),
        "output_schema_version": output_schema_version,
        "schema_profile": content.schema_profile,
        "required_environment_capabilities": capabilities,
        "permissions": {},
        "role_snippets": [],
        "guidance_snippets": [],
        "files": [],
        "mcp_servers": [],
        "secret_refs": [],
        "provenance": {
            "source": source,
            "frozen_backfill_schema": FROZEN_BACKFILL_SCHEMA,
        },
    }
    bundle = {
        "schemaVersion": RUNNER_BUNDLE_SCHEMA_VERSION,
        "agentId": str(agent_id),
        "agentVersionId": str(version_id),
        "organisationId": str(organisation_id),
        "versionNo": version_no,
        "kind": INLINE_AGENT_KIND,
        "harness": None,
        "modelClass": None,
        "modelBackendId": _uuid_str(content.model_backend_id),
        "promptTemplate": content.prompt_template,
        "agentCommands": commands,
        "tokenBudget": content.token_budget,
        "parameterSchemaId": _uuid_str(content.parameter_schema_id),
        "inputSchemaId": _uuid_str(input_schema_id),
        "inputSchemaVersion": input_schema_version,
        "outputSchemaId": _uuid_str(output_schema_id),
        "outputSchemaVersion": output_schema_version,
        "schemaProfile": content.schema_profile,
        "requiredEnvironmentCapabilities": capabilities,
        "permissions": {},
        "files": [],
        "mcpServers": [],
    }
    resolved_text = canonical_json_text(resolved)
    bundle_text = canonical_json_text(bundle)
    return InlineVersionArtifacts(
        resolved_json=resolved,
        resolved_digest=sha256_hex(resolved_text),
        bundle_text=bundle_text,
        bundle_digest=sha256_hex(bundle_text),
    )


def build_inline_version_artifacts_for_agent(
    agent: Agent,
    *,
    version_id: uuid.UUID,
    version_no: int,
    source: str,
) -> InlineVersionArtifacts:
    """Build the frozen artifacts for ``agent``'s current inline field values."""
    content = InlineVersionContent(
        prompt_template=agent.prompt_template,
        model_backend_id=agent.model_backend_id,
        agent_commands=agent.agent_commands,
        token_budget=agent.token_budget,
        parameter_schema_id=agent.parameter_schema_id,
        input_schema_id=agent.input_schema_id,
        input_schema_version=agent.input_schema_version,
        output_schema_id=agent.output_schema_id,
        output_schema_version=agent.output_schema_version,
        schema_profile=agent.schema_profile,
        required_environment_capabilities=agent.required_environment_capabilities,
    )
    return build_inline_version_artifacts(
        agent_id=agent.id,
        version_id=version_id,
        organisation_id=agent.organisation_id,
        version_no=version_no,
        source=source,
        content=content,
    )


async def collect_taken_slugs(session: AsyncSession, *, org_id: uuid.UUID) -> set[str]:
    """Return every slug already assigned to any agent (soft-deleted included) in the org."""
    result = await session.execute(
        include_soft_deleted(
            select(Agent.slug).where(
                Agent.organisation_id == org_id,
                Agent.slug.is_not(None),
            )
        )
    )
    return {str(slug) for slug in result.scalars().all()}


async def generate_unique_agent_slug(session: AsyncSession, *, org_id: uuid.UUID, name: str) -> str:
    """Generate a collision-safe slug for a new agent in ``org_id``."""
    taken = await collect_taken_slugs(session, org_id=org_id)
    return collision_safe_slug(slugify_agent_name(name), taken)


async def _next_version_no(session: AsyncSession, *, agent_id: uuid.UUID, org_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.coalesce(func.max(AgentVersion.version_no), 0)).where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.agent_id == agent_id,
        )
    )
    return int(result.scalar_one()) + 1


def _construct_published_version(
    agent: Agent,
    *,
    version_id: uuid.UUID,
    version_no: int,
    source: str,
    actor_account_id: uuid.UUID | None = None,
) -> AgentVersion:
    artifacts = build_inline_version_artifacts_for_agent(agent, version_id=version_id, version_no=version_no, source=source)
    actor = actor_account_id or agent.account_id
    input_schema_id, input_schema_version = _normalised_schema_pair(agent.input_schema_id, agent.input_schema_version)
    output_schema_id, output_schema_version = _normalised_schema_pair(agent.output_schema_id, agent.output_schema_version)
    return AgentVersion(
        id=version_id,
        organisation_id=agent.organisation_id,
        agent_id=agent.id,
        version_no=version_no,
        status="published",
        kind=INLINE_AGENT_KIND,
        parent_version_id=None,
        harness=None,
        model_class=None,
        model_backend_id=agent.model_backend_id,
        prompt_template=agent.prompt_template,
        agent_commands=agent.agent_commands,
        token_budget=agent.token_budget,
        parameter_schema_id=agent.parameter_schema_id,
        input_schema_id=input_schema_id,
        input_schema_version=input_schema_version,
        output_schema_id=output_schema_id,
        output_schema_version=output_schema_version,
        schema_profile=agent.schema_profile,
        required_environment_capabilities=list(agent.required_environment_capabilities or []),
        permissions_json={},
        resolved_json=artifacts.resolved_json,
        resolved_digest=artifacts.resolved_digest,
        bundle_text=artifacts.bundle_text,
        bundle_digest=artifacts.bundle_digest,
        source=source,
        created_by=actor,
        published_by=actor,
        published_at=datetime.now(UTC),
    )


async def create_initial_published_version(session: AsyncSession, agent: Agent, *, source: str = "authored") -> AgentVersion:
    """Create a published v1 for an agent that has no version row yet."""
    version_id = uuid.uuid4()
    version = _construct_published_version(agent, version_id=version_id, version_no=1, source=source)
    session.add(version)
    await session.flush()
    agent.current_version_id = version_id
    await session.flush()
    await session.refresh(agent)
    return version


async def append_published_version(
    session: AsyncSession,
    agent: Agent,
    *,
    source: str = "authored",
    actor_account_id: uuid.UUID | None = None,
) -> AgentVersion:
    """Append the next published version for ``agent`` and move ``current_version_id``.

    ``created_by``/``published_by`` record ``actor_account_id`` when an
    authenticated actor is supplied, falling back to the agent's account for
    system/background writes.
    """
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    with session.no_autoflush:
        await set_mutation_row_lock_timeout(session)
    await session.flush()
    locked = await session.execute(select(Agent).where(Agent.id == agent.id, Agent.organisation_id == agent.organisation_id).with_for_update().execution_options(populate_existing=True))
    current_agent = locked.scalar_one_or_none()
    if current_agent is None:
        raise ValueError(f"Agent {agent.id} not found for organisation {agent.organisation_id}")
    version_no = await _next_version_no(session, agent_id=current_agent.id, org_id=current_agent.organisation_id)
    version_id = uuid.uuid4()
    version = _construct_published_version(
        current_agent,
        version_id=version_id,
        version_no=version_no,
        source=source,
        actor_account_id=actor_account_id,
    )
    session.add(version)
    await session.flush()
    current_agent.current_version_id = version_id
    await session.flush()
    await session.refresh(current_agent)
    agent.current_version_id = version_id
    return version


async def purge_agent_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_ids: Sequence[uuid.UUID] | None = None,
) -> int:
    """Delete agent versions for an organisation (or selected agents) under purge mode.

    Clears ``agents.current_version_id`` and child ``parent_version_id`` links
    first, then deletes the version rows while the purge-aware trigger accepts
    the DELETE. The transaction-local purge setting is always reset.
    """
    await session.execute(_PURGE_SETTING_SQL, {"value": "on"})
    agent_filters: list[Any] = [Agent.organisation_id == org_id]
    version_filters: list[Any] = [AgentVersion.organisation_id == org_id]
    if agent_ids is not None:
        ids = list(agent_ids)
        agent_filters.append(Agent.id.in_(ids))
        version_filters.append(AgentVersion.agent_id.in_(ids))
    target_ids = select(AgentVersion.id).where(*version_filters)
    await session.execute(update(Agent).where(*agent_filters).values(current_version_id=None))
    await session.execute(
        update(AgentVersion)
        .where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.parent_version_id.in_(target_ids),
        )
        .values(parent_version_id=None)
    )
    await session.execute(update(AgentVersion).where(*version_filters).values(parent_version_id=None))
    result = await session.execute(delete(AgentVersion).where(*version_filters))
    deleted = int(getattr(result, "rowcount", 0) or 0)
    await session.execute(_PURGE_SETTING_SQL, {"value": "off"})
    return deleted


async def purge_org_agent_data(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Purge the org's agent versions and agent rows before an organisation delete."""
    deleted_versions = await purge_agent_versions(session, org_id=org_id)
    await session.execute(delete(Agent).where(Agent.organisation_id == org_id))
    return deleted_versions


async def purge_org_snippet_data(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Purge the org's snippets and immutable snippet versions before org delete."""
    from farna.db.models.snippet import Snippet, SnippetFolder, SnippetTag, SnippetVersion, Tag

    await session.execute(_PURGE_SETTING_SQL, {"value": "on"})
    versions_result = await session.execute(delete(SnippetVersion).where(SnippetVersion.organisation_id == org_id))
    await session.execute(delete(SnippetTag).where(SnippetTag.organisation_id == org_id))
    await session.execute(delete(Snippet).where(Snippet.organisation_id == org_id))
    await session.execute(update(SnippetFolder).where(SnippetFolder.organisation_id == org_id, SnippetFolder.parent_id.is_not(None)).values(parent_id=None))
    await session.execute(delete(SnippetFolder).where(SnippetFolder.organisation_id == org_id))
    await session.execute(delete(Tag).where(Tag.organisation_id == org_id))
    deleted = int(getattr(versions_result, "rowcount", 0) or 0)
    await session.execute(_PURGE_SETTING_SQL, {"value": "off"})
    return deleted


@dataclass
class AgentVersionChildren:
    """Child rows belonging to one agent version."""

    snippets: list[AgentVersionSnippet]
    files: list[AgentVersionFile]
    mcp_servers: list[AgentVersionMcpServer]
    secret_refs: list[AgentVersionSecretRef]


async def get_agent(session: AsyncSession, agent_id: uuid.UUID, *, org_id: uuid.UUID) -> Agent | None:
    """Return an agent identity owned by the organisation."""
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.organisation_id == org_id))
    return result.scalar_one_or_none()


async def require_agent(session: AsyncSession, agent_id: uuid.UUID, org_id: uuid.UUID) -> Agent:
    """Return the organisation-owned agent or raise the shared not-found error."""
    agent = await get_agent(session, agent_id, org_id=org_id)
    if agent is None:
        raise AgentNotFoundError("Agent not found")
    return agent


async def lock_agent(session: AsyncSession, agent_id: uuid.UUID, *, org_id: uuid.UUID) -> Agent | None:
    """Lock an agent identity row for version allocation and publication."""
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.organisation_id == org_id).with_for_update())
    return result.scalar_one_or_none()


async def get_agent_version(session: AsyncSession, version_id: uuid.UUID, *, org_id: uuid.UUID) -> AgentVersion | None:
    """Return an agent version owned by the organisation."""
    result = await session.execute(select(AgentVersion).where(AgentVersion.id == version_id, AgentVersion.organisation_id == org_id))
    return result.scalar_one_or_none()


async def lock_agent_version(
    session: AsyncSession,
    version_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
) -> AgentVersion | None:
    """Lock one agent version row for a draft edit or publication."""
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(select(AgentVersion).where(AgentVersion.id == version_id, AgentVersion.organisation_id == org_id).with_for_update())
    return result.scalar_one_or_none()


async def next_version_no(session: AsyncSession, *, org_id: uuid.UUID, agent_id: uuid.UUID) -> int:
    """Return the next monotonic version number for an agent."""
    latest = (
        await session.execute(
            select(func.max(AgentVersion.version_no)).where(
                AgentVersion.agent_id == agent_id,
                AgentVersion.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    return int(latest or 0) + 1


async def create_agent_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_no: int,
    fields: dict[str, Any],
) -> AgentVersion:
    """Insert a draft agent version row."""
    version = AgentVersion(
        organisation_id=org_id,
        agent_id=agent_id,
        version_no=version_no,
        status="draft",
        **fields,
    )
    session.add(version)
    await session.flush()
    return version


def update_agent_version_fields(version: AgentVersion, updates: dict[str, Any]) -> AgentVersion:
    """Apply scalar field updates to an agent version row."""
    apply_updates(version, updates)
    return version


async def list_agent_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[AgentVersion]:
    """List one agent's versions newest first with optional status filter."""
    stmt = select(AgentVersion).where(
        AgentVersion.agent_id == agent_id,
        AgentVersion.organisation_id == org_id,
    )
    if status is not None:
        stmt = stmt.where(AgentVersion.status == status)
    paginator = CursorPaginator(sort_field="created_at", sort_dir="desc")
    page = await paginator.paginate(
        session,
        stmt,
        cursor=cursor,
        limit=limit,
        model=AgentVersion,
        compute_total=True,
    )
    return PageResult(
        items=list(page.items),
        total=page.total or 0,
        page=1,
        page_size=limit,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


async def children_for_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_ids: list[uuid.UUID],
) -> dict[uuid.UUID, AgentVersionChildren]:
    """Load child rows for a set of agent versions grouped by version id."""
    grouped: dict[uuid.UUID, AgentVersionChildren] = {version_id: AgentVersionChildren(snippets=[], files=[], mcp_servers=[], secret_refs=[]) for version_id in version_ids}
    if not version_ids:
        return grouped
    snippet_rows = (
        await session.execute(
            select(AgentVersionSnippet)
            .where(
                AgentVersionSnippet.organisation_id == org_id,
                AgentVersionSnippet.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionSnippet.agent_version_id, AgentVersionSnippet.ordinal, AgentVersionSnippet.id)
        )
    ).scalars()
    for snippet_row in snippet_rows:
        grouped.setdefault(snippet_row.agent_version_id, AgentVersionChildren([], [], [], [])).snippets.append(snippet_row)
    file_rows = (
        await session.execute(
            select(AgentVersionFile)
            .where(
                AgentVersionFile.organisation_id == org_id,
                AgentVersionFile.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionFile.agent_version_id, AgentVersionFile.path)
        )
    ).scalars()
    for file_row in file_rows:
        grouped.setdefault(file_row.agent_version_id, AgentVersionChildren([], [], [], [])).files.append(file_row)
    mcp_rows = (
        await session.execute(
            select(AgentVersionMcpServer)
            .where(
                AgentVersionMcpServer.organisation_id == org_id,
                AgentVersionMcpServer.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionMcpServer.agent_version_id, AgentVersionMcpServer.mcp_server_id)
        )
    ).scalars()
    for mcp_row in mcp_rows:
        grouped.setdefault(mcp_row.agent_version_id, AgentVersionChildren([], [], [], [])).mcp_servers.append(mcp_row)
    secret_rows = (
        await session.execute(
            select(AgentVersionSecretRef)
            .where(
                AgentVersionSecretRef.organisation_id == org_id,
                AgentVersionSecretRef.agent_version_id.in_(version_ids),
            )
            .order_by(AgentVersionSecretRef.agent_version_id, AgentVersionSecretRef.env_var)
        )
    ).scalars()
    for secret_row in secret_rows:
        grouped.setdefault(secret_row.agent_version_id, AgentVersionChildren([], [], [], [])).secret_refs.append(secret_row)
    return grouped


async def children_for_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
) -> AgentVersionChildren:
    """Load child rows for one agent version."""
    grouped = await children_for_versions(session, org_id=org_id, version_ids=[version_id])
    return grouped.get(version_id, AgentVersionChildren([], [], [], []))


async def replace_agent_version_children(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
    snippets: list[dict[str, Any]] | None = None,
    files: list[dict[str, Any]] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    secret_refs: list[dict[str, Any]] | None = None,
) -> None:
    """Replace selected child-row collections of a draft agent version."""
    if snippets is not None:
        await session.execute(
            delete(AgentVersionSnippet).where(
                AgentVersionSnippet.organisation_id == org_id,
                AgentVersionSnippet.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in snippets:
            session.add(AgentVersionSnippet(organisation_id=org_id, agent_version_id=version_id, **row))
    if files is not None:
        await session.execute(
            delete(AgentVersionFile).where(
                AgentVersionFile.organisation_id == org_id,
                AgentVersionFile.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in files:
            session.add(AgentVersionFile(organisation_id=org_id, agent_version_id=version_id, **row))
    if mcp_servers is not None:
        await session.execute(
            delete(AgentVersionMcpServer).where(
                AgentVersionMcpServer.organisation_id == org_id,
                AgentVersionMcpServer.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in mcp_servers:
            session.add(AgentVersionMcpServer(organisation_id=org_id, agent_version_id=version_id, **row))
    if secret_refs is not None:
        await session.execute(
            delete(AgentVersionSecretRef).where(
                AgentVersionSecretRef.organisation_id == org_id,
                AgentVersionSecretRef.agent_version_id == version_id,
            )
        )
        await session.flush()
        for row in secret_refs:
            session.add(AgentVersionSecretRef(organisation_id=org_id, agent_version_id=version_id, **row))
    await session.flush()


async def version_is_parent_of_another(session: AsyncSession, *, org_id: uuid.UUID, version_id: uuid.UUID) -> bool:
    """Return whether another agent version extends this version."""
    result = await session.execute(
        select(AgentVersion.id)
        .where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.parent_version_id == version_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def latest_published_version_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    exclude_id: uuid.UUID,
) -> uuid.UUID | None:
    """Return the highest-numbered published version for an agent other than one excluded version."""
    result = await session.execute(
        select(AgentVersion.id)
        .where(
            AgentVersion.organisation_id == org_id,
            AgentVersion.agent_id == agent_id,
            AgentVersion.status == "published",
            AgentVersion.id != exclude_id,
        )
        .order_by(AgentVersion.version_no.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def load_agent_versions(
    session: AsyncSession,
    org_id: uuid.UUID | None,
    version_ids: set[uuid.UUID],
) -> dict[uuid.UUID, AgentVersion]:
    """Load exact agent versions keyed by id (never a latest lookup)."""
    if not version_ids:
        return {}
    stmt = select(AgentVersion).where(AgentVersion.id.in_(list(version_ids)))
    if org_id is not None:
        stmt = stmt.where(AgentVersion.organisation_id == org_id)
    rows = (await session.execute(stmt)).scalars().all()
    return {row.id: row for row in rows if getattr(row, "id", None) is not None}


async def agent_names_by_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    agent_ids: set[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Resolve agent ids to names within one organisation."""
    if not agent_ids:
        return {}
    rows = (
        await session.execute(
            select(Agent.id, Agent.name).where(
                Agent.organisation_id == org_id,
                Agent.id.in_(agent_ids),
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}
