"""Library-bundle preflight and install reads for the MCP parity tools (FAR-2841).

This module is the shared server-side primitive the ``preflight_bundle`` MCP
tool wraps. It does NOT install anything: it resolves a bundle, assembles its
manifest pins through the SAME builder the installer uses, and reports exactly
what a subsequent :func:`farna.core.library_service.install.install_library_item`
would hit. Keeping the checks here (not in the tool body) means the UI and the
MCP surface can share one preflight if the UI ever needs it.

The report is deliberately split into two kinds of finding:

* ``issues`` — things that make the bundle NOT installable (unpublished, hidden
  from the caller's team, a missing install permission, an unbuildable or
  empty-graph bundle, or a node-level connector binding that names no type or
  has no active local instance). The tool emits
  ``bundle_install_preflight_failed`` when this list is non-empty.
* everything else — informational gaps that do NOT block an install: the
  ``library_collection`` flag state (install is ungated, FAR-2839), entity-name
  slug collisions the importer auto-suffixes, agent-level connector
  requirements that become pending post-install actions, and a missing model
  backend (only reported when the bundle's graph actually uses a model).

Model-backend rule: the org's model-backend presence is read ONLY when the
bundle's graph uses a model (FAR-2840). A model-free bundle never touches the
``model_backends`` table and reports no model requirement at all.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.permissions import (
    SECRET_USE_PERMISSION,
    PermissionDenied,
    grants_permit,
    has_effective_permission,
    resolve_required,
)
from farna.auth.team_rbac import ORG_ROLE_HIERARCHY
from farna.core.agent_version_transfer import (
    AgentVersionImportPlan,
    PlannedParentVersion,
    collect_imported_agent_slugs,
    derive_imported_agent_slug,
    plan_agent_version_import,
    validate_agent_entry_content_pins,
)
from farna.core.environment_profile_pinning import EnvironmentProfileBindingError, validate_node_environment_profile_bindings
from farna.core.feature_flags import get_registry
from farna.core.library_service import get_primitive_by_slug
from farna.core.library_service.install import (
    _INSTALLABLE_PRIMITIVE_TYPES,
    CollectionInstallError,
    _build_connector_checklist,
    _build_install_bundle,
    _find_live_install_for_slug,
    _reject_empty_pipeline_graph,
    _resolve_manifest_pins,
    _resolve_visible_primitive,
    connector_binding_type_id,
)
from farna.core.library_service.runnability import _graph_uses_model, _org_has_model_backend, _pipeline_config_uses_model
from farna.core.team_visibility import install_visible_to_viewer
from farna.core.workflow_import_export import (
    get_existing_agent_names,
    get_existing_pipeline_names,
    resolve_connector_type,
    suggest_import_name,
)
from farna.db.crud.agent_version import collision_safe_slug, slugify_agent_name
from farna.db.models.collection_install import CollectionInstall, CollectionInstallEntity
from farna.db.models.library_primitive import LibraryPrimitive

__all__ = [
    "BundlePreflightReport",
    "ModelBackendRequirement",
    "PreflightIssue",
    "SlugCollision",
    "load_install",
    "load_install_entities",
    "preflight_bundle",
    "resolve_bundle_primitive",
]

# The feature flag the library AUTHORING surface is gated by. Install is
# deliberately NOT gated by it (FAR-2839), so preflight reports its state but
# never treats it as a blocker.
_INSTALL_FLAG = "library_collection"

# The permission union the REST install route documents (its "AND union of
# library.copy + schema.create + agent.create + pipeline.create" contract).
# Preflight reports each one the caller lacks; the caller can still PREFLIGHT
# (the tool itself is gated at ``library.search``) to discover the shortfall.
_INSTALL_PERMISSION_KEYS: tuple[str, ...] = (
    "library.copy",
    "schema.create",
    "agent.create",
    "pipeline.create",
)

# The ONE install permission the install surfaces actually enforce: the REST
# onboarding/batch routes and the ``install_bundle`` MCP tool all gate on
# ``pipeline.create``. Only its shortfall may mark a bundle un-installable; the
# rest of the union is informational (reported, but not blocking) so preflight
# never disagrees with what the installer would accept.
_ENFORCED_INSTALL_PERMISSION_KEY = "pipeline.create"

# Primitive types ``install_library_item`` can materialise, tried in a stable
# order when a bundle is referenced by SLUG (a slug is unique only within a
# type). ``library_collection`` first: the "bundle" a caller installs. Reuse the
# installer's own constant so the accepted-type set cannot drift from
# ``install_library_item``.


@dataclass(frozen=True)
class PreflightIssue:
    """A blocking reason the bundle cannot be installed right now."""

    code: str
    detail: str


@dataclass(frozen=True)
class SlugCollision:
    """An entity name the install would collide with (auto-suffixed, not fatal)."""

    entity_type: str
    slug: str


@dataclass(frozen=True)
class ModelBackendRequirement:
    """The model-backend requirement of a bundle whose graph uses a model."""

    needs_model_backend: bool
    present: bool


@dataclass(frozen=True)
class BundlePreflightReport:
    """Result of :func:`preflight_bundle`."""

    bundle_id: uuid.UUID
    bundle_slug: str
    bundle_name: str
    bundle_version: str
    installable: bool
    published: bool
    flag_state: dict[str, bool]
    team_visible: bool
    permission_shortfall: list[str]
    slug_collisions: list[SlugCollision]
    already_installed: bool
    unresolvable_connector_types: list[str]
    model_backend: ModelBackendRequirement | None
    pending_connector_requirements: list[dict[str, Any]]
    issues: list[PreflightIssue]

    def to_dict(self) -> dict[str, Any]:
        """Render the report for an MCP tool response.

        ``model_backend`` is omitted entirely when the bundle does not use a
        model, so a model-free bundle can never be misread as "needs a backend
        but has none".
        """
        payload: dict[str, Any] = {
            "bundle_id": str(self.bundle_id),
            "bundle_slug": self.bundle_slug,
            "bundle_name": self.bundle_name,
            "bundle_version": self.bundle_version,
            "installable": self.installable,
            "published": self.published,
            "flag_state": dict(self.flag_state),
            "team_visible": self.team_visible,
            "permission_shortfall": list(self.permission_shortfall),
            "slug_collisions": [{"entity_type": collision.entity_type, "slug": collision.slug} for collision in self.slug_collisions],
            "already_installed": self.already_installed,
            "unresolvable_connector_types": list(self.unresolvable_connector_types),
            "pending_connector_requirements": [dict(entry) for entry in self.pending_connector_requirements],
            "issues": [{"code": issue.code, "detail": issue.detail} for issue in self.issues],
        }
        if self.model_backend is not None:
            payload["model_backend"] = {
                "needs_model_backend": self.model_backend.needs_model_backend,
                "present": self.model_backend.present,
                "missing": not self.model_backend.present,
            }
        return payload


async def resolve_bundle_primitive(
    session: AsyncSession,
    org_id: uuid.UUID,
    bundle_ref: str,
    version: str | None = None,
) -> LibraryPrimitive | None:
    """Resolve a bundle reference (UUID or slug) to a visible primitive.

    A UUID resolves through the shared visible-primitive resolver (org row first,
    then the in-code built-in registry). A slug is tried against the installable
    primitive types in a fixed order, with the optional ``version`` passed
    through. A soft-deleted row never resolves.
    """
    try:
        parsed = uuid.UUID(bundle_ref)
    except ValueError:
        parsed = None
    if parsed is not None:
        primitive = await _resolve_visible_primitive(session, org_id, parsed)
        if primitive is None or primitive.deleted_at is not None:
            return None
        return primitive
    for primitive_type in _INSTALLABLE_PRIMITIVE_TYPES:
        primitive = await get_primitive_by_slug(
            session,
            org_id,
            primitive_type,
            bundle_ref,
            explicit_org_filter=org_id,
            version=version,
        )
        if primitive is not None and primitive.deleted_at is None:
            return primitive
    return None


def _permission_shortfall(role: str | None, grants: frozenset[str] | None) -> list[str]:
    """Return the install permissions the caller's role/grant set does not hold."""
    role_level = ORG_ROLE_HIERARCHY.get((role or "").strip().lower())
    shortfall: list[str] = []
    for permission_key in _INSTALL_PERMISSION_KEYS:
        required_level = ORG_ROLE_HIERARCHY.get(resolve_required(permission_key), 0)
        role_ok = role_level is not None and role_level >= required_level
        if not role_ok or not grants_permit(grants, permission_key):
            shortfall.append(permission_key)
    return shortfall


def _graph_nodes(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the bundle pipeline's graph nodes as a typed list."""
    pipeline = bundle.get("pipeline")
    nodes = pipeline.get("graph_nodes_json") if isinstance(pipeline, dict) else None
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


@dataclass(frozen=True)
class _ConnectorBindingGaps:
    """Node connector-binding gaps a preflight found, split by refusal cause."""

    unresolvable_connector_types: list[str]
    untyped_node_names: list[str]


async def _connector_binding_gaps(
    session: AsyncSession,
    org_id: uuid.UUID,
    nodes: list[dict[str, Any]],
) -> _ConnectorBindingGaps:
    """Return every node connector-binding gap the installer would refuse on.

    Mirrors :func:`farna.core.library_service.install.resolve_connector_types_for_nodes`:
    a ``connector_binding`` dict that names no connector type is a hard refusal
    (the installer raises ``ConnectorBindingUnresolvedError``), NOT a skip, and a
    named type with no active local instance is likewise a refusal. Reporting
    both keeps preflight's verdict equal to what ``install_library_item`` does.
    """
    unresolvable: list[str] = []
    untyped: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        binding = node.get("connector_binding")
        if not isinstance(binding, dict):
            continue
        connector_type_id = connector_binding_type_id(binding)
        if connector_type_id is None:
            untyped.append(str(node.get("label") or node.get("id") or "?"))
            continue
        if connector_type_id in seen:
            continue
        seen.add(connector_type_id)
        resolved = await resolve_connector_type(session, org_id, connector_type_id, prefer_org_visibility=True)
        if not resolved.get("instance_id"):
            unresolvable.append(connector_type_id)
    return _ConnectorBindingGaps(unresolvable_connector_types=unresolvable, untyped_node_names=untyped)


async def _slug_collisions(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    bundle: dict[str, Any],
) -> list[SlugCollision]:
    """Return the entity names the install would collide with (informational)."""
    existing_agents = await get_existing_agent_names(session, org_id)
    existing_pipelines = await get_existing_pipeline_names(session, org_id)
    collisions: list[SlugCollision] = []
    for agent in bundle.get("agents", []) or []:
        if isinstance(agent, dict):
            name = agent.get("name")
            if isinstance(name, str) and name in existing_agents:
                collisions.append(SlugCollision(entity_type="agent", slug=name))
    if primitive.name in existing_pipelines:
        collisions.append(SlugCollision(entity_type="pipeline", slug=primitive.name))
    return collisions


def _published_connector_requirements(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    grouped: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    requirements: list[dict[str, Any]] = []
    for entry in _build_connector_checklist(bundle):
        group_key = "requirement_group" if entry.get("requirement_group") else "alternative_group"
        group = entry.get(group_key)
        if isinstance(group, str) and group:
            bucket = grouped.setdefault(group, (group_key, []))
            bucket[1].append(entry)
        else:
            requirements.append(entry)
    for group, (group_key, members) in grouped.items():
        requirements.append(
            {
                "connector_type_id": " | ".join(str(member.get("connector_type_id") or "") for member in members),
                "status": "pending",
                group_key: group,
            }
        )
    return requirements


async def _build_preflight_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
) -> tuple[dict[str, Any] | None, list[PreflightIssue]]:
    """Assemble the bundle the installer would build, or report why it cannot."""
    if primitive.primitive_type not in _INSTALLABLE_PRIMITIVE_TYPES:
        accepted = ", ".join(_INSTALLABLE_PRIMITIVE_TYPES)
        return None, [
            PreflightIssue(
                code="bundle_not_installable",
                detail=f"Bundle '{primitive.name}' has type '{primitive.primitive_type}'; installable types are: {accepted}",
            )
        ]
    try:
        if primitive.primitive_type == "library_collection":
            resolved_pins = await _resolve_manifest_pins(session, org_id, primitive)
        else:
            resolved_pins = [primitive]
        bundle = await _build_install_bundle(session, org_id, primitive, resolved_pins)
    except CollectionInstallError as exc:
        return None, [PreflightIssue(code="bundle_unbuildable", detail=str(exc))]
    # Mirror install_library_item: a bundle with no graph nodes would install an
    # unusable, empty pipeline and is refused before any write. Preflight must
    # report that same refusal, or it would claim installable=true for a bundle
    # the installer rejects.
    try:
        _reject_empty_pipeline_graph(bundle, primitive.name)
    except CollectionInstallError as exc:
        return None, [PreflightIssue(code="bundle_empty_pipeline", detail=str(exc))]
    return bundle, []


async def _plan_bundle_agent_import(
    session: AsyncSession,
    org_id: uuid.UUID,
    agent_name: str,
    agent: dict[str, Any],
    *,
    secret_use_allowed: bool,
    planned_parents: dict[tuple[str, int], PlannedParentVersion],
) -> tuple[AgentVersionImportPlan | None, PreflightIssue | None]:
    try:
        validate_agent_entry_content_pins(agent_name, agent)
        plan = await plan_agent_version_import(
            session,
            org_id,
            agent_name,
            agent,
            created_by=uuid.uuid4(),
            resolved_agent_fields={},
            secret_use_allowed=secret_use_allowed,
            planned_parents=planned_parents,
        )
    except PermissionDenied as exc:
        return None, PreflightIssue(code="secret_use_required", detail=str(exc))
    except ValueError as exc:
        return None, PreflightIssue(code="agent_definition_invalid", detail=str(exc))
    return plan, None


def _planned_agent_slug(
    import_name: str,
    raw_slug: object,
    plan: AgentVersionImportPlan | None,
    taken_slugs: set[str],
) -> str:
    if plan is not None and plan.publish:
        return derive_imported_agent_slug(import_name, raw_slug, taken_slugs)
    return collision_safe_slug(slugify_agent_name(import_name), taken_slugs)


async def _agent_definition_issues(
    session: AsyncSession,
    org_id: uuid.UUID,
    bundle: dict[str, Any],
    *,
    secret_use_allowed: bool = False,
) -> list[PreflightIssue]:
    """Validate every versioned agent definition the bundle would materialise.

    Runs the same planner the importer uses (snippet definitions and pinned
    refs, file paths/content, schema_profile/kind/harness, MCP references and
    vault-backed secret references) without writing anything, so preflight and
    install cannot disagree about a malformed or unresolvable definition.
    Schema references are passed as resolved-empty here: unresolved refs are
    omitted with warnings by install (or resolved from bundle-provided schemas),
    so preflight matches that outcome rather than rejecting the bundle's source
    schema UUIDs before those schemas exist.
    """
    issues: list[PreflightIssue] = []
    agents = bundle.get("agents")
    if not isinstance(agents, list):
        return issues
    agent_entries = [agent for agent in agents if isinstance(agent, dict)]
    if not agent_entries:
        return issues
    planned_parents: dict[tuple[str, int], PlannedParentVersion] = {}
    identity: tuple[set[str], set[str]] | None = None
    for agent in agent_entries:
        agent_name = str(agent.get("name") or "Imported Agent")
        plan, issue = await _plan_bundle_agent_import(
            session,
            org_id,
            agent_name,
            agent,
            secret_use_allowed=secret_use_allowed,
            planned_parents=planned_parents,
        )
        if issue is not None:
            issues.append(issue)
            continue
        if identity is None:
            identity = await _imported_agent_identity_state(session, org_id)
        taken_slugs, existing_names = identity
        import_name = suggest_import_name(existing_names, agent_name)
        existing_names.add(import_name)
        slug = _planned_agent_slug(import_name, agent.get("slug"), plan, taken_slugs)
        taken_slugs.add(slug)
        if plan is not None and plan.publish and plan.kind == "harness":
            planned_parents.setdefault((slug, plan.version_no), _planned_parent_from_plan(slug, plan))
    return issues


async def _imported_agent_identity_state(
    session: AsyncSession,
    org_id: uuid.UUID,
) -> tuple[set[str], set[str]]:
    taken_slugs = await collect_imported_agent_slugs(session, org_id)
    existing_names = await get_existing_agent_names(session, org_id)
    return taken_slugs, existing_names


def _planned_parent_from_plan(slug: str, plan: AgentVersionImportPlan) -> PlannedParentVersion:
    raw_parent = plan.version_fields.get("parent_version_id")
    parent_version_id = raw_parent if isinstance(raw_parent, uuid.UUID) else None
    return PlannedParentVersion(
        version_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        slug=slug,
        version_no=plan.version_no,
        kind=plan.kind,
        published=plan.publish,
        effective_harness=plan.effective_harness,
        effective_model_class=plan.effective_model_class,
        parent_version_id=parent_version_id,
        version_fields=dict(plan.version_fields),
        snippet_rows=plan.snippet_rows,
        snippet_inputs=plan.snippet_inputs,
        file_rows=plan.file_rows,
        mcp_rows=plan.mcp_rows,
        secret_rows=plan.secret_ref_rows,
        composition_ancestors=plan.composition_ancestors,
        parent_snippet_inputs=plan.parent_snippet_inputs,
    )


def _declares_environment_profile_bindings(nodes: list[dict[str, Any]]) -> bool:
    return any(node.get("environment_profile_id") is not None or node.get("composite_ref") is not None or node.get("composite_template_id") is not None for node in nodes)


async def _analyze_preflight_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    bundle: dict[str, Any],
    *,
    secret_use_allowed: bool,
) -> tuple[list[PreflightIssue], list[SlugCollision], list[str], list[dict[str, Any]], ModelBackendRequirement | None]:
    issues: list[PreflightIssue] = []
    nodes = _graph_nodes(bundle)
    connector_gaps = await _connector_binding_gaps(session, org_id, nodes)
    unresolvable_connector_types = connector_gaps.unresolvable_connector_types
    issues.extend(
        PreflightIssue(
            code="connector_unresolved",
            detail=f"Connector type '{connector_type_id}' has no active instance in this organisation",
        )
        for connector_type_id in unresolvable_connector_types
    )
    issues.extend(
        PreflightIssue(
            code="connector_binding_untyped",
            detail=f"Node '{node_name}' declares a connector binding with no connector type; add a 'connector_type_id' (or 'type') naming the connector to bind",
        )
        for node_name in connector_gaps.untyped_node_names
    )
    pending_connector_requirements = _published_connector_requirements(bundle)
    slug_collisions = await _slug_collisions(session, org_id, primitive, bundle)
    issues.extend(
        await _agent_definition_issues(
            session,
            org_id,
            bundle,
            secret_use_allowed=secret_use_allowed,
        )
    )
    if _declares_environment_profile_bindings(nodes):
        try:
            await validate_node_environment_profile_bindings(session, nodes, org_id, primitive.owner_team_id)
        except EnvironmentProfileBindingError as exc:
            issues.append(PreflightIssue(code="environment_profile_unresolved", detail=str(exc)))
    pipeline_info = bundle.get("pipeline")
    pipeline_config = pipeline_info.get("config_json") if isinstance(pipeline_info, dict) else None
    model_backend: ModelBackendRequirement | None = None
    if _graph_uses_model(nodes) or _pipeline_config_uses_model(pipeline_config):
        model_backend = ModelBackendRequirement(
            needs_model_backend=True,
            present=await _org_has_model_backend(session, org_id),
        )
    return issues, slug_collisions, unresolvable_connector_types, pending_connector_requirements, model_backend


async def preflight_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    *,
    viewer_team_id: uuid.UUID | None,
    role: str | None,
    grants: frozenset[str] | None,
    secret_use_allowed: bool | None = None,
) -> BundlePreflightReport:
    """Report whether *primitive* is installable, and the gaps around it.

    Runs entirely on the caller's session inside the org RLS transaction. The
    blocking ``issues`` list drives ``installable``; every other field is
    informational (see the module docstring).
    """
    issues: list[PreflightIssue] = []

    # Only a ``library_collection`` has a publish gate in the installer
    # (``_resolve_install_primitive``); a ``pipeline_template`` / legacy
    # ``workflow`` has no publish requirement and its built-in rows carry
    # ``status=None``). Mirror that type-conditional rule exactly so preflight
    # never reports an install the installer would perform.
    published = primitive.status == "published"
    publish_blocked = primitive.primitive_type == "library_collection" and not published
    if publish_blocked:
        issues.append(
            PreflightIssue(
                code="bundle_not_published",
                detail=f"Bundle '{primitive.name}' is not published (status: {primitive.status})",
            )
        )

    team_visible = install_visible_to_viewer(primitive.owner_team_id, viewer_team_id)
    if not team_visible:
        issues.append(
            PreflightIssue(
                code="bundle_not_visible",
                detail=f"Bundle '{primitive.name}' is owned by a team the caller cannot see",
            )
        )

    permission_shortfall = _permission_shortfall(role, grants)
    if secret_use_allowed is None:
        secret_use_allowed = has_effective_permission(
            role,
            grants,
            SECRET_USE_PERMISSION,
            kill_switch_eligible=False,
        )
    # Only the permission the install surfaces ENFORCE blocks: the REST
    # onboarding/batch routes and the ``install_bundle`` tool all gate on
    # ``pipeline.create``. The rest of the union stays informational (surfaced
    # in ``permission_shortfall``) so a caller who holds ``pipeline.create`` is
    # never told to be un-installable and then succeed at install.
    issues.extend(
        PreflightIssue(
            code="permission_shortfall",
            detail=f"The caller lacks the install permission '{permission_key}'",
        )
        for permission_key in permission_shortfall
        if permission_key == _ENFORCED_INSTALL_PERMISSION_KEY
    )

    flag_state = {_INSTALL_FLAG: await get_registry().resolve_flag(_INSTALL_FLAG, org_id=org_id)}

    bundle: dict[str, Any] | None = None
    if not publish_blocked:
        bundle, build_issues = await _build_preflight_bundle(session, org_id, primitive)
        issues.extend(build_issues)

    slug_collisions: list[SlugCollision] = []
    unresolvable_connector_types: list[str] = []
    pending_connector_requirements: list[dict[str, Any]] = []
    model_backend: ModelBackendRequirement | None = None
    if bundle is not None:
        (
            bundle_issues,
            slug_collisions,
            unresolvable_connector_types,
            pending_connector_requirements,
            model_backend,
        ) = await _analyze_preflight_bundle(
            session,
            org_id,
            primitive,
            bundle,
            secret_use_allowed=secret_use_allowed,
        )
        issues.extend(bundle_issues)

    already_installed = await _find_live_install_for_slug(session, org_id, primitive) is not None

    return BundlePreflightReport(
        bundle_id=primitive.id,
        bundle_slug=primitive.slug,
        bundle_name=primitive.name,
        bundle_version=primitive.version,
        installable=not issues,
        published=published,
        flag_state=flag_state,
        team_visible=team_visible,
        permission_shortfall=permission_shortfall,
        slug_collisions=slug_collisions,
        already_installed=already_installed,
        unresolvable_connector_types=unresolvable_connector_types,
        model_backend=model_backend,
        pending_connector_requirements=pending_connector_requirements,
        issues=issues,
    )


async def load_install(
    session: AsyncSession,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
) -> CollectionInstall | None:
    """Load a live (non-retired) install that belongs to *org_id*, or ``None``.

    ``session.get`` can resolve a soft-deleted row from the session identity
    map, bypassing the global filter, so the ``deleted_at`` guard is explicit
    (same rule as the install-scoped REST routes).
    """
    install = await session.get(CollectionInstall, install_id)
    if install is None or install.deleted_at is not None or install.organisation_id != org_id:
        return None
    return install


async def load_install_entities(
    session: AsyncSession,
    install_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """Return an install's entity child rows as ``{entity_type, entity_id}`` dicts.

    MUST be called inside the org-scoped transaction: the child table's RLS
    policy fails closed outside it (see ``_load_installed_entities`` in the
    routes module for the same rule).
    """
    stmt = select(CollectionInstallEntity).where(CollectionInstallEntity.install_id == install_id).order_by(CollectionInstallEntity.entity_type, CollectionInstallEntity.entity_id)
    rows = (await session.execute(stmt)).scalars().all()
    return [{"entity_type": row.entity_type, "entity_id": str(row.entity_id)} for row in rows]
