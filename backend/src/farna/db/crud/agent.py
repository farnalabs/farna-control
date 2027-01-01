"""Org-scoped CRUD for Agent.

All functions require RLS org context to be set by the caller.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, TypedDict, Unpack

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.agent_runner_binding import delete_all_bindings_for_agent
from farna.db.crud.agent_version import (
    FROZEN_CONTENT_FIELDS,
    append_published_version,
    create_initial_published_version,
    generate_unique_agent_slug,
)
from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.models.agent import Agent
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.soft_delete import include_soft_deleted
from farna.util.uuid import coerce_uuid

_log = logging.getLogger(__name__)


class CreateAgentOptions(TypedDict, total=False):
    """Keyword-only options accepted by :func:`create_agent` (python:S107).

    Grouped behind ``**options: Unpack[CreateAgentOptions]`` so the function
    stays inside the S107 parameter budget without changing a single caller:
    every option keeps its exact name, type and default, and mypy still
    type-checks each keyword at the call site. ``total=False`` models the
    defaults; the body applies them via ``options.get(name, default)``.
    """

    is_executable: bool
    input_schema_id: uuid.UUID | None
    input_schema_version: str
    output_schema_id: uuid.UUID | None
    output_schema_version: str
    model_backend_id: uuid.UUID | None
    description: str | None
    connector_type_refs: list[dict[str, Any]] | None
    checks: list[dict[str, Any]] | None
    retry_policy: dict[str, Any] | None
    token_budget: int | None
    max_input_length: int | None
    library_id: uuid.UUID | None
    template_id: str | None
    agent_commands: list[str] | None
    prompt_always_visible: bool
    required_environment_capabilities: list[str] | None
    schema_profile: str | None
    parameter_schema_id: uuid.UUID | None
    catalogue_source: dict[str, Any] | None
    kind: str


_SLUG_ALLOCATION_ATTEMPTS = 5


def _is_agent_slug_conflict(exc: IntegrityError) -> bool:
    """Whether an IntegrityError is the live agent slug uniqueness conflict."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    if getattr(diag, "constraint_name", None) == "uq_agents_org_slug_live":
        return True
    message = str(exc)
    return "uq_agents_org_slug_live" in message or "agents.organisation_id, agents.slug" in message


async def create_agent(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    account_id: uuid.UUID,
    prompt_template: str,
    **options: Unpack[CreateAgentOptions],
) -> Agent:
    """Create an agent; optional metadata rides on :class:`CreateAgentOptions`."""
    is_executable = options.get("is_executable", True)
    input_schema_id = options.get("input_schema_id")
    input_schema_version = options.get("input_schema_version", "latest")
    output_schema_id = options.get("output_schema_id")
    output_schema_version = options.get("output_schema_version", "latest")
    model_backend_id = options.get("model_backend_id")
    description = options.get("description")
    connector_type_refs = options.get("connector_type_refs")
    checks = options.get("checks")
    retry_policy = options.get("retry_policy")
    token_budget = options.get("token_budget")
    max_input_length = options.get("max_input_length")
    library_id = options.get("library_id")
    template_id = options.get("template_id")
    agent_commands = options.get("agent_commands")
    prompt_always_visible = options.get("prompt_always_visible", False)
    required_environment_capabilities = options.get("required_environment_capabilities")
    schema_profile = options.get("schema_profile")
    parameter_schema_id = options.get("parameter_schema_id")
    catalogue_source = options.get("catalogue_source")
    kind = options.get("kind", "inline_llm")
    unknown_options = set(options) - set(CreateAgentOptions.__annotations__)
    if unknown_options:
        raise TypeError(f"unexpected create_agent options: {sorted(unknown_options)}")

    def _build_agent(candidate_slug: str) -> Agent:
        return Agent(
            organisation_id=org_id,
            workspace_id=workspace_id,
            visibility="org",
            name=name,
            slug=candidate_slug,
            account_id=account_id,
            is_executable=is_executable,
            input_schema_id=input_schema_id,
            input_schema_version=input_schema_version,
            output_schema_id=output_schema_id,
            output_schema_version=output_schema_version,
            prompt_template=prompt_template,
            model_backend_id=model_backend_id,
            description=description,
            connector_type_refs=connector_type_refs or [],
            checks=checks,
            retry_policy=retry_policy or {},
            token_budget=token_budget,
            max_input_length=max_input_length,
            library_id=library_id,
            prompt_always_visible=prompt_always_visible,
            template_id=coerce_uuid(template_id),
            agent_commands=agent_commands,
            required_environment_capabilities=required_environment_capabilities or [],
            schema_profile=schema_profile,
            parameter_schema_id=parameter_schema_id,
            catalogue_source=catalogue_source,
            kind=kind,
        )

    slug = await generate_unique_agent_slug(session, org_id=org_id, name=name)
    attempt = 0
    while True:
        candidate = _build_agent(slug)
        try:
            async with session.begin_nested():
                session.add(candidate)
                await session.flush()
            agent = candidate
            break
        except IntegrityError as exc:
            if not _is_agent_slug_conflict(exc) or attempt >= _SLUG_ALLOCATION_ATTEMPTS - 1:
                raise
            attempt += 1
            slug = await generate_unique_agent_slug(session, org_id=org_id, name=name)
    if kind != "harness":
        await create_initial_published_version(session, agent, source="authored")

    return agent


async def get_agent(session: AsyncSession, agent_id: uuid.UUID) -> Agent | None:
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.deleted_at.is_(None)))
    return result.scalar_one_or_none()


async def _paginate_agents(
    session: AsyncSession,
    base: Any,
    *,
    cursor: str | None,
    page: int,
    page_size: int,
) -> PageResult[Agent]:
    paginator = CursorPaginator()
    cp = await paginator.paginate(
        session,
        base,
        cursor=cursor,
        limit=page_size,
        model=Agent,
        compute_total=True,
    )
    return PageResult(
        items=cp.items,
        total=cp.total or 0,
        page=page,
        page_size=page_size,
        next_cursor=cp.next_cursor,
        has_more=cp.has_more,
    )


async def list_agents(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: str | None = None,
    page: int = 1,
    page_size: int = 20,
    cursor: str | None = None,
    catalogue_only: bool = False,
    workspace_id: uuid.UUID | None = None,
) -> PageResult[Agent]:
    # FAR-2686: carry an explicit organisation predicate so the agent list is
    # never scoped by row-level security alone. ``organisation_id`` is NOT NULL
    # on ``agents`` and every row belongs to exactly one org (there is no
    # shared/sentinel-org agent), so the clamp hides nothing it should show and
    # closes the BYPASSRLS / misconfigured-RLS hole. ``org_id`` is REQUIRED so a
    # future caller cannot fall back to the RLS-only shape.
    predicates = [Agent.organisation_id == org_id, Agent.deleted_at.is_(None)]
    if workspace_id is not None:
        predicates.append(Agent.workspace_id == workspace_id)
    if kind is not None:
        predicates.append(Agent.kind == kind)
    if catalogue_only:
        predicates.append(Agent.catalogue_source.is_not(None))
    base = select(Agent).where(*predicates)
    if cursor is not None:
        return await _paginate_agents(session, base, cursor=cursor, page=page, page_size=page_size)
    if page <= 1:
        try:
            return await _paginate_agents(session, base, cursor=None, page=page, page_size=page_size)
        except ProgrammingError:
            return PageResult(items=[], total=0, page=page, page_size=page_size)
    offset = (page - 1) * page_size
    count_query = select(func.count()).select_from(Agent).where(*predicates)
    try:
        total = (await session.execute(count_query)).scalar_one()
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)
    items = list((await session.execute(base.order_by(Agent.created_at.desc()).offset(offset).limit(page_size))).scalars())
    has_more = (offset + len(items)) < total
    return PageResult(items=items, total=total, page=page, page_size=page_size, has_more=has_more)


async def list_agents_by_name(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
) -> list[Agent]:
    """Return every org agent whose name matches ``name`` case-insensitively.

    FAR-2872: used to resolve a library workflow's sibling-agent slug to a real
    agent when creating a pipeline from that workflow. A name is not unique per
    organisation (there is no unique constraint), so this returns EVERY match
    and the caller decides whether the match is unambiguous — it must never
    silently pick one. ``organisation_id`` is carried explicitly so the lookup
    is not scoped by row-level security alone (matching :func:`list_agents`).
    """
    result = await session.execute(
        select(Agent).where(
            Agent.organisation_id == org_id,
            func.lower(Agent.name) == name.lower(),
            Agent.deleted_at.is_(None),
        )
    )
    return list(result.scalars().all())


async def update_agent(
    session: AsyncSession,
    agent_id: uuid.UUID,
    updates: dict[str, Any],
    *,
    actor_account_id: uuid.UUID | None = None,
) -> Agent | None:
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(select(Agent).where(Agent.id == agent_id, Agent.deleted_at.is_(None)).with_for_update().execution_options(populate_existing=True))
    agent = result.scalar_one_or_none()
    if agent is None:
        return None
    previous = {field: getattr(agent, field) for field in FROZEN_CONTENT_FIELDS}
    apply_updates(agent, updates)
    content_changed = any(field in updates and getattr(agent, field) != previous[field] for field in FROZEN_CONTENT_FIELDS)
    if agent.kind != "harness" and (content_changed or agent.current_version_id is None):
        await append_published_version(session, agent, source="authored", actor_account_id=actor_account_id)
    else:
        await session.flush()
    return agent


async def delete_agent(session: AsyncSession, agent_id: uuid.UUID) -> bool:
    agent = await get_agent(session, agent_id)
    if agent is None:
        return False
    agent.deleted_at = datetime.now(UTC)
    await delete_all_bindings_for_agent(session, agent_id=agent_id)
    await session.flush()
    return True


async def add_prompt_version(
    session: AsyncSession,
    agent_id: uuid.UUID,
    *,
    new_template: str,
    notes: str | None = None,
    version_label: str | None = None,
    optimized_from: str | None = None,
    check_result_ids: list[uuid.UUID] | None = None,
    actor_account_id: uuid.UUID | None = None,
) -> Agent | None:
    """Append a new entry to the agent's prompt_version_history and update prompt_template.

    Returns None if the agent is not found.
    """
    # FAR-1825: the agent row lock is the request transaction's first lock
    # (apply-optimized-prompt). Bound it so a contended agent row surfaces
    # 55P03 (409) instead of an unbounded wait.
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(select(Agent).where(Agent.id == agent_id).with_for_update())
    agent = result.scalar_one_or_none()
    if agent is None:
        return None

    history = list(agent.prompt_version_history or [])
    next_version = version_label or f"v{len(history) + 1}"

    history.append(
        {
            "version": next_version,
            "template": agent.prompt_template,
            "created_at": datetime.now(UTC).isoformat(),
            "notes": notes or "",
            "optimized_from": optimized_from,
            "check_result_ids": [str(eid) for eid in (check_result_ids or [])],
        }
    )

    agent.prompt_version_history = history
    agent.prompt_template = new_template
    await append_published_version(session, agent, source="authored", actor_account_id=actor_account_id)
    return agent


async def get_prompt_version(
    session: AsyncSession,
    agent_id: uuid.UUID,
    version: str,
) -> dict[str, Any] | None:
    """Get a specific prompt version entry from history.

    Returns the version dict (version, template, created_at, notes, etc.)
    or None if agent or version not found.
    """
    agent = await get_agent(session, agent_id)
    if agent is None:
        return None

    if version == "current":
        return {
            "version": "current",
            "template": agent.prompt_template,
            "created_at": agent.updated_at.isoformat() if agent.updated_at else None,
            "notes": "Current active prompt",
            "optimized_from": None,
            "check_result_ids": [],
        }

    history = list(agent.prompt_version_history or [])
    for entry in history:
        if entry.get("version") == version:
            return dict(entry)
    return None


async def rollback_prompt_version(
    session: AsyncSession,
    agent_id: uuid.UUID,
    target_version: str,
    *,
    actor_account_id: uuid.UUID | None = None,
) -> Agent | None:
    """Rollback the agent's prompt to a specific historical version.

    Creates a new history entry (copying the current template) and sets
    the target version's template as the active prompt_template.
    Returns None if agent or target version not found.
    """
    # FAR-1825: bound the request transaction's first row lock (rollback route)
    # so a contended agent row surfaces 55P03 (409), never an unbounded wait.
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout

    await set_mutation_row_lock_timeout(session)
    result = await session.execute(select(Agent).where(Agent.id == agent_id).with_for_update())
    agent = result.scalar_one_or_none()
    if agent is None:
        return None

    history = list(agent.prompt_version_history or [])

    target_entry = None
    for entry in history:
        if entry.get("version") == target_version:
            target_entry = entry
            break

    if target_entry is None:
        return None

    target_template = target_entry.get("template", "")
    if not target_template:
        return None

    # FAR-220: a legacy history entry can carry an unpinned git content ref
    # (pre-gate data or a direct DB write). Restoring it would re-poison a
    # clean Agent row — the same ungated-write defect the graph-command sync
    # had — so the restored template passes the same save gate every other
    # Agent write path uses. Fail closed BEFORE any mutation: the typed
    # GitContentRefError propagates (the route maps it to 422) and the row is
    # left untouched.
    from farna.core.pipeline_engine.git_content import validate_agent_git_content_values

    validate_agent_git_content_values(prompt_template=target_template)

    prev_version = agent.prompt_version_history[-1]["version"] if agent.prompt_version_history else "current"
    notes = f"Rolled back from {prev_version} to {target_version}"

    history.append(
        {
            "version": f"v{len(history) + 1}",
            "template": agent.prompt_template,
            "created_at": datetime.now(UTC).isoformat(),
            "notes": notes,
            "optimized_from": None,
            "check_result_ids": [],
        }
    )

    agent.prompt_version_history = history
    agent.prompt_template = target_template
    await append_published_version(session, agent, source="authored", actor_account_id=actor_account_id)
    return agent


async def get_check_results_with_defs(
    session: AsyncSession,
    check_result_ids: list[uuid.UUID],
    org_id: uuid.UUID,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch check results by ID (scoped to org) plus their definition maps.

    Returns (check_results_list, check_definitions_map) where definitions map
    is keyed by check_id (as string).

    FAR-1725: definitions are read from ``checks`` (the current storage) rather
    than the frozen ``check_definitions`` snapshot. A post-cutover ``check_id``
    resolves to NO legacy row, so the guardrail filter below would see an empty
    map entry and let inverted-semantics guardrail rows into the optimizer feed.
    ``include_soft_deleted`` keeps soft-deleted definitions resolvable for the
    same reason the exclusion clause needs them: soft-deleting a guardrail must
    not un-exclude its stored results. The map carries no ``failure_behaviour``
    key — ``checks`` has no such column (it lives on ``policy_gates``) and the
    sole consumer, ``PromptOptimizer``, reads only name/check_type/config_json.
    """
    try:
        er_result = await session.execute(
            select(CheckResult).where(
                CheckResult.id.in_(check_result_ids),
                CheckResult.organisation_id == org_id,
            )
        )
    except ProgrammingError:
        _log.warning("CheckResult table not found — returning empty results", exc_info=True)
        return [], {}

    check_results: list[CheckResult] = list(er_result.scalars().all())

    check_def_ids = list({er.check_id for er in check_results})
    try:
        ed_result = await session.execute(include_soft_deleted(select(Check).where(Check.id.in_(check_def_ids))))
    except ProgrammingError:
        _log.warning("Check table not found — returning empty definitions", exc_info=True)
        return [], {}
    definitions: dict[str, Any] = {}
    for ed in ed_result.scalars().all():
        definitions[str(ed.id)] = {
            "id": str(ed.id),
            "name": ed.name,
            "check_type": ed.check_type,
            "config_json": ed.config_json,
        }

    # FAR-223 item 11 §4d — the check_results consumer contract: even though the
    # fetch is by explicit ID, guardrail rows (check_type='guardrail') are
    # filtered OUT of the prompt-optimizer feed. Their passed semantics are
    # inverted (regex passed=True = pattern MATCHED = a violation), so a
    # guardrail row would corrupt the optimizer's failure context.
    non_guardrail: list[CheckResult] = [er for er in check_results if definitions.get(str(er.check_id), {}).get("check_type") != "guardrail"]
    check_results = non_guardrail

    results_list = [
        {
            "id": str(er.id),
            "check_id": str(er.check_id),
            "run_id": str(er.run_id),
            "passed": er.passed,
            "score": er.score,
            "detail": er.detail,
        }
        for er in check_results
    ]

    return results_list, definitions
