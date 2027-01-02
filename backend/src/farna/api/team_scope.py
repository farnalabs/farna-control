"""Team-scope resolvers for the RLS-parity authorization floor (ADR 038).

Each resolver loads a target row's ``owner_team_id`` and ``visibility`` so the
``require_team_membership_or_admin`` dependency can mirror the DB team-visibility
RLS policy exactly:

    (visibility = 'org' OR visibility IS NULL)
    OR (owner_team_id IS NULL)
    OR (owner_team_id IN (SELECT team_id FROM team_memberships WHERE account_id = ...))
    OR (org_role = 'admin')

Team-scoped resource set (Phase-1 floor): ``pipelines``,
``connector_instances``, ``model_backends``, ``environment_profiles``,
``library_primitives``, ``lifecycle_maps``, ``check_datasets``,
``check_suites``. Since migration ``0287_team_rls_lifecycle_checks`` all eight
tables carry a DB ``rls_team_isolation`` policy (org check + visibility matrix
+ execution-context clause), so the DB layer enforces team isolation for every
table in this registry.

DECISION (FAR-1514) — the four core-table resolvers are INTENTIONALLY UNWIRED
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
``resolve_connector_team_scope``, ``resolve_model_backend_team_scope``,
``resolve_environment_profile_team_scope`` and
``resolve_library_primitive_team_scope`` are registered in
``TEAM_SCOPED_RESOLVERS`` (the registry is complete and the architecture test
pins that) but are deliberately NOT attached to any route dependency. Their
tables are enforced by DB RLS alone: ``rls_team_isolation`` has been the sole
policy on ``connector_instances`` / ``model_backends`` /
``environment_profiles`` since 0110/0124 and on ``library_primitives`` since
0109/0124, and the request-time session (``set_rls_org`` + ``set_rls_user_context``
run inside the route's own transaction) already executes under that policy, so a
non-member's row read 404s before any handler code runs.

Do NOT "finish the sweep" by wiring these four: the extra dependency would be
redundant defence-in-depth, not a gap-fill, and every wired route adds a second
transaction + membership query per request. The routes that DO carry the
request-time gate are the ones whose DB policy was missing it — ``pipelines``
(since the ADR 038 sweep) and, since FAR-1514, ``lifecycle_maps`` — plus the
check routes (FAR-947). ``lifecycle_maps`` needed BOTH layers: before 0287 it
had only strict org RLS, so the membership gate here was its only team
enforcement.

``runs`` has ``owner_team_id`` but no ``visibility`` column and only org RLS.
Run access is derived from pipeline access (ADR 038): a run executes with the
pipeline owner's authority, so org-role callers stay on the org-role floor.
A team-scoped API key's hard team boundary is nonetheless a SECURITY control
on every run surface: the routes apply it explicitly with the shared
``run_effective_owner_team_id`` resolver, which resolves a pre-stamp (NULL)
run owner through a TEAM-BLIND pipeline read so a team-private pipeline hidden
by ``rls_team_isolation`` cannot fail the boundary open.  For ``trigger_run``
(POST /runs), the pipeline_id in the **request body** is read by a body resolver.

The matrix mapping each team-scoped route to its ``owner_team_id`` source is the
PR B deliverable; this module builds the MECHANISM and the pipeline resolver.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.run_scope import team_boundary_blocked
from farna.db.models.agent import Agent
from farna.db.models.check_dataset import CheckDataset
from farna.db.models.check_suite import CheckSuite
from farna.db.models.composite_template import CompositeTemplate
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.external_agent import ExternalAgent
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.lifecycle_map import LifecycleMap
from farna.db.models.mcp_server import McpServer
from farna.db.models.model_backend import ModelBackend
from farna.db.models.parameter_schema import ParameterSchema
from farna.db.models.pipeline import Pipeline
from farna.db.models.schema import Schema
from farna.db.models.snippet import Snippet
from farna.db.models.system_map import SystemMap
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.db.models.trigger import Trigger
from farna.db.models.workspace import Workspace

_MSG_NOT_TEAM_MEMBER = "Not a member of the team that owns this resource"

#: Machine-readable code for a credential that presents a team boundary and
#: reaches a resource owned by a different team (FAR-2781). It is the SAME code
#: the MCP surface emits (``mcp_server._team_scope_error``), so both surfaces
#: name the refusal identically. REST raises it in the ``{"error": ...}`` detail
#: shape ``problem_from_http_exception`` lifts onto the ProblemDetail ``code``
#: extension member, so clients can branch on the code, not the prose.
TEAM_BOUNDARY_VIOLATION_CODE = "team_boundary_violation"


class TeamBoundaryViolationError(HTTPException):
    """The typed 403 for a credential outside its own team boundary (FAR-2781).

    A SUBCLASS of ``HTTPException`` on purpose: every existing handler of the
    base class (route error mapping, ``problem_from_http_exception``) keeps
    catching it unchanged, so REST behaviour is identical to the plain exception
    the boundary used to raise. The distinct type exists so a surface that maps
    HTTP failures to its own envelope can recognise the boundary STRUCTURALLY —
    catching this class rather than string-matching a message (FAR-2880).
    """


def _principal_team_scope_violation(principal_team_id: uuid.UUID, owner_team_id: uuid.UUID) -> HTTPException:
    """Build the typed 403 for a credential outside its team boundary."""
    return TeamBoundaryViolationError(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error": TEAM_BOUNDARY_VIOLATION_CODE,
            "detail": (f"This credential is scoped to team {principal_team_id} and cannot access resources owned by team {owner_team_id}"),
        },
    )


def enforce_principal_team_scope(
    principal: Any,
    owner_team_id: uuid.UUID | None,
) -> bool:
    """Apply a credential's OWN team boundary to *owner_team_id* (FAR-2781).

    The team gate's owner-membership checks (``validate_owner_team_for_create``
    and ``validate_team_transition_for_update``) answer "is the key OWNER a
    member of the target team?". They do NOT answer "is the CREDENTIAL confined
    to that team?" — a team-A-scoped API key whose owner also belongs to team B
    would pass the membership check and create or re-scope a team-B resource.
    This function supplies that missing decision.

    It is the single chokepoint the shared owner-membership validators (and the
    sibling pipeline transition helper) call FIRST, before any org-role admin
    bypass, so a team-scoped credential can never be widened by holding — or
    acting through an account that holds — org admin.

    The predicate is the repository's existing boundary predicate
    (``api.run_scope.team_boundary_blocked``), the same one behind
    ``evaluate_team_gate``'s ``team_key_id`` arm and the MCP per-row guards, so
    the three surfaces cannot drift. Its semantics are reused verbatim:

    * an unbound credential (``principal.team_id`` is ``None`` — a browser JWT,
      an org-wide ``mk_`` key, a user-scoped key) is never blocked; returns
      ``False`` so the caller keeps the owner-membership matrix;
    * an org-level resource (``owner_team_id is None``) stays visible to every
      team-scoped credential;
    * a team-scoped credential touching another team's owned resource raises a
      typed 403 and returns ``True`` on the permitted path so the caller knows
      the credential's scope — not the owner's memberships — is the authority.

    Returns ``True`` when the principal carries a team boundary (whether it was
    permitted here), ``False`` when it does not.
    """
    principal_team_id: uuid.UUID | None = getattr(principal, "team_id", None)
    if principal_team_id is None:
        return False
    if team_boundary_blocked(principal_team_id, owner_team_id):
        raise _principal_team_scope_violation(principal_team_id, cast(uuid.UUID, owner_team_id))
    return True


@dataclass(frozen=True)
class TeamScopedResource:
    """The RLS-relevant fields of a team-scoped row, resolved by a provider."""

    owner_team_id: uuid.UUID | None
    visibility: str | None


TeamScopeProvider = Callable[[Request, AsyncSession], Awaitable[TeamScopedResource | None]]


@dataclass(frozen=True)
class TeamGateDenial:
    """A resolved team-gate denial, surfaced kind-first so each caller maps it
    to its own error idiom.

    ``kind`` is one of: ``not_found`` (row absent or soft-deleted — REST maps
    to 404, MCP to a ``pipeline_not_found`` envelope), ``boundary`` (a
    team-scoped key touching another team's resource — both map to a
    team-boundary message), ``membership`` (a user principal with no
    membership in the owning team of a team-private row — REST 403, MCP a
    ``team_boundary_violation`` envelope). Every field is fail-closed: the
    evaluator never returns None for a state it cannot resolve.
    """

    kind: Literal["not_found", "boundary", "membership"]
    status_code: int
    detail: str
    owner_team_id: uuid.UUID | None = None


async def evaluate_team_gate(
    session: AsyncSession,
    *,
    row_present: bool = True,
    owner_team_id: uuid.UUID | None = None,
    visibility: str | None = None,
    account_id: uuid.UUID | None = None,
    org_role: str | None = None,
    team_key_id: uuid.UUID | None = None,
) -> TeamGateDenial | None:
    """The single-sourced team-gate matrix (RLS parity, FAR-1513).

    One body for the REST ``require_team_membership_or_admin`` dependency and
    the MCP per-row trigger guards so the visibility/membership matrix cannot
    drift:

    1. absent row → ``not_found`` (must be evaluated FIRST — a missing row
       denies before any principal rule can allow it);
    2. ``org_role == 'admin'`` → allowed (RLS parity: the org-admin sees every
       team-scoped row);
    3. non-team-private rows (``visibility`` org/NULL or no owning team) →
       allowed (org-role floor enforced separately by the route's permission
       dependency);
    4. team-private: a team-scoped key is bounded to its own team
       (``boundary`` denial when the owner differs — note this is the REST
       semantic, evaluated ONLY on team-private rows; MCP bounds keys on any
       owned row before calling this evaluator and passes ``team_key_id=None``);
    5. team-private: a user principal must hold a membership row in the owning
       team (``membership`` denial), and an unset user identity denies — it
       cannot prove membership (fail closed, mirroring the RLS unknown-user
       posture and the KeyError-cannot-pass soft-delete guard).
    """
    if not row_present:
        return TeamGateDenial(
            kind="not_found",
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resource not found",
        )
    if org_role == "admin":
        return None
    is_team_private = visibility not in ("org", None)
    if not is_team_private or owner_team_id is None:
        return None
    if team_key_id is not None:
        if owner_team_id == team_key_id:
            return None
        return TeamGateDenial(
            kind="boundary",
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(f"This API key is scoped to team {team_key_id} and cannot access resources owned by team {owner_team_id}"),
            owner_team_id=owner_team_id,
        )
    if account_id is None:
        return TeamGateDenial(
            kind="membership",
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_NOT_TEAM_MEMBER,
            owner_team_id=owner_team_id,
        )
    is_member = await team_membership_exists(session, account_id=account_id, team_id=owner_team_id)
    if not is_member:
        return TeamGateDenial(
            kind="membership",
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MSG_NOT_TEAM_MEMBER,
            owner_team_id=owner_team_id,
        )
    return None


async def team_membership_exists(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    team_id: uuid.UUID,
) -> bool:
    """Return True if ``account_id`` holds ANY membership row in ``team_id``.

    Mirrors the RLS ``owner_team_id IN (SELECT team_id FROM team_memberships
    WHERE account_id = ...)`` clause — any team role qualifies.
    """
    result = await session.execute(
        select(TeamMembership.id).where(
            TeamMembership.team_id == team_id,
            TeamMembership.account_id == account_id,
        )
    )
    return result.first() is not None


async def enforce_run_start_team_gate(
    session: AsyncSession,
    principal: Any,
    pipeline_id: uuid.UUID,
) -> None:
    """Apply the new-run team check to a route that starts or resumes a run (FAR-2910).

    For routes that name the pipeline indirectly (through a run, a variant
    group, a feedback record or a trigger), so the request-time dependency of
    ``POST /runs`` cannot resolve it.  The decision and error contract are the
    ones that route applies: ``evaluate_team_gate`` on the pipeline's CURRENT
    owner and visibility, then the credential's own team boundary
    (:func:`enforce_principal_team_scope`).

    Call it inside the route's transaction with ``set_rls_org`` and
    ``set_rls_user_context`` already applied.  The read is caller-facing, so a
    pipeline the caller's session cannot see answers the gate's 404.  A
    soft-deleted pipeline is still resolved: refusing a NEW run on one belongs
    to the ``create_run`` state gate (409), and an in-flight run on one remains
    recoverable by those who pass this check.
    """
    stmt = select(Pipeline.owner_team_id, Pipeline.visibility).where(Pipeline.id == pipeline_id, Pipeline.organisation_id == principal.organisation_id).execution_options(include_deleted=True)
    row = (await session.execute(stmt)).first()
    owner_team_id: uuid.UUID | None = row[0] if row is not None else None
    denial = await evaluate_team_gate(
        session,
        row_present=row is not None,
        owner_team_id=owner_team_id,
        visibility=row[1] if row is not None else None,
        account_id=principal.account_id,
        org_role=principal.org_role,
        team_key_id=getattr(principal, "team_id", None),
    )
    if denial is not None:
        raise HTTPException(status_code=denial.status_code, detail=denial.detail)
    enforce_principal_team_scope(principal, owner_team_id)


def team_scope_resolver(model: type[Any], *, path_param: str) -> TeamScopeProvider:
    """Build a resolver that loads ``owner_team_id``/``visibility`` by ID.

    The resolver reads the resource id from ``request.path_params[path_param]``
    and selects the row from ``model``. A missing row returns ``None`` so the
    dependency raises 404 (the route would 404 on the same id anyway). Callers
    must run this inside a transaction with ``set_rls_org``/``set_rls_user_context``
    active — the ``require_team_membership_or_admin`` dependency does this.
    """

    async def _resolve(request: Request, session: AsyncSession) -> TeamScopedResource | None:
        raw = request.path_params.get(path_param)
        if raw is None:
            return None
        try:
            obj_id = uuid.UUID(str(raw))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {path_param} path parameter",
            ) from None
        stmt = select(model.owner_team_id, model.visibility).where(model.id == obj_id)
        if hasattr(model, "deleted_at"):
            stmt = stmt.where(model.deleted_at.is_(None))
        result = await session.execute(stmt)
        row = result.first()
        if row is None:
            return None
        return TeamScopedResource(owner_team_id=row[0], visibility=row[1])

    return _resolve


# Pipeline is the primary, most security-relevant team-scoped surface.
resolve_pipeline_team_scope = team_scope_resolver(Pipeline, path_param="pipeline_id")

# Pattern instantiations for the remaining team-scoped tables. Each is wired by
# PR B once its routes are swept; the resolver mechanism is identical.
resolve_connector_team_scope = team_scope_resolver(ConnectorInstance, path_param="connector_id")
resolve_model_backend_team_scope = team_scope_resolver(ModelBackend, path_param="backend_id")
resolve_environment_profile_team_scope = team_scope_resolver(EnvironmentProfile, path_param="profile_id")
resolve_library_primitive_team_scope = team_scope_resolver(LibraryPrimitive, path_param="primitive_id")
resolve_lifecycle_map_team_scope = team_scope_resolver(LifecycleMap, path_param="lifecycle_map_id")
resolve_check_dataset_team_scope = team_scope_resolver(CheckDataset, path_param="dataset_id")
resolve_check_suite_team_scope = team_scope_resolver(CheckSuite, path_param="suite_id")
# FAR-1692 registries: registered for registry completeness (the architecture
# test requires every visibility model to be present), enforced by DB RLS
# (``rls_team_isolation``, migration 0314) — not route-wired, the same
# DB-RLS-only posture as the core tables (FAR-1514).
resolve_external_agent_team_scope = team_scope_resolver(ExternalAgent, path_param="agent_id")
resolve_mcp_server_team_scope = team_scope_resolver(McpServer, path_param="server_id")
# FAR-2236 System Maps: ``system_maps`` carries the visibility pair and its own
# ``rls_team_isolation`` policy (migration 0341), so it is registered for
# registry completeness and enforced by DB RLS alone — the same DB-RLS-only
# posture as the core tables (FAR-1514) and the FAR-1692 registries.
resolve_system_map_team_scope = team_scope_resolver(SystemMap, path_param="map_id")
resolve_parameter_schema_team_scope = team_scope_resolver(ParameterSchema, path_param="schema_id")
resolve_composite_template_team_scope = team_scope_resolver(CompositeTemplate, path_param="template_id")
# FAR-3678: Workspace grouping container (ADR 077 §1). Resolver registered for
# registry completeness and wired on the workspace get/update/delete routes.
resolve_workspace_team_scope = team_scope_resolver(Workspace, path_param="workspace_id")
resolve_agent_team_scope = team_scope_resolver(Agent, path_param="agent_id")
resolve_schema_team_scope = team_scope_resolver(Schema, path_param="schema_id")
resolve_snippet_team_scope = team_scope_resolver(Snippet, path_param="snippet_id")


async def resolve_trigger_run_team_scope(
    request: Request,
    session: AsyncSession,
) -> TeamScopedResource | None:
    """Resolve team scope from the pipeline_id in a trigger_run request body.

    Unlike path-param resolvers, this reads ``pipeline_id`` from the JSON body
    (a Pydantic model that FastAPI has already validated).  The body is parsed
    lazily only when this resolver runs, avoiding an extra dependency-layer read.
    """
    import json as _json

    try:
        raw_body = await request.body()
        body = _json.loads(raw_body) if raw_body else {}
    except Exception:
        return None
    raw_pid = body.get("pipeline_id")
    if raw_pid is None:
        return None
    try:
        obj_id = uuid.UUID(str(raw_pid))
    except (ValueError, TypeError):
        return None
    stmt = select(Pipeline.owner_team_id, Pipeline.visibility).where(Pipeline.id == obj_id)
    if hasattr(Pipeline, "deleted_at"):
        stmt = stmt.where(Pipeline.deleted_at.is_(None))
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        return None
    return TeamScopedResource(owner_team_id=row[0], visibility=row[1])


async def resolve_trigger_team_scope(
    request: Request,
    session: AsyncSession,
) -> TeamScopedResource | None:
    """Resolve team scope from a ``trigger_id`` path param via its owning pipeline.

    FAR-1513: trigger rows carry no team columns of their own, so a trigger's
    access derives from its parent pipeline (same derivation as ``runs``,
    ADR 038). The INNER JOIN to ``pipelines`` gives RLS parity for free: when
    the caller cannot see the pipeline (team-private, non-member), the SELECT
    returns no row and the dependency raises 404 — the documented runs-gate
    behaviour. Runs inside the dependency's ``set_rls_org`` transaction, so
    cross-org rows are already filtered.

    A soft-deleted PIPELINE denies (row filtered → 404); a soft-deleted
    TRIGGER still resolves so ``POST /triggers/{id}/restore`` reaches the
    gate (a team-private trigger must not become restorable by being deleted).
    The SELECT opts out of the global soft-delete auto-filter with the
    documented ``execution_options(include_deleted=True)`` equivalent form -
    without it the ``Trigger``-join side silently drops soft-deleted rows
    and restore 404s before the gate runs. The pipeline side is still
    deleted-filtered by the explicit ``Pipeline.deleted_at.is_(None)``
    predicate.

    Denial-naming divergence (FAR-1513 QA note): naming a row is per-consumer.
    REST routes surface this resolver's missing row as the flat 404
    ("Resource not found") — the endpoint would 404 on the same id anyway.
    MCP trigger tools surface the SAME hidden-row state as a
    ``pipeline_not_found`` envelope and re-evaluate hidden rows through the
    team-blind read (``pipeline_team_scope_team_blind``) before denying, so
    the two surfaces coincide on ALLOW/DENY but not on the denial's name.
    Do not "reconcile" them by moving MCP to REST's detail string — the MCP
    envelope names are the established client contract.
    """
    raw = request.path_params.get("trigger_id")
    if raw is None:
        return None
    try:
        trigger_id = uuid.UUID(str(raw))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid trigger_id path parameter",
        ) from None
    stmt = select(Pipeline.owner_team_id, Pipeline.visibility).join(Trigger, Trigger.pipeline_id == Pipeline.id).where(Trigger.id == trigger_id).execution_options(include_deleted=True).where(Pipeline.deleted_at.is_(None))
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        return None
    return TeamScopedResource(owner_team_id=row[0], visibility=row[1])


# The team-scoped resource set (ADR 047 DECISION 2, extended by ADR 038).
# ``runs`` is deliberately absent from the path-param resolvers: it has
# ``owner_team_id`` but no ``visibility`` column and strict org RLS, so it
# stays on the org-role floor only (RLS parity). ``check_suite_run`` and
# ``journey`` are derived entities (ADR 038 Decision §5) that stay on the
# org-role floor — their parent's team gate controls access.  The
# trigger_run body resolver is wired separately via
# ``require_team_membership_or_admin_any_credential``.
TEAM_SCOPED_RESOLVERS: dict[str, TeamScopeProvider] = {
    "pipelines": resolve_pipeline_team_scope,
    "connector_instances": resolve_connector_team_scope,
    "model_backends": resolve_model_backend_team_scope,
    "environment_profiles": resolve_environment_profile_team_scope,
    "library_primitives": resolve_library_primitive_team_scope,
    "lifecycle_maps": resolve_lifecycle_map_team_scope,
    "check_datasets": resolve_check_dataset_team_scope,
    "check_suites": resolve_check_suite_team_scope,
    "external_agents": resolve_external_agent_team_scope,
    "mcp_servers": resolve_mcp_server_team_scope,
    "system_maps": resolve_system_map_team_scope,
    "workspaces": resolve_workspace_team_scope,
    "agents": resolve_agent_team_scope,
    "schemas": resolve_schema_team_scope,
    "snippets": resolve_snippet_team_scope,
    "parameter_schemas": resolve_parameter_schema_team_scope,
    "composite_templates": resolve_composite_template_team_scope,
}

_CREATE_DENIAL_DETAIL = "Cannot assign a resource to a team you are not a member of"
_FOREIGN_ORG_DETAIL = "Team {team_id} not found in this organisation."


async def validate_owner_team_for_create(
    session: AsyncSession,
    principal: Any,
    owner_team_id: uuid.UUID | None,
) -> None:
    """Validate the owner-team ASSIGNMENT on a CREATE path (owner eligibility).

    This is an owner-ELIGIBILITY check, NOT a credential-scope check: it answers
    "may this caller assign a resource to *owner_team_id*?" (the team exists in
    the caller's organisation and, for a user principal, the caller belongs to
    it). The credential's own team boundary is a DIFFERENT decision and is
    enforced FIRST below by :func:`enforce_principal_team_scope` (FAR-2781);
    do not treat passing this function alone as proof the credential is
    confined to a team.

    The PATCH/import paths enforce the team gate
    (``require_team_membership_or_admin`` / ``_validate_owner_team``), but CREATE
    and copy endpoints persisted the raw client value (issue #1793): an operator
    could mint team-private resources owned by a foreign-org or non-existent
    team, or hand a resource to a team they don't belong to. Fail CLOSED:

    1. the credential's own team boundary is checked FIRST — before the
       org-role admin bypass — so a team-A-scoped credential can never be
       widened by an org-admin role (FAR-2781);
    2. the team must exist in the caller's organisation (404 otherwise — even
       for admins, so a typo/probe is never silently persisted);
    3. a team-scoped credential that passed (1) is confined to its own team:
       its boundary, not the key owner's membership rows, is the authority;
    4. otherwise non-admin callers must hold a membership row in that team
       (403), mirroring the PATCH ownership-reassignment rule.
    """
    # FAR-2781: the credential boundary is decided FIRST. Keep this before the
    # ``org_role == "admin"`` return below — a team-A-scoped credential held by
    # an org admin must still be refused for team B.
    team_scoped = enforce_principal_team_scope(principal, owner_team_id)
    if owner_team_id is None:
        return
    result = await session.execute(
        select(Team.id).where(
            Team.id == owner_team_id,
            Team.organisation_id == principal.organisation_id,
            Team.deleted_at.is_(None),
        )
    )
    if result.first() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_FOREIGN_ORG_DETAIL.format(team_id=owner_team_id),
        )
    if team_scoped:
        # The credential is confined to its own team; the key OWNER's
        # memberships are irrelevant (the MCP boundary semantics).
        return
    org_role = getattr(principal, "org_role", None)
    if org_role == "admin":
        return
    is_member = await team_membership_exists(
        session,
        account_id=principal.account_id,
        team_id=owner_team_id,
    )
    if not is_member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_CREATE_DENIAL_DETAIL)


async def _assert_team_exists_in_org(
    session: AsyncSession,
    principal: Any,
    team_id: uuid.UUID,
) -> None:
    """404 unless *team_id* is a live team in the caller's organisation."""
    exists = await session.execute(
        select(Team.id).where(
            Team.id == team_id,
            Team.organisation_id == principal.organisation_id,
            Team.deleted_at.is_(None),
        )
    )
    if exists.first() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_FOREIGN_ORG_DETAIL.format(team_id=team_id),
        )


async def _assert_new_team_exists(
    session: AsyncSession,
    principal: Any,
    new_team: uuid.UUID | None,
    current_team: uuid.UUID | None,
) -> None:
    """Validate a NEW owner team that differs from the current one, if any."""
    if new_team is None or new_team == current_team:
        return
    await _assert_team_exists_in_org(session, principal, new_team)


def _assert_team_visibility_has_owner(
    new_visibility: str | None,
    new_owner_team_id: uuid.UUID | None,
    requires_owner_team: bool,
) -> None:
    """422 when a team-visibility assignment carries no owner team."""
    if new_visibility == "team" and requires_owner_team and new_owner_team_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="owner_team_id is required when visibility is 'team'",
        )


async def _assert_reassignment_to_team_allowed(
    session: AsyncSession,
    principal: Any,
    new_team: uuid.UUID | None,
    current_team: uuid.UUID | None,
) -> None:
    """A non-admin may only reassign to a team they belong to (404/403)."""
    if new_team is None or new_team == current_team:
        return
    await _assert_team_exists_in_org(session, principal, new_team)
    is_member = await team_membership_exists(session, account_id=principal.account_id, team_id=new_team)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot reassign a resource to a team you are not a member of",
        )


async def validate_team_transition_for_update(
    session: AsyncSession,
    principal: Any,
    *,
    current_owner_team_id: uuid.UUID | None,
    current_visibility: str | None,
    new_owner_team_id: uuid.UUID | None,
    new_visibility: str | None,
    requires_owner_team_for_team_visibility: bool = True,
) -> None:
    """Mirror the PATCH team gate (``_assert_team_transition_allowed``) generically.

    Guards an UPDATE that changes ``visibility`` and/or ``owner_team_id``.
    FAR-2781: the credential's OWN team boundary is decided FIRST, on the
    CURRENT and the NEW owner team, before the input invariant and before the
    org-admin bypass — a team-A-scoped credential can never be widened by an
    org-admin role. A team-scoped credential that passed the boundary is
    confined to its own team (its boundary, not the key owner's memberships, is
    the authority), with the same org-level allowance as
    :func:`enforce_principal_team_scope`. For an unbound credential the
    behaviour is unchanged: org-admins bypass membership checks; non-admins must
    be members of the CURRENT team (when the resource is team-private) and of
    any NEW owner team they reassign the resource to. A ``visibility='team'``
    assignment without an owner team is rejected (422). The NEW owner team must
    exist in the caller's organisation (404, fail closed — zero create/edit
    bypass parity with :func:`validate_owner_team_for_create`).
    """
    # FAR-2781: credential boundary FIRST — before the 422 and before the admin
    # bypass below.
    team_scoped = enforce_principal_team_scope(principal, current_owner_team_id)
    if team_scoped and new_owner_team_id is not None and new_owner_team_id != current_owner_team_id:
        enforce_principal_team_scope(principal, new_owner_team_id)
    _assert_team_visibility_has_owner(new_visibility, new_owner_team_id, requires_owner_team_for_team_visibility)
    if team_scoped:
        # The credential is confined to its own team. A new owner team it may
        # take (its own) necessarily exists; an org-level (None) owner stays
        # allowed, matching the shared boundary predicate.
        await _assert_new_team_exists(session, principal, new_owner_team_id, current_owner_team_id)
        return
    if getattr(principal, "org_role", None) == "admin":
        return

    # Current-team gate when the resource is team-private (mirrors pipelines'
    # `_assert_team_transition_allowed`).
    is_team_private = current_visibility not in ("org", None) and current_owner_team_id is not None
    if current_owner_team_id is not None and is_team_private:
        is_member = await team_membership_exists(session, account_id=principal.account_id, team_id=current_owner_team_id)
        if not is_member:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=_MSG_NOT_TEAM_MEMBER,
            )

    await _assert_reassignment_to_team_allowed(session, principal, new_owner_team_id, current_owner_team_id)
