"""EnvironmentProfile CRUD + sandbox test REST API (v1)."""

import asyncio
import json
import logging
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import (
    MSG_DATABASE_ERROR_OCCURRED_PLEASE,
    MSG_ENVIRONMENT_PROFILE_NOT_FOUND,
    MSG_FEATURE_NOT_AVAILABLE,
    MSG_UNEXPECTED_ERROR,
)
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import get_db_session, require_feature, require_permission
from farna.api.pagination_params import validate_page
from farna.api.team_scope import (
    validate_owner_team_for_create,
    validate_team_transition_for_update,
)
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.composition_root.execution_environment import execution_environment_refusal_message
from farna.composition_root.installation import mint_installation_bindings
from farna.core.agent_validation import validate_profile_capability_tokens
from farna.core.air_gap import (
    air_gap_provider_type_filter,
    is_air_gap_mode_enabled,
    provider_type_is_air_gap_capable,
)
from farna.core.audit_coverage import audited
from farna.core.egress_broker import EgressBrokerError
from farna.core.egress_mediation import docker_tier_is_mediated
from farna.core.runtime_provider import build_hub
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.core.runtime_provider.process_sandbox import (
    LocalSandboxConfigError,
    SandboxExecutorUnavailableError,
    discover_executor,
    local_unsupported_controls,
    require_local_sandbox_setting,
)
from farna.core.secret_use import (
    SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
    actor_from_principal,
    enforce_environment_profile_secret_use,
    enforce_secret_use,
    environment_profile_secret_bindings,
    profile_delivery_digest,
    record_secret_ref_stamps,
)
from farna.core.team_visibility import (
    ENVIRONMENT_PROFILE_BINDING_TEAM_MISMATCH,
    environment_profile_team_mismatch,
)
from farna.core.workspace_selection import (
    WorkspaceSelectionRefusedError,
    build_workspace_audit_payload,
    emit_workspace_mount_audit,
    reject_unsupported_workspace_selection,
    resolve_selected_workspace,
    validate_profile_workspace_selection,
)
from farna.db.bundled_runner_template import TEMPLATE_CONFIG_JSON
from farna.db.crud.environment_profile import (
    EnvironmentProfileInUseError,
    collect_environment_profile_references,
    create_environment_profile,
    find_environment_profile_references,
    get_environment_profile,
    list_environment_profiles,
    restore_environment_profile,
    soft_delete_environment_profile,
    update_environment_profile,
)
from farna.db.crud.team_scope import team_blind_org_scope
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.models.environment_profile import PROVIDER_TYPES, EnvironmentProfile
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.db.soft_delete import include_soft_deleted
from farna.ports import BindingRefusedError, UnboundSlotError
from farna.util import WorkspaceNetworkValidationError
from farna.util.uuid import coerce_uuid

_CODE_ENVIRONMENT_PROFILES_CREATE_PROFILE = "environment_profiles.create_profile"
_CODE_ENVIRONMENT_PROFILES_UPDATE_PROFILE = "environment_profiles.update_profile"
_CODE_ENVIRONMENT_PROFILES_TEST_PROFILE = "environment_profiles.test_profile"

_CODE_ENVIRONMENT_PROFILES_LIST_PROFILES = "environment_profiles.list_profiles"
_CODE_ENVIRONMENT_PROFILES_GET_PROFILE = "environment_profiles.get_profile"
_CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE = "environment_profiles.delete_profile"
_CODE_ENVIRONMENT_PROFILES_RESTORE_PROFILE = "environment_profiles.restore_profile"
_PROFILE_CREATE_PERMISSION = "environment_profile.create"
_PIPELINE_NODE_REF_PREFIX = "pipeline_node:"


_log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/environment-profiles",
    tags=["environment-profiles"],
    dependencies=[require_feature("environment_profiles")],
)


def _get_hub() -> RuntimeProviderHub:
    """Build a fresh RuntimeProviderHub via the factory.

    Hubs are cheap, stateless, and never cached process-globally (ADR 029):
    the E2B provider is auto-registered when ``FARNA_CONTROL_E2B_API_KEY`` is set
    (env var or runtime override) and the Docker Runner provider when a
    Runner/Docker endpoint variable is set — adding the key post-deployment
    (or setting its runtime override) and rebuilding the hub is enough to
    switch from local to sandboxed execution.
    """
    return build_hub()


# Provider_type request validation derives from the model's PROVIDER_TYPES
# constant (FAR-595) — the CHECK constraint, this pattern, and the vocabulary
# scanner test all share one source of truth.
_PROVIDER_TYPE_VOCABULARY = tuple(sorted(PROVIDER_TYPES))
_PROVIDER_TYPE_PATTERN = "^(" + "|".join(_PROVIDER_TYPE_VOCABULARY) + ")$"

_PROFILE_TYPE_HELP = f"One of: {', '.join(_PROVIDER_TYPE_VOCABULARY)} (the provider_type vocabulary)."


def _assert_local_profile_config(
    provider_type: str | None,
    config_json: dict[str, Any] | None,
    network_policy: str | None,
) -> None:
    """FAR-3279: a ``local`` profile cannot be created/saved without an OS sandbox.

    The local runner is OS-sandboxed only, so an explicit
    ``config_json.sandbox.engine = "mxc"`` is mandatory. An isolation control the
    OS sandbox cannot enforce (a selective egress allowlist) is refused here too,
    never silently dropped. Both raise :class:`ValueError`, which the create/
    update routes already map to a 422 user-input error.
    """
    if (provider_type or "").strip().lower() != "local":
        return
    require_local_sandbox_setting(config_json)
    unsupported = local_unsupported_controls(config_json, network_policy)
    if unsupported is not None:
        raise ValueError(f"The OS-sandboxed local runner cannot enforce {unsupported} on this host. Choose a network policy of 'none' or 'outbound', or use a Docker or Kubernetes profile for a selective allowlist.")


def _is_local_provider_type(provider_type: str | None) -> bool:
    return (provider_type or "").strip().lower() == "local"


class ProfileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    workspace_id: uuid.UUID | None = Field(None, description="Workspace this environment profile belongs to (required).")
    description: str | None = Field(None, max_length=2000)
    provider_type: str = Field(
        ...,
        pattern=_PROVIDER_TYPE_PATTERN,
        description=_PROFILE_TYPE_HELP,
    )
    image_ref: str | None = Field(None, min_length=1, max_length=500)
    capabilities: list[str] = Field(default_factory=list)
    max_node_seconds: int = Field(
        default=3300,
        ge=60,
        le=604800,
        description="Provider wall-clock capability; read-only for operators",
    )
    config_json: dict[str, Any] = Field(default_factory=dict)
    network_policy: str = Field(default="outbound")
    initialisation_strategy: str = Field(default="git_clone")
    secret_refs: list[str] = Field(default_factory=list)
    persistence_policy: str = Field(default="ephemeral")
    owner_team_id: uuid.UUID | None = None
    visibility: str = Field(default="org")


class ProfileUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    provider_type: str | None = Field(
        None,
        pattern=_PROVIDER_TYPE_PATTERN,
        description=_PROFILE_TYPE_HELP,
    )
    image_ref: str | None = Field(None, min_length=1, max_length=500)
    capabilities: list[str] | None = None
    max_node_seconds: int | None = Field(default=None, ge=60, le=604800)
    config_json: dict[str, Any] | None = None
    network_policy: str | None = None
    initialisation_strategy: str | None = None
    secret_refs: list[str] | None = None
    persistence_policy: str | None = None
    owner_team_id: uuid.UUID | None = None
    visibility: str | None = None


class ProfileResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    description: str | None = None
    provider_type: str
    image_ref: str | None = None
    capabilities: list[str]
    max_node_seconds: int
    config_json: dict[str, Any]
    network_policy: str
    initialisation_strategy: str
    secret_refs: list[str]
    persistence_policy: str
    status: str
    owner_team_id: uuid.UUID | None = None
    visibility: str
    workspace_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class ProfileListResponse(BaseModel):
    items: list[ProfileResponse]
    total: int
    page: int
    page_size: int


def _to_response(p: EnvironmentProfile) -> ProfileResponse:
    return ProfileResponse(
        id=p.id,
        organisation_id=p.organisation_id,
        name=p.name,
        description=p.description,
        provider_type=p.provider_type,
        image_ref=p.image_ref,
        capabilities=p.capabilities_json,
        max_node_seconds=p.max_node_seconds,
        config_json=p.config_json,
        network_policy=p.network_policy,
        initialisation_strategy=p.initialisation_strategy,
        secret_refs=p.secret_refs_json,
        persistence_policy=p.persistence_policy,
        status=p.status,
        owner_team_id=p.owner_team_id,
        visibility=p.visibility,
        workspace_id=p.workspace_id,
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


@router.get("")
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_LIST_PROFILES)
async def list_profiles(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    workspace_id: uuid.UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("environment_profile.list"),
) -> ProfileListResponse:
    validate_page(page)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            if workspace_id is not None:
                await require_workspace_open(
                    session,
                    workspace_id=workspace_id,
                    org_id=principal.organisation_id,
                    account_id=principal.account_id,
                    org_role=principal.org_role,
                )
            # FAR-1784: when air-gap mode is on, only in-perimeter substrates are
            # listed. The allowlist rides the CRUD query (before pagination) so
            # ``total`` and the page agree; ``None`` off-mode leaves the listing
            # byte-identical to before.
            result = await list_environment_profiles(
                session,
                org_id=principal.organisation_id,
                page=page,
                page_size=page_size,
                provider_types=air_gap_provider_type_filter(),
                workspace_id=workspace_id,
            )
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_LIST_PROFILES)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_ENVIRONMENT_PROFILES_LIST_PROFILES)
        _log.exception(_CODE_ENVIRONMENT_PROFILES_LIST_PROFILES)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error listing environment profiles: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    return ProfileListResponse(
        items=[_to_response(p) for p in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("environment_profile_created", "environment_profile", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_CREATE_PROFILE)
async def create_profile(
    req: ProfileCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PROFILE_CREATE_PERMISSION),
) -> ProfileResponse:
    workspace_id = require_workspace_id(req.workspace_id)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await require_workspace_open(
                session,
                workspace_id=workspace_id,
                org_id=principal.organisation_id,
                account_id=principal.account_id,
                org_role=principal.org_role,
            )
            # FAR-3279: a `local` profile is OS-sandboxed only — it must declare
            # config_json.sandbox.engine = "mxc" (and no unsupported control).
            # An OMITTED network_policy for a local profile is DENY, never the
            # schema-wide "outbound" default: only an explicitly supplied
            # "outbound" opts in to egress (distinguished via model_fields_set).
            network_policy = req.network_policy
            if _is_local_provider_type(req.provider_type) and "network_policy" not in req.model_fields_set:
                network_policy = "none"
            _assert_local_profile_config(req.provider_type, req.config_json, network_policy)
            await validate_profile_workspace_selection(
                session,
                org_id=principal.organisation_id,
                profile_config=req.config_json,
                provider_type=req.provider_type,
            )
            validate_profile_capability_tokens(req.capabilities, subject=f"environment profile '{req.name}'")
            incoming_profile = {
                "provider_type": req.provider_type,
                "image_ref": req.image_ref,
                "config_json": req.config_json,
                "network_policy": network_policy,
                "initialisation_strategy": req.initialisation_strategy,
                "capabilities_json": list(req.capabilities or []),
            }
            incoming_bindings = environment_profile_secret_bindings(req.secret_refs, delivery_digest=profile_delivery_digest({**incoming_profile, "id": ""}))
            if incoming_bindings:
                await enforce_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                    operation=_PROFILE_CREATE_PERMISSION,
                    resource_type="environment_profile",
                    resource_id=None,
                    incoming=incoming_bindings,
                    stored=set(),
                    is_new_resource=True,
                )
            # FAR-2919: a client-supplied ``owner_team_id`` is an ASSIGNMENT and
            # must pass the shared owner-team gate before it is persisted —
            # same validator every other owner-team resource uses (issue #1793,
            # FAR-2781, FAR-2880). Without it a logged-in non-admin can mint a
            # profile for a team they do not belong to.
            await validate_owner_team_for_create(session, principal, req.owner_team_id)
            profile = await create_environment_profile(
                session,
                org_id=principal.organisation_id,
                workspace_id=workspace_id,
                name=req.name,
                account_id=principal.account_id,
                description=req.description,
                provider_type=req.provider_type,
                image_ref=req.image_ref,
                capabilities=req.capabilities,
                max_node_seconds=req.max_node_seconds,
                config_json=req.config_json,
                network_policy=network_policy,
                initialisation_strategy=req.initialisation_strategy,
                secret_refs=req.secret_refs,
                persistence_policy=req.persistence_policy,
                owner_team_id=req.owner_team_id,
                visibility=req.visibility,
            )
            if incoming_bindings:
                await record_secret_ref_stamps(
                    session,
                    org_id=principal.organisation_id,
                    surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
                    resource_id=profile.id,
                    bindings=incoming_bindings,
                )
    except IntegrityError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_CREATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An environment profile with this name already exists.",
        ) from None
    except WorkspaceNetworkValidationError as exc:
        # FAR-1020: workspace_network validation failure is a user-input error.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except WorkspaceSelectionRefusedError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": exc.code, "detail": exc.detail},
        ) from exc
    except ValueError as exc:
        # Model/crud policy violations (e.g. the Bundled Runner's locked
        # ephemeral persistence — FAR-590 D4) are user-input errors, 422.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_CREATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "environment_profiles.create_profile")
        _log.exception(_CODE_ENVIRONMENT_PROFILES_CREATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error creating environment profile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    return _to_response(profile)


@router.get("/{profile_id}")
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_GET_PROFILE)
async def get_profile(
    profile_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("environment_profile.list"),
) -> ProfileResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            profile = await get_environment_profile(session, profile_id)
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_GET_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_ENVIRONMENT_PROFILES_GET_PROFILE)
        _log.exception(_CODE_ENVIRONMENT_PROFILES_GET_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except Exception as exc:
        _log.exception("Unexpected error fetching environment profile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
    return _to_response(profile)


async def _assert_scope_change_keeps_bindings_eligible(  # NOSONAR S3776 - one documented scope-change binding eligibility contract
    session: AsyncSession,
    *,
    profile_id: uuid.UUID,
    org_id: uuid.UUID,
    updates: dict[str, Any],
) -> None:
    """FAR-1558 F2: refuse a profile scope change that would strand a binding.

    The pipeline -> profile team rule has three writers, and this guards the
    third:

    1. **bind time** — ``api/routes/pipelines.py::_assert_environment_profile_bindable``
       refuses binding a team-private profile the pipeline's owner team does
       not own;
    2. **pipeline scope change** — the same helper re-validates the STORED
       binding when the pipeline's ``visibility``/``owner_team_id`` changes;
    3. **profile scope change (here)** — without this, step 1 could be undone
       after the fact: bind a profile while it is org-visible, then flip it
       team-private for another team, and the mismatched pipeline would keep
       dispatching on a profile its team cannot see.

    Rule, byte-identical to bind time (the SHARED
    ``core.team_visibility.environment_profile_team_mismatch`` predicate — never a
    second copy): a change that leaves (or makes) the profile **org-visible**
    cannot strand anything and is not queried at all; a change that leaves it
    **team-private** must find every bound pipeline already owned by the
    resulting owner team — and a team-private profile with NO owner team is
    owned by nobody, so any binding at all blocks it.

    **The bound-pipelines scan is TEAM-BLIND (FAR-1558 M1, the FAR-1515
    CRITICAL 1 defect class).** The route gate is ``environment_profile.update``
    at min org role ``operator``, so the caller is frequently a member of ONE
    team; under ``rls_team_isolation`` their own context cannot see another
    team's ``visibility='team'`` pipeline — exactly the row whose binding this
    change would strand — and a caller-context scan would return nothing and
    pass vacuously. The read therefore runs inside
    ``db.crud.team_scope.team_blind_org_scope``: the same widened
    (``app.execution_context``) but still org-gated read the connector and
    model-backend gates use, which restores the caller's GUCs afterwards.

    Fail closed with 422 (a validation refusal, mirroring the FAR-1161
    stored-owner re-validation on the pipeline side), never a silent unbind.
    Soft-deleted pipelines do not block — the query filters ``deleted_at IS
    NULL`` explicitly (plus the global soft-delete listener), and their runs are
    already un-runnable. The detail carries no pipeline identity: this caller
    holds ``environment_profile.update``, not necessarily membership of the
    bound pipeline's team.
    """
    if "visibility" not in updates and "owner_team_id" not in updates:
        return
    profile = (
        await session.execute(
            select(EnvironmentProfile).where(
                EnvironmentProfile.id == profile_id,
                EnvironmentProfile.organisation_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if profile is None:
        # Let the update call that follows produce its own 404 (same query).
        return
    new_visibility = updates.get("visibility", profile.visibility)
    new_owner_team_id = updates.get("owner_team_id", profile.owner_team_id)
    if (new_visibility or "org") != "team":
        return  # org-visible profiles are compatible with every pipeline.
    # FAR-1558 M1: team-blind read — see the docstring above.
    async with team_blind_org_scope(session, org_id):
        bound_rows = (
            await session.execute(
                select(Pipeline.id, Pipeline.owner_team_id).where(
                    Pipeline.environment_profile_id == profile_id,
                    Pipeline.organisation_id == org_id,
                    Pipeline.deleted_at.is_(None),
                )
            )
        ).all()
        references_map = await collect_environment_profile_references(session, org_id)
        profile_references = references_map.get(str(profile_id), [])
        referenced_pipeline_ids: set[uuid.UUID] = set()
        referenced_snapshot_ids: set[uuid.UUID] = set()
        for ref in profile_references:
            if ref.startswith(_PIPELINE_NODE_REF_PREFIX):
                referenced_pipeline_ids.add(uuid.UUID(ref.split(":")[1]))
            elif ref.startswith(("snapshot:", "snapshot_node:", "snapshot_pin:")):
                referenced_snapshot_ids.add(uuid.UUID(ref.split(":")[1]))
        snapshot_pipeline_by_id: dict[str, str] = {}
        if referenced_snapshot_ids:
            snapshot_rows = (
                await session.execute(
                    select(PipelineSnapshot.id, PipelineSnapshot.pipeline_id).where(
                        PipelineSnapshot.organisation_id == org_id,
                        PipelineSnapshot.id.in_(referenced_snapshot_ids),
                    )
                )
            ).all()
            for snapshot_id, pipeline_id in snapshot_rows:
                snapshot_pipeline_by_id[str(snapshot_id)] = str(pipeline_id)
                referenced_pipeline_ids.add(pipeline_id)
        pipeline_owner_by_id: dict[str, uuid.UUID | None] = {}
        if referenced_pipeline_ids:
            pipeline_rows = (
                await session.execute(
                    include_soft_deleted(
                        cast(
                            Any,
                            select(Pipeline.id, Pipeline.owner_team_id).where(
                                Pipeline.organisation_id == org_id,
                                Pipeline.id.in_(referenced_pipeline_ids),
                            ),
                        )
                    )
                )
            ).all()
            for pipeline_id, owner_team_id in pipeline_rows:
                pipeline_owner_by_id[str(pipeline_id)] = owner_team_id
    stranded: list[str] = []
    for row in bound_rows:
        owner_team = getattr(row, "owner_team_id", None)
        if environment_profile_team_mismatch(new_visibility, new_owner_team_id, owner_team):
            stranded.append(str(getattr(row, "id", "pipeline")))
    for ref in profile_references:
        if ref.startswith((_PIPELINE_NODE_REF_PREFIX, "snapshot:", "snapshot_node:", "snapshot_pin:")):
            parts = ref.split(":")
            owner = pipeline_owner_by_id.get(parts[1]) if ref.startswith(_PIPELINE_NODE_REF_PREFIX) else pipeline_owner_by_id.get(snapshot_pipeline_by_id.get(parts[1], ""))
            if environment_profile_team_mismatch(new_visibility, new_owner_team_id, owner):
                stranded.append(ref)
        elif ref.startswith("composite_template:"):
            stranded.append(ref)
    if stranded:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"{ENVIRONMENT_PROFILE_BINDING_TEAM_MISMATCH}: this profile is referenced by "
                f"{len(stranded)} pipeline, composite-template or snapshot binding(s) whose owner team would not match the "
                "team-private scope; rebind or unbind them first (PATCH "
                "/api/v1/pipelines/{pipeline_id} with environment_profile_id, null to "
                "clear) before changing the profile's visibility or owner team"
            ),
        )


def _normalize_profile_update_payload(req: ProfileUpdate) -> dict[str, Any]:
    updates = req.model_dump(exclude_unset=True)
    if "capabilities" in updates:
        updates["capabilities_json"] = updates.pop("capabilities")
    if "secret_refs" in updates:
        updates["secret_refs_json"] = updates.pop("secret_refs")
    return updates


async def _apply_profile_scope_guards(
    session: AsyncSession,
    *,
    profile_id: uuid.UUID,
    principal: TenantPrincipal,
    updates: dict[str, Any],
) -> None:
    # FAR-2919: resolve the CURRENT row in-transaction BEFORE any guard
    # or write — the shared transition validator needs the stored
    # owner team/visibility as the "from" side, and the route previously
    # only discovered a missing profile when the CRUD call returned
    # None. A missing row 404s HERE, with the same detail the tail-of-
    # route 404 uses, so "profile does not exist" never surfaces as a
    # 403 from the ownership check on a row that is not there. Loaded
    # only when this request actually re-scopes the profile, so a plain
    # field update keeps its single CRUD read.
    if "visibility" in updates or "owner_team_id" in updates:
        current = await get_environment_profile(session, profile_id)
        if current is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
        # FAR-2919: ownership/authorisation FIRST — the shared
        # transition validator (owner-membership + the credential's own
        # team boundary, FAR-2781) over CURRENT vs NEW scope. A caller
        # who may not hand the profile to a team must not learn whether
        # any pipeline is bound to it, so this precedes the binding
        # guard.
        await validate_team_transition_for_update(
            session,
            principal,
            current_owner_team_id=current.owner_team_id,
            current_visibility=current.visibility,
            new_owner_team_id=updates.get("owner_team_id", current.owner_team_id),
            new_visibility=updates.get("visibility", current.visibility),
        )
    # FAR-1558 F2: fail closed BEFORE any write when the scope change
    # would strand an existing pipeline binding (see the helper).
    await _assert_scope_change_keeps_bindings_eligible(
        session,
        profile_id=profile_id,
        org_id=principal.organisation_id,
        updates=updates,
    )


def _merged_local_network_policy(current_local: EnvironmentProfile, updates: dict[str, Any]) -> str:
    if "network_policy" in updates:
        policy = updates.get("network_policy")
    else:
        was_local = _is_local_provider_type(current_local.provider_type)
        # A profile transitioned to local without supplying a policy has
        # OMITTED it -> deny (never inherit a permissive default from the old
        # provider type).
        policy = current_local.network_policy if was_local else "none"
    return "none" if policy is None else policy


def _normalize_omitted_local_network_policy(
    current_local: EnvironmentProfile,
    updates: dict[str, Any],
    merged_provider_type: str | None,
) -> None:
    if not _is_local_provider_type(merged_provider_type):
        return
    policy_explicitly_null = "network_policy" in updates and updates.get("network_policy") is None
    policy_omitted_on_transition = "network_policy" not in updates and not _is_local_provider_type(current_local.provider_type)
    if policy_explicitly_null or policy_omitted_on_transition:
        updates["network_policy"] = "none"


async def _revalidate_profile_update(
    session: AsyncSession,
    *,
    profile_id: uuid.UUID,
    org_id: uuid.UUID,
    updates: dict[str, Any],
) -> None:
    # FAR-3279: re-validate a `local` profile against the MERGED state
    # when this update touches provider_type / config_json /
    # network_policy. A stored local row edited into an unsandboxed
    # state (or one requesting an unsupported control) is refused.
    if not ("provider_type" in updates or "config_json" in updates or "network_policy" in updates):
        return
    current_local = await get_environment_profile(session, profile_id)
    if current_local is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
    merged_provider_type = updates.get("provider_type", current_local.provider_type)
    merged_config = updates.get("config_json", current_local.config_json)
    merged_policy = _merged_local_network_policy(current_local, updates)
    await validate_profile_workspace_selection(
        session,
        org_id=org_id,
        profile_config=merged_config,
        provider_type=merged_provider_type,
    )
    _assert_local_profile_config(merged_provider_type, merged_config, merged_policy)
    _normalize_omitted_local_network_policy(current_local, updates, merged_provider_type)


@router.put(
    "/{profile_id}",
    dependencies=[Depends(audited("environment_profile_updated", "environment_profile", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_UPDATE_PROFILE)
async def update_profile(
    profile_id: uuid.UUID,
    req: ProfileUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("environment_profile.update"),
) -> ProfileResponse:
    updates = _normalize_profile_update_payload(req)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await _apply_profile_scope_guards(
                session,
                profile_id=profile_id,
                principal=principal,
                updates=updates,
            )
            await _revalidate_profile_update(session, profile_id=profile_id, org_id=principal.organisation_id, updates=updates)
            if updates.get("capabilities_json") is not None:
                validate_profile_capability_tokens(updates["capabilities_json"], subject=f"environment profile '{profile_id}'")
            secret_use_fields = {"provider_type", "image_ref", "config_json", "network_policy", "initialisation_strategy", "persistence_policy", "workspace_inputs", "max_node_seconds", "secret_refs", "secret_refs_json"}
            if any(field in updates for field in secret_use_fields):
                current_profile = await get_environment_profile(session, profile_id)
                if current_profile is not None:
                    merged_profile = {
                        field: updates.get(field, getattr(current_profile, field, None))
                        for field in (
                            "provider_type",
                            "image_ref",
                            "config_json",
                            "network_policy",
                            "initialisation_strategy",
                            "capabilities_json",
                            "secret_refs_json",
                            "persistence_policy",
                            "workspace_inputs",
                            "max_node_seconds",
                        )
                    }
                    merged_profile["id"] = profile_id
                    await enforce_environment_profile_secret_use(
                        session,
                        actor=actor_from_principal(principal),
                        org_id=principal.organisation_id,
                        profile_id=profile_id,
                        stored_profile=current_profile,
                        incoming_profile=merged_profile,
                        operation="environment_profile.update",
                    )
            profile = await update_environment_profile(session, profile_id, updates)
            if profile is not None:
                # Refresh IN-TRANSACTION: ``updated_at`` is DB-computed
                # (``onupdate=func.current_timestamp()``), so the flush expires
                # it — and ``_to_response`` runs AFTER this block commits, where
                # a lazy refresh is impossible ("session used outside an active
                # transaction" -> 500). Same fix the pipeline PATCH route
                # carries (test_pipeline_patch_updated_at.py). Observed on real
                # Postgres in
                # tests/integration/test_environment_profile_scope_rls_guard.py.
                await session.refresh(profile)
    except IntegrityError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_UPDATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An environment profile with this name already exists.",
        ) from None
    except WorkspaceNetworkValidationError as exc:
        # FAR-1020: workspace_network validation failure is a user-input error.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except WorkspaceSelectionRefusedError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": exc.code, "detail": exc.detail},
        ) from exc
    except ValueError as exc:
        # Model/crud policy violations (e.g. the Bundled Runner's locked
        # ephemeral persistence — FAR-590 D4) are user-input errors, 422.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_UPDATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "environment_profiles.update_profile")
        _log.exception(_CODE_ENVIRONMENT_PROFILES_UPDATE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error updating environment profile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
    return _to_response(profile)


@router.delete(
    "/{profile_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        Depends(
            audited(
                "environment_profile_deleted",
                "environment_profile",
                principal_dep=get_current_tenant_user,
                fail_closed=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE)
async def delete_profile(
    profile_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("environment_profile.delete"),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            # Verify existence/visibility in the caller's own RLS context first:
            # a team-private profile the caller cannot see must 404, never reveal
            # that it exists via a 409 reference check.
            visible_profile = await get_environment_profile(session, profile_id)
            if visible_profile is None or getattr(visible_profile, "organisation_id", None) != principal.organisation_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
            async with team_blind_org_scope(session, principal.organisation_id):
                references = await find_environment_profile_references(session, principal.organisation_id, profile_id)
            if references:
                # Full labels stay in the server log only; the response is a
                # generic in-use refusal (no team-private resource identifiers).
                _log.warning(
                    "environment_profile.delete_refused profile_id=%s references=%s",
                    profile_id,
                    references,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"environment_profile_in_use: environment profile {profile_id} is still referenced by one or more resources",
                )
            deleted = await soft_delete_environment_profile(session, profile_id)
    except EnvironmentProfileInUseError as exc:
        _log.warning(
            "%s.in_use profile_id=%s references=%s",
            _CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE,
            exc.profile_id,
            exc.references,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"environment_profile_in_use: environment profile {exc.profile_id} is still referenced by one or more resources",
        ) from None
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE)
        _log.exception(_CODE_ENVIRONMENT_PROFILES_DELETE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error deleting environment profile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)


@router.post(
    "/{profile_id}/restore",
    dependencies=[Depends(audited("environment_profile_restored", "environment_profile", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_RESTORE_PROFILE)
async def restore_profile(
    profile_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PROFILE_CREATE_PERMISSION),
) -> ProfileResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            existing = await get_environment_profile(session, profile_id, include_deleted=True)
            if existing is not None:
                existing_payload = {
                    field: getattr(existing, field, None)
                    for field in (
                        "provider_type",
                        "image_ref",
                        "config_json",
                        "network_policy",
                        "initialisation_strategy",
                        "capabilities_json",
                        "secret_refs_json",
                        "persistence_policy",
                        "workspace_inputs",
                        "max_node_seconds",
                    )
                }
                existing_payload["id"] = profile_id
                await enforce_environment_profile_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    profile_id=profile_id,
                    stored_profile=existing,
                    incoming_profile=existing_payload,
                    operation="environment_profile.restore",
                    always_required_reason="restore_requires_secret_use",
                )
            profile = await restore_environment_profile(session, profile_id)
    except ProgrammingError:
        _log.exception(_CODE_ENVIRONMENT_PROFILES_RESTORE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_ENVIRONMENT_PROFILES_RESTORE_PROFILE)
        _log.exception(_CODE_ENVIRONMENT_PROFILES_RESTORE_PROFILE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error restoring environment profile: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND)
    return _to_response(profile)


# ---------------------------------------------------------------------------
# Sandbox test endpoint
# ---------------------------------------------------------------------------


async def _get_profile_or_404(session: AsyncSession, profile_id: uuid.UUID) -> EnvironmentProfile:
    profile = await get_environment_profile(session, profile_id)
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND,
        )
    return profile


def _sse_event(event: str, detail: str) -> str:
    data = json.dumps(
        {
            "event": event,
            "detail": detail,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )
    return f"data: {data}\n\n"


# Provider registry -> canonical egress tier.  The tier vocabulary is owned
# by ``farna.core.pipeline_engine.egress`` (``_TIER_ENFORCEMENT``); the
# provider identity (``provider_id`` + ``provider_aliases``) is owned by the
# runtime-provider classes.  The mapping itself now lives ONCE in
# ``farna.core.runtime_provider.egress_tier_for_provider_type`` (FAR-1051),
# so this route, the dispatch-route workspace-spec mapper and the sandbox
# capability certification all resolve the SAME tier for a provider_type —
# this wrapper keeps the route's local name for its existing callers/tests.
def _egress_tier_for_provider_type(provider_type: str) -> str | None:
    """Return the canonical egress tier for a profile ``provider_type``.

    Thin delegation to :func:`farna.core.runtime_provider.egress_tier_for_provider_type`
    (the single source of truth). Provider aliases are read from the
    runtime-provider classes themselves — ``local_docker`` is a Docker alias
    (``DockerRuntimeProvider.provider_aliases``), NOT the host-process local
    tier.  Returns ``None`` for an unrecognised provider type; the caller then
    fails closed.
    """
    from farna.core.runtime_provider import egress_tier_for_provider_type

    return egress_tier_for_provider_type(provider_type)


def _workspace_session_factory() -> Any:
    """Session factory for the test endpoint's workspace allowlist resolution.

    Returns ``None`` in production so ``background_session`` uses the process
    engine (``AsyncSessionLocal``); tests override this seam with their own
    engine factory.
    """
    return None


def _build_workspace_spec(profile: EnvironmentProfile, *, workspace_folder: Any | None = None) -> Any:
    from farna.core.pipeline_engine.egress import (
        WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY,
        resolve_egress,
        spec_egress_for_canonical,
    )
    from farna.core.runtime_provider import WorkspaceSpec

    cfg = profile.config_json or {}
    # FAR-1085: use canonical egress resolution instead of the raw profile
    # network_policy.  The sandbox test dispatches to whichever tier the
    # profile's provider_type resolves to — resolve that tier from the
    # provider registry.  An unknown provider_type fails CLOSED: the raw
    # value is passed through as the tier so resolve_egress refuses
    # ("unknown tier") rather than silently defaulting to an enforceable one.
    _provider_type = (profile.provider_type or "").strip().lower()
    _tier = _egress_tier_for_provider_type(_provider_type) or _provider_type
    _egress = resolve_egress(
        node_egress_policy=None,  # No node in the test path — profile only
        node_egress_allowlist=None,
        profile_network_policy=profile.network_policy,
        tier=_tier,
        mediated=docker_tier_is_mediated(_tier),
    )
    if _egress.refusal is not None:
        from farna.core.pipeline_engine.sandbox_errors import (  # nosemgrep: inline-import-route-files
            SandboxTierRefusedError,
        )

        raise SandboxTierRefusedError(f"Sandbox test refused for profile '{profile.name}' (provider_type={profile.provider_type!r}, tier={_tier!r}): {_egress.refusal}")
    # Map the canonical policy to the WorkspaceSpec egress vocabulary
    # LOSSLESSLY (FAR-1050) — "selected" must stay "selected", never
    # collapse into the permissive "outbound". The shared helper is the
    # single owner of this mapping (both mappers route through it).
    _spec_egress = spec_egress_for_canonical(_egress.policy)
    # FAR-1050 R5 parity: carry the selected-mode allowlist in the same
    # metadata key the legacy E2B create path stamping and the E2B provider
    # read. Unreachable today (no profile-level allowlist field exists and
    # the resolver refuses "selected" without one), but stamped so a future
    # profile-level allowlist cannot silently behave as deny_all.
    _workspace_metadata: dict[str, str] = {}
    if _egress.policy == "selected" and _egress.allowlist:
        _workspace_metadata[WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY] = json.dumps(_egress.allowlist)
    host_workspace_path = ""
    host_workspace_read_only = False
    host_workspace_daemon_mapped = False
    if workspace_folder is not None:
        if _provider_type == "runner_docker":
            bind_path, bind_mapped = workspace_folder.docker_bind_path()
            host_workspace_path = str(bind_path or "")
            host_workspace_daemon_mapped = bool(bind_mapped)
        else:
            host_workspace_path = str(workspace_folder.path or "")
        host_workspace_read_only = bool(getattr(workspace_folder, "read_only", False))
    return WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=profile.organisation_id,
        run_id=None,
        image_ref=profile.image_ref or "",
        capabilities=profile.capabilities_json or [],
        timeout_seconds=cfg.get("timeout_seconds", TEMPLATE_CONFIG_JSON["timeout_seconds"]),
        resource_limits=cfg,
        egress_policy=_spec_egress,
        persistence_policy=profile.persistence_policy,
        labels={"profile_name": profile.name},
        workspace_metadata=_workspace_metadata,
        host_workspace_path=host_workspace_path,
        host_workspace_read_only=host_workspace_read_only,
        host_workspace_daemon_mapped=host_workspace_daemon_mapped,
        workspace_network=cfg.get("workspace_network"),
        egress_broker_enabled=_tier == "docker",
    )


def _sandbox_failure_event(exc: Exception) -> str | None:
    """The SSE 'failed' event for a classified sandbox failure, else None."""
    from farna.core.pipeline_engine.sandbox_errors import (  # nosemgrep: inline-import-route-files
        SandboxTierRefusedError,
    )

    if isinstance(exc, SandboxTierRefusedError):
        return _sse_event("failed", str(exc))
    if isinstance(exc, EgressBrokerError):
        return _sse_event("failed", f"{exc.error_code}: {exc}")
    return None


async def _cleanup_failed_sandbox(provider: Any, provider_ref: str) -> None:
    """Best-effort teardown of a sandbox whose test failed mid-stream."""
    try:
        await provider.destroy_workspace(provider_ref)
    except HTTPException:
        raise
    except Exception:
        _log.warning("Failed to clean up sandbox %s after error", provider_ref)


async def _close_runtime_hub(hub: RuntimeProviderHub | None) -> None:
    """Release provider-owned clients (ADR 029 per-provision disposal)."""
    if hub is None:
        return
    try:
        await hub.aclose()
    except Exception:
        _log.warning("Failed to close runtime provider hub after sandbox test", exc_info=True)


def _air_gap_refusal_event(profile: EnvironmentProfile) -> str | None:
    """The SSE 'failed' event when air-gap mode rejects the profile's substrate.

    FAR-1784: a stored or freshly created E2B profile must not be able to
    provision an off-perimeter sandbox while air-gap mode is on. The profile
    LISTING already hides non-capable substrates, but that is a convenience,
    not a control — a profile can still be fetched by id (or created and
    tested in the same request). This checks the capability at dispatch time,
    BEFORE the hub is built or a provider resolved, so no sandbox is ever
    created. OFF mode returns ``None`` and the stream is byte-identical to the
    pre-FAR-1784 behaviour.

    The message mirrors the pipeline dispatch boundary's refusal
    (``AirGapSubstrateRefusedError``) — naming the provider type and the
    in-perimeter remediation — so operators see one refusal vocabulary on both
    surfaces.
    """
    if not is_air_gap_mode_enabled():
        return None
    provider_type = (profile.provider_type or "").strip().lower()
    if provider_type_is_air_gap_capable(provider_type):
        return None
    # Message deliberately mirrors the dispatch-boundary refusal
    # (``farna.core.bundled_runner.runner_dispatch.AirGapSubstrateRefusedError``)
    # so operators see one refusal vocabulary. It is built here rather than by
    # importing that class because the API layer must not transitively import
    # the pipeline engine (import-linter: "API layer uses pipeline_engine, not
    # LangGraph directly"): ``runner_dispatch`` imports ``node_runner``, which
    # imports LangGraph.
    message = f"Air-gap mode is enabled, but the environment profile's provider type '{provider_type}' is not air-gap capable: it creates a sandbox outside the network perimeter. Use an in-perimeter provider (runner_docker or kubernetes), or turn air-gap mode off."
    return _sse_event("failed", message)


async def _local_profile_test_refusal(profile: EnvironmentProfile) -> str | None:
    """Run the SAME local guards dispatch runs, returning a failed SSE event or None.

    A ``local`` profile must declare its OS sandbox (config_json.sandbox.engine
    = 'mxc'), must not request a control the OS sandbox cannot enforce, and the
    host executor must be discoverable (its real platform probe must pass). A
    refusal never builds a hub or provisions a workspace.
    """
    if not _is_local_provider_type(profile.provider_type):
        return None
    try:
        require_local_sandbox_setting(profile.config_json)
    except LocalSandboxConfigError as exc:
        return _sse_event("failed", str(exc))
    unsupported = local_unsupported_controls(profile.config_json, profile.network_policy)
    if unsupported is not None:
        return _sse_event(
            "failed",
            f"The OS-sandboxed local runner cannot enforce {unsupported} on this host. Choose a network policy of 'none' or 'outbound', drop the read-only seal, or bind a Docker or E2B profile.",
        )
    try:
        await discover_executor()
    except SandboxExecutorUnavailableError as exc:
        return _sse_event("failed", str(exc))
    return None


def _sandbox_probe_command(provider_type: str | None) -> list[str]:
    """Echo probe command the PROFILE's sandbox can actually run.

    The command follows the sandbox's OS, not the host's: only a ``local``
    profile executes on this host (where Windows has no ``echo.exe``, so the
    host-native form is ``cmd.exe /d /c echo ...`` on win32 and ``echo``
    elsewhere). Every container/remote provider (``runner_docker``,
    ``local_docker``, ``e2b``, ``kubernetes``) runs in a POSIX sandbox, where a
    host-selected ``cmd.exe`` argv would fail.
    """
    if (provider_type or "").strip().lower() == "local" and sys.platform == "win32":
        return ["cmd.exe", "/d", "/c", "echo Hello from Farna Control sandbox"]
    return ["echo", "Hello from Farna Control sandbox"]


def _profile_org_uuid(profile: Any) -> uuid.UUID | None:
    return coerce_uuid(getattr(profile, "organisation_id", None))


async def _emit_test_workspace_audit(
    profile: Any,
    *,
    event_type: str,
    folder_id: uuid.UUID | None,
    code: str | None = None,
    folder: Any | None = None,
) -> None:
    """Record a path-free workspace mount/refusal decision for the sandbox test."""
    org_uuid = _profile_org_uuid(profile)
    if org_uuid is None:
        return
    provider_type = (getattr(profile, "provider_type", "") or "").strip().lower()
    await emit_workspace_mount_audit(
        _workspace_session_factory(),
        org_uuid,
        event_type=event_type,
        resource_id=folder_id,
        payload=build_workspace_audit_payload(
            provider_type=provider_type,
            profile_id=str(getattr(profile, "id", "") or ""),
            folder_id=folder_id,
            is_default=getattr(folder, "is_default", None) if folder is not None else None,
            read_only=getattr(folder, "read_only", None) if folder is not None else None,
            code=code,
        ),
    )


async def _profile_stream_refusal(profile: EnvironmentProfile) -> str | None:
    """Return the first pre-dispatch refusal SSE event for *profile*, if any.

    Air-gap mode refuses an off-perimeter substrate (e.g. e2b) BEFORE the hub is
    built or a provider resolved; a local profile then goes through the same
    fail-closed guards as dispatch. Both return a 'failed' event and refuse
    before any sandbox is created.
    """
    air_gap_failure = _air_gap_refusal_event(profile)
    if air_gap_failure is not None:
        return air_gap_failure
    return await _local_profile_test_refusal(profile)


async def _resolve_stream_workspace(profile: EnvironmentProfile) -> tuple[Any | None, str | None]:
    """Resolve the profile's selected allowlisted folder, or a refusal event.

    An unsupported provider or a removed/unavailable folder is refused visibly
    and audited with the same path-free events as dispatch.
    """
    provider_type = (profile.provider_type or "").strip().lower()
    try:
        reject_unsupported_workspace_selection(getattr(profile, "config_json", None), provider_type)
        workspace = await resolve_selected_workspace(
            profile_config=getattr(profile, "config_json", None),
            org_id=_profile_org_uuid(profile),
            session_factory=_workspace_session_factory(),
            provider_type=provider_type,
        )
    except WorkspaceSelectionRefusedError as refusal:
        await _emit_test_workspace_audit(
            profile,
            event_type="runner_workspace_mount_refused",
            folder_id=refusal.folder_id,
            code=refusal.code,
        )
        return None, _sse_event("failed", refusal.detail)
    return workspace, None


def _bind_stream_environment(profile: EnvironmentProfile, hub: RuntimeProviderHub) -> tuple[Any | None, str | None]:
    """Mint the profile's execution-environment bindings, or a refusal event."""
    try:
        assembled = mint_installation_bindings(profile, hub=hub)
    except UnboundSlotError as exc:
        return None, _sse_event("failed", str(exc))
    except BindingRefusedError as exc:
        return None, _sse_event("failed", execution_environment_refusal_message(exc.decision, adapter_identity=exc.adapter_identity))
    return assembled.execution_environment, None


async def _provision_stream_workspace(profile: EnvironmentProfile, binding: Any, selected_workspace: Any | None) -> str:
    """Create the sandbox workspace and emit the path-free mount audit."""
    spec = _build_workspace_spec(profile, workspace_folder=selected_workspace)
    try:
        provider_ref: str = await binding.create_workspace(spec)
    except Exception:
        if selected_workspace is not None:
            await _emit_test_workspace_audit(
                profile,
                event_type="runner_workspace_mount_refused",
                folder_id=selected_workspace.id,
                code="workspace_provision_failed",
                folder=selected_workspace,
            )
        raise
    if selected_workspace is not None:
        await _emit_test_workspace_audit(
            profile,
            event_type="runner_workspace_mounted",
            folder_id=selected_workspace.id,
            folder=selected_workspace,
        )
    return provider_ref


async def _run_stream_probe(binding: Any, provider_ref: str, profile: EnvironmentProfile) -> str:
    """Run the echo probe in the sandbox and return its SSE result payload."""
    result = await binding.exec_command(provider_ref, _sandbox_probe_command(profile.provider_type), cmd_timeout=30)
    return json.dumps(
        {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
        }
    )


async def _sandbox_test_stream(profile: EnvironmentProfile) -> AsyncIterator[str]:
    """Stream sandbox lifecycle events as SSE."""
    provider_ref: str | None = None
    binding: Any = None
    hub: RuntimeProviderHub | None = None

    try:
        yield _sse_event("provisioning", "Creating sandbox...")
        refusal = await _profile_stream_refusal(profile)
        if refusal is not None:
            yield refusal
            return

        selected_workspace, workspace_refusal = await _resolve_stream_workspace(profile)
        if workspace_refusal is not None:
            yield workspace_refusal
            return

        await asyncio.sleep(0.5)

        hub = _get_hub()
        binding, bind_refusal = _bind_stream_environment(profile, hub)
        if bind_refusal is not None:
            yield bind_refusal
            return

        provider_ref = await _provision_stream_workspace(profile, binding, selected_workspace)
        yield _sse_event("provisioned", f"Sandbox created via {binding.adapter_identity}: {provider_ref}")
        await asyncio.sleep(0.3)

        yield _sse_event("command_start", 'Executing: echo "Hello from Farna Control sandbox"')
        yield _sse_event("command_complete", await _run_stream_probe(binding, provider_ref, profile))
        await asyncio.sleep(0.3)

        yield _sse_event("destroying", "Destroying sandbox...")
        await binding.destroy_workspace(provider_ref)
        yield _sse_event("destroyed", "Sandbox destroyed successfully")
    except HTTPException:
        raise
    except Exception as exc:
        failure_event = _sandbox_failure_event(exc)
        if failure_event is not None:
            yield failure_event
            return
        _log.exception("Sandbox test failed for profile %s", profile.id)
        yield _sse_event("failed", "Test failed — check server logs for details")
        if provider_ref and binding is not None:
            await _cleanup_failed_sandbox(binding, provider_ref)
    finally:
        # Per-provision disposal (ADR 029): release provider-owned clients
        # explicitly instead of leaving them to GC.
        await _close_runtime_hub(hub)


@router.post("/{profile_id}/test")
@handle_db_errors(_CODE_ENVIRONMENT_PROFILES_TEST_PROFILE)
async def test_profile(
    profile_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("environment_profile.test"),
) -> StreamingResponse:
    """Provision a sandbox from the profile, run echo, destroy it — stream events."""
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        profile = await _get_profile_or_404(session, profile_id)
    return StreamingResponse(
        _sandbox_test_stream(profile),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
