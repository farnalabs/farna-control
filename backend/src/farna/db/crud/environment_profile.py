"""Org-scoped CRUD for EnvironmentProfile."""

import uuid
from collections.abc import Collection
from typing import Any, TypedDict, Unpack

from sqlalchemy import func, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.crud.base import PageResult, apply_updates
from farna.db.crud.pagination import CursorPaginator
from farna.db.crud.team_scope import team_scope_clause
from farna.db.models.composite_template import CompositeTemplate
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.soft_delete import include_soft_deleted
from farna.util import validate_workspace_network
from farna.util.uuid import canonical_uuid_text


class EnvironmentProfileInUseError(RuntimeError):
    """A hard/soft delete was refused because the profile is still referenced."""

    def __init__(self, profile_id: uuid.UUID, references: list[str]) -> None:
        self.profile_id = profile_id
        self.references = list(references)
        self.detail = f"environment_profile_in_use: environment profile {profile_id} is referenced by {', '.join(references)}"
        super().__init__(self.detail)


def validate_runner_docker_persistence(provider_type: str, persistence_policy: str) -> None:
    """The Bundled Runner LOCKS persistence to ephemeral (FAR-590 D4).

    Model-validator parity for ``provider_type == "runner_docker"``:
    ``retained``/``cache`` policies are rejected before any write.
    """
    if provider_type.strip().lower() == "runner_docker" and persistence_policy != "ephemeral":
        raise ValueError(f"The Bundled Runner (runner_docker) locks persistence_policy to 'ephemeral' (got '{persistence_policy}'); retained/cache sandboxes are not supported.")


def validate_profile_workspace_network(config_json: dict[str, Any] | None) -> None:
    """Validate ``workspace_network`` inside ``config_json`` at the CRUD boundary (FAR-1020).

    Rejects Docker network modes (host, container:*, bridge, none, default)
    and any value that is not a plain deployment-owned bridge network name.
    Raises :class:`WorkspaceNetworkValidationError` on invalid values — the
    route handler surfaces it as a 422.
    """
    if not config_json:
        return
    raw = config_json.get("workspace_network")
    if raw is not None:
        validate_workspace_network(str(raw))


class CreateEnvironmentProfileOptions(TypedDict, total=False):
    """Keyword-only options accepted by :func:`create_environment_profile` (python:S107).

    Grouped behind ``**options: Unpack[CreateEnvironmentProfileOptions]`` so
    the function stays inside the S107 parameter budget without changing a
    single caller: every option keeps its exact name, type and default, and
    mypy still type-checks each keyword at the call site. ``total=False``
    models the defaults; the body applies them via ``options.get(name,
    default)``.
    """

    description: str | None
    image_ref: str | None
    capabilities: list[str] | None
    max_node_seconds: int
    config_json: dict[str, Any] | None
    network_policy: str
    initialisation_strategy: str
    secret_refs: list[str] | None
    persistence_policy: str
    owner_team_id: uuid.UUID | None
    visibility: str


async def create_environment_profile(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    account_id: uuid.UUID,
    provider_type: str,
    **options: Unpack[CreateEnvironmentProfileOptions],
) -> EnvironmentProfile:
    """Create an environment profile; optional metadata rides on the option group."""
    description = options.get("description")
    image_ref = options.get("image_ref")
    capabilities = options.get("capabilities")
    max_node_seconds = options.get("max_node_seconds", 3300)
    config_json = options.get("config_json")
    network_policy = options.get("network_policy", "outbound")
    initialisation_strategy = options.get("initialisation_strategy", "git_clone")
    secret_refs = options.get("secret_refs")
    persistence_policy = options.get("persistence_policy", "ephemeral")
    owner_team_id = options.get("owner_team_id")
    visibility = options.get("visibility", "org")
    unknown_options = set(options) - set(CreateEnvironmentProfileOptions.__annotations__)
    if unknown_options:
        raise TypeError(f"unexpected create_environment_profile options: {sorted(unknown_options)}")

    validate_runner_docker_persistence(provider_type, persistence_policy)
    validate_profile_workspace_network(config_json)
    profile = EnvironmentProfile(
        organisation_id=org_id,
        workspace_id=workspace_id,
        name=name,
        description=description,
        provider_type=provider_type,
        image_ref=image_ref,
        capabilities_json=capabilities or [],
        max_node_seconds=max_node_seconds,
        config_json=config_json or {},
        network_policy=network_policy,
        initialisation_strategy=initialisation_strategy,
        secret_refs_json=secret_refs or [],
        persistence_policy=persistence_policy,
        account_id=account_id,
        owner_team_id=owner_team_id,
        visibility=visibility,
    )
    session.add(profile)
    await session.flush()
    return profile


async def get_environment_profile(session: AsyncSession, profile_id: uuid.UUID, *, include_deleted: bool = False) -> EnvironmentProfile | None:
    stmt = select(EnvironmentProfile).where(EnvironmentProfile.id == profile_id)
    stmt = include_soft_deleted(stmt) if include_deleted else stmt.where(EnvironmentProfile.deleted_at.is_(None))
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def list_environment_profiles(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    page: int = 1,
    page_size: int = 20,
    cursor: str | None = None,
    include_deleted: bool = False,
    team_id: uuid.UUID | None = None,
    provider_types: Collection[str] | None = None,
    workspace_id: uuid.UUID | None = None,
) -> PageResult[EnvironmentProfile]:
    # FAR-2686: explicit organisation predicate, shared by the COUNT, the item
    # page and the cursor base so every statement is clamped. ``organisation_id``
    # is NOT NULL and ``visibility`` (org/team) still scopes within a single
    # org, so there is no cross-org shared profile the clamp would hide.
    # REQUIRED so a future caller cannot fall back to the RLS-only shape.
    count_where = [EnvironmentProfile.organisation_id == org_id]
    # FAR-1784 air-gap: the caller passes the allowlist its mode resolves to
    # (``farna.core.air_gap.air_gap_provider_type_filter``). Applying it HERE,
    # before the COUNT / page / cursor statements are built, keeps ``total`` and
    # the returned page coherent instead of filtering a fetched page. ``None``
    # means no filter — byte-identical to the pre-air-gap listing.
    if workspace_id is not None:
        count_where.append(EnvironmentProfile.workspace_id == workspace_id)
    if provider_types is not None:
        if not provider_types:
            # An empty allowlist admits nothing: answer without a query rather
            # than relying on ``IN ()`` dialect behaviour.
            return PageResult(items=[], total=0, page=page, page_size=page_size)
        count_where.append(EnvironmentProfile.provider_type.in_(sorted(provider_types)))
    # ADR 070 §5: a team-scoped credential's own team boundary (the DB policy
    # filters on the KEY OWNER's memberships). Org-level rows stay visible.
    if team_id is not None:
        count_where.append(team_scope_clause(EnvironmentProfile.owner_team_id, team_id))
    if not include_deleted:
        count_where.append(EnvironmentProfile.deleted_at.is_(None))
    if cursor is not None:
        paginator = CursorPaginator()
        base_stmt = select(EnvironmentProfile).where(*count_where)
        if include_deleted:
            base_stmt = include_soft_deleted(base_stmt)
        cp = await paginator.paginate(
            session,
            base_stmt,
            cursor=cursor,
            limit=page_size,
            model=EnvironmentProfile,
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
    offset = (page - 1) * page_size
    try:
        count_q = select(func.count()).select_from(EnvironmentProfile).where(*count_where)
        if include_deleted:
            count_q = include_soft_deleted(count_q)
        total = (await session.execute(count_q)).scalar_one()
    except ProgrammingError:
        return PageResult(items=[], total=0, page=page, page_size=page_size)

    q = select(EnvironmentProfile).where(*count_where).order_by(EnvironmentProfile.created_at.desc()).offset(offset).limit(page_size)
    if include_deleted:
        q = include_soft_deleted(q)
    rows = (await session.execute(q)).scalars().all()
    has_more = (offset + len(rows)) < total
    return PageResult(items=list(rows), total=total, page=page, page_size=page_size, has_more=has_more)


async def update_environment_profile(
    session: AsyncSession,
    profile_id: uuid.UUID,
    updates: dict[str, Any],
) -> EnvironmentProfile | None:
    profile = await get_environment_profile(session, profile_id)
    if profile is None:
        return None
    apply_updates(profile, updates)
    validate_runner_docker_persistence(profile.provider_type, profile.persistence_policy)
    validate_profile_workspace_network(profile.config_json)
    await session.flush()
    return profile


async def soft_delete_environment_profile(session: AsyncSession, profile_id: uuid.UUID) -> EnvironmentProfile | None:
    """Soft-delete: set deleted_at timestamp. Returns None if not found or already deleted."""
    profile = (await session.execute(select(EnvironmentProfile).where(EnvironmentProfile.id == profile_id, EnvironmentProfile.deleted_at.is_(None)))).scalar_one_or_none()
    if profile is None:
        return None
    references = await find_environment_profile_references(session, profile.organisation_id, profile_id)
    if references:
        raise EnvironmentProfileInUseError(profile_id, references)
    result = await session.execute(update(EnvironmentProfile).where(EnvironmentProfile.id == profile_id, EnvironmentProfile.deleted_at.is_(None)).values(deleted_at=func.now()).returning(EnvironmentProfile))
    await session.flush()
    return result.scalar_one_or_none()


async def restore_environment_profile(session: AsyncSession, profile_id: uuid.UUID) -> EnvironmentProfile | None:
    """Restore a soft-deleted environment profile. Returns None if not found."""
    result = await session.execute(update(EnvironmentProfile).where(EnvironmentProfile.id == profile_id, EnvironmentProfile.deleted_at.is_not(None)).values(deleted_at=None).returning(EnvironmentProfile))
    await session.flush()
    return result.scalar_one_or_none()


async def delete_environment_profile(session: AsyncSession, profile_id: uuid.UUID) -> bool:
    """Hard-delete. Only call from admin cleanup, not from user-facing API."""
    profile = await get_environment_profile(session, profile_id, include_deleted=True)
    if profile is None:
        return False
    references = await find_environment_profile_references(session, profile.organisation_id, profile_id)
    if references:
        raise EnvironmentProfileInUseError(profile_id, references)
    await session.delete(profile)
    await session.flush()
    return True


async def apply_bundled_runner_template(session: AsyncSession, profile_id: uuid.UUID) -> EnvironmentProfile | None:
    """Apply the row's seeded runner template (FAR-591 D5 "template updated — apply").

    Resolves the profile's OWN provider template through
    :func:`farna.db.bundled_runner_template.template_owned_fields_for_profile`
    (``runner_docker`` -> "Bundled Runner (Docker)"; a ``kubernetes`` row
    named "Kubernetes Runner" -> the Kubernetes template; an
    operator-created Kubernetes profile with another name is not seeded and
    returns None) and refreshes ONLY that template's owned fields —
    top-level ``network_policy`` / ``persistence_policy`` and the keys WITHIN
    that provider's shipped ``config_json`` — so operator-owned fields survive
    the refresh. ``image_ref`` is refreshed only while the template still owns
    it (no image, the release placeholder digest, or a first-party runner
    reference at any digest — see ``is_template_owned_image_ref``) AND the
    shipped constant is a real release pin (``shipped_image_ref_is_real_pin``):
    in that state an advanced ``BUNDLED_RUNNER_IMAGE_REF`` reaches the row, so
    an upgrade advances the digest on EVERY release, not just the first one off
    the placeholder. The template may only ADVANCE a reference, so on a
    non-release build — whose shipped constant is still the placeholder — it
    writes nothing to ``image_ref``: that would downgrade a real
    earlier-release digest and break dispatch. Once the operator points the
    profile at another repository the reference is operator-owned, so it is
    neither reported as drift nor reset back to the bundled reference by an
    apply. Other operator-owned fields (name, description, secret refs,
    capabilities, timeout tweaks the operator made) survive too. Only seeded
    runner rows (``runner_docker``, or a ``kubernetes`` row carrying the
    seeded ``Kubernetes Runner`` name) participate; a non-template or
    operator-created Kubernetes row returns None.

    Re-validates the runner_docker persistence policy after the merge — the
    template always applies ``ephemeral``, so a previously-locked row stays
    valid.
    """
    from farna.db.bundled_runner_template import (
        BUNDLED_RUNNER_IMAGE_REF,
        is_template_owned_image_ref,
        shipped_image_ref_is_real_pin,
        template_owned_fields_for_profile,
    )

    profile = await get_environment_profile(session, profile_id)
    if profile is None:
        return None
    owned = template_owned_fields_for_profile(profile.provider_type, profile.name)
    if owned is None:
        return None

    # First-party-repository-scoped ownership: refresh the image ONLY while the
    # template still owns it (empty, placeholder, or a first-party runner ref at
    # any digest). An operator-set BYO image is never clobbered. The shipped
    # constant must also be a real release pin: on a non-release build it is the
    # all-zero placeholder, and writing it here would DOWNGRADE a real earlier
    # first-party digest (the template may only advance a reference).
    if shipped_image_ref_is_real_pin() and is_template_owned_image_ref(profile.image_ref):
        profile.image_ref = BUNDLED_RUNNER_IMAGE_REF
    profile.network_policy = owned["network_policy"]
    profile.persistence_policy = owned["persistence_policy"]

    shipped_config = owned["config_json"]
    config = dict(profile.config_json or {})
    for key, value in shipped_config.items():
        if config.get(key) != value:
            config[key] = value
    profile.config_json = config

    validate_runner_docker_persistence(profile.provider_type, profile.persistence_policy)
    await session.flush()
    return profile


def _canonical_reference_id(value: Any) -> str:
    """Canonical UUID spelling for reference keys; preserve unparseable text."""
    return canonical_uuid_text(value) or ""


def _node_environment_profile_ids(node: Any) -> set[str]:
    if not isinstance(node, dict):
        return set()
    refs: set[str] = set()
    for key in ("environment_profile_id", "_resolved_environment_profile_id"):
        value = node.get(key)
        if value is not None:
            canonical = _canonical_reference_id(value)
            if canonical:
                refs.add(canonical)
    return refs


async def collect_environment_profile_references(  # NOSONAR S3776 - one documented reference scan across pipelines, templates and snapshots
    session: AsyncSession,
    org_id: uuid.UUID,
) -> dict[str, list[str]]:
    """Map referenced environment-profile ids to labels naming every reference."""
    refs: dict[str, list[str]] = {}

    def _add(profile_id: Any, label: str) -> None:
        if profile_id is None:
            return
        key = _canonical_reference_id(profile_id)
        if not key:
            return
        refs.setdefault(key, []).append(label)

    pipeline_rows = (
        await session.execute(
            select(Pipeline.id, Pipeline.environment_profile_id, Pipeline.graph_nodes_json).where(
                Pipeline.organisation_id == org_id,
                Pipeline.deleted_at.is_(None),
            )
        )
    ).all()
    for pipeline_row in pipeline_rows:
        try:
            pipeline_id, profile_id, graph_nodes = pipeline_row[0], pipeline_row[1], pipeline_row[2]
        except (TypeError, KeyError, IndexError):
            continue
        _add(profile_id, f"pipeline:{pipeline_id}")
        if isinstance(graph_nodes, list):
            for node in graph_nodes:
                if not isinstance(node, dict):
                    continue
                node_id = node.get("id")
                for ref in _node_environment_profile_ids(node):
                    _add(ref, f"pipeline_node:{pipeline_id}:{node_id}")

    template_stmt = select(CompositeTemplate.id, CompositeTemplate.sub_pipeline_graph_json).where(CompositeTemplate.organisation_id == org_id).execution_options(include_deleted=True)
    template_rows = (await session.execute(template_stmt)).all()
    for template_row in template_rows:
        try:
            template_id = template_row[0]
            graph = template_row[1]
        except (TypeError, KeyError, IndexError):
            continue
        nodes = graph.get("nodes") if isinstance(graph, dict) else None
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_id = node.get("id")
            for ref in _node_environment_profile_ids(node):
                _add(ref, f"composite_template:{template_id}:{node_id}")

    snapshot_rows = (
        await session.execute(
            select(
                PipelineSnapshot.id,
                PipelineSnapshot.environment_profile_id,
                PipelineSnapshot.environment_profile_pins_json,
                PipelineSnapshot.graph_json,
            ).where(PipelineSnapshot.organisation_id == org_id)
        )
    ).all()
    for snapshot_row in snapshot_rows:
        try:
            snapshot_id, profile_id, pins, graph_json = snapshot_row[0], snapshot_row[1], snapshot_row[2], snapshot_row[3]
        except (TypeError, KeyError, IndexError):
            continue
        _add(profile_id, f"snapshot:{snapshot_id}")
        leaves = pins.get("leaves") if isinstance(pins, dict) else None
        if isinstance(leaves, dict):
            for node_id, entry in leaves.items():
                if isinstance(entry, dict):
                    _add(entry.get("effective_profile_id"), f"snapshot_pin:{snapshot_id}:{node_id}")
        nodes = graph_json.get("nodes") if isinstance(graph_json, dict) else None
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                node_id = node.get("id")
                for ref in _node_environment_profile_ids(node):
                    _add(ref, f"snapshot_node:{snapshot_id}:{node_id}")
    return refs


async def find_environment_profile_references(
    session: AsyncSession,
    org_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> list[str]:
    refs = await collect_environment_profile_references(session, org_id)
    return refs.get(str(profile_id), [])
