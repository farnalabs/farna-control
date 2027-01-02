from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    get_db_session,
    require_permission,
    require_permission_any_credential,
    require_team_membership_or_admin,
)
from farna.api.routes.agents import AgentResponse
from farna.api.routes.pipelines import (
    _finalize_locked_graph_save,
    _load_locked_pipeline_graph,
    _raise_snapshot_lock_busy,
    _reapply_team_gate_inside_mutation_txn,
    _save_locked_graph,
    _set_rls_context,
)
from farna.api.team_scope import resolve_pipeline_team_scope
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.catalogue_bundle_requirements import (
    CatalogueBundleRefusalError,
    current_run_stack_tuple,
    validate_catalogue_bundle_compatibility,
)
from farna.core.agent_catalogue import (
    AgentCatalogueBundle,
    agent_catalogue_bundle_payload,
    bundle_digest,
    create_agent_from_catalogue_bundle,
    get_agent_catalogue_bundle,
    list_agent_catalogue_bundles,
)
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event
from farna.core.exceptions import SnapshotLockNotAvailableError
from farna.core.pipeline_engine.git_content import GitContentRefError
from farna.db.crud.hitl_review_guard import GuardrailBindingStripDenied, HitlReviewWeakeningDenied
from farna.db.crud.workspace import ensure_default_workspace, require_workspace_id
from farna.db.models.pipeline import read_pipeline_config
from farna.db.rls import set_rls_org, set_rls_user_context

_CODE_AGENT_CATALOGUE_COPY = "agent_catalogue.copy_bundle_endpoint"
_CODE_AGENT_CATALOGUE_ADD = "agent_catalogue.add_to_pipeline_endpoint"

_MSG_BUNDLE_NOT_FOUND = "Catalogue bundle not found"
_MSG_BUNDLE_VERSION_NOT_FOUND = "Catalogue bundle version not found"
_MSG_PIPELINE_NOT_FOUND = "Pipeline not found"

router = APIRouter(tags=["agent_catalogue"])


class AgentCatalogueBundleVersionResponse(BaseModel):
    """One declared version of an Agents catalogue bundle."""

    version: str
    digest: str
    description: str
    required_environment_capabilities: list[str]
    compatible_stack_tuples: list[str]
    compatible_stack_names: list[str]
    deprecated: bool
    deprecation_notice: str | None
    replaced_by_version: str | None


class AgentCatalogueBundleResponse(BaseModel):
    """One prebuilt runtime or persona bundle in the Agents catalogue."""

    identifier: str
    name: str
    kind: Literal["runtime", "persona"]
    version: str
    digest: str
    provenance_class: str
    description: str
    prompt_template: str
    agent_commands: list[str] | None
    required_environment_capabilities: list[str]
    connector_type_refs: list[dict[str, Any]]
    compatible_stack_tuples: list[str]
    compatible_stack_names: list[str]
    required_capabilities: list[str]
    deprecated: bool
    deprecation_notice: str | None
    replaced_by_version: str | None
    available_versions: list[AgentCatalogueBundleVersionResponse]


class AgentCatalogueListResponse(BaseModel):
    items: list[AgentCatalogueBundleResponse]
    total: int


class AgentCatalogueAddToPipelineResponse(BaseModel):
    """Result of adding one catalogue bundle to a pipeline."""

    pipeline_id: uuid.UUID
    node_id: uuid.UUID
    node_type: Literal["agent"] = "agent"
    agent: AgentResponse


def _bundle_response(bundle: AgentCatalogueBundle) -> AgentCatalogueBundleResponse:
    return AgentCatalogueBundleResponse.model_validate(agent_catalogue_bundle_payload(bundle))


def _select_catalogue_bundle(identifier: str, *, version: str | None) -> AgentCatalogueBundle:
    """Resolve the selected bundle version and enforce its compatibility declaration."""
    resolved_version = version.strip() if isinstance(version, str) and version.strip() else None
    bundle = get_agent_catalogue_bundle(identifier, resolved_version)
    if bundle is None:
        if get_agent_catalogue_bundle(identifier) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_BUNDLE_NOT_FOUND)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_BUNDLE_VERSION_NOT_FOUND)
    try:
        validate_catalogue_bundle_compatibility(bundle.identifier, bundle.version, current_run_stack_tuple())
    except CatalogueBundleRefusalError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.detail) from None
    return bundle


@router.get("/api/v1/agents/catalogue")
async def list_agent_catalogue_bundles_endpoint(
    principal: TenantPrincipal = require_permission_any_credential("agent.list"),
) -> AgentCatalogueListResponse:
    """List the prebuilt runtime and persona bundles (Agents catalogue)."""
    del principal
    items = [_bundle_response(bundle) for bundle in list_agent_catalogue_bundles()]
    return AgentCatalogueListResponse(items=items, total=len(items))


@router.post(
    "/api/v1/agents/catalogue/{identifier}/copy",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(
            audited(
                "api_access_post",
                "agent",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_AGENT_CATALOGUE_COPY)
async def copy_agent_catalogue_bundle_endpoint(
    identifier: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    version: Annotated[str | None, Query(description="Bundle version to pin; defaults to the current version")] = None,
    principal: TenantPrincipal = require_permission("agent.create"),
) -> AgentResponse:
    """Create an editable Agent copy pinned to the selected bundle version."""
    bundle = _select_catalogue_bundle(identifier, version=version)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        workspace = await ensure_default_workspace(
            session,
            org_id=principal.organisation_id,
            created_by=principal.account_id,
        )
        agent = await create_agent_from_catalogue_bundle(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace.id,
            account_id=principal.account_id,
            bundle=bundle,
        )
        provenance = agent.catalogue_source or {}
        await append_audit_event(
            session,
            org_id=principal.organisation_id,
            actor_user_id=principal.account_id,
            event_type="agent_created",
            resource_type="agent",
            resource_id=agent.id,
            payload_json={
                "source": "agents_catalogue",
                "bundle_identifier": provenance.get("identifier"),
                "bundle_version": provenance.get("version"),
                "bundle_digest": provenance.get("digest"),
            },
        )
    return AgentResponse.model_validate(agent)


@router.post(
    "/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(
            audited(
                "api_access_post",
                "pipeline",
                principal_dep=get_current_tenant_user,
                success_event_inline=True,
            )
        )
    ],
)
@handle_db_errors(_CODE_AGENT_CATALOGUE_ADD)
async def add_catalogue_agent_to_pipeline_endpoint(
    pipeline_id: uuid.UUID,
    identifier: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    version: Annotated[str | None, Query(description="Bundle version to pin; defaults to the current version")] = None,
    principal: TenantPrincipal = require_permission("pipeline.graph.update"),
    _agent_permission: TenantPrincipal = require_permission("agent.create"),
    _team_gate: TenantPrincipal = require_team_membership_or_admin(resolve_pipeline_team_scope),
) -> AgentCatalogueAddToPipelineResponse:
    """Create the existing Agent entity and add its agent node to a pipeline."""
    bundle = _select_catalogue_bundle(identifier, version=version)
    try:
        async with session.begin():
            await _set_rls_context(session, principal)
            locked = await _reapply_team_gate_inside_mutation_txn(session, principal, pipeline_id)
            nodes, edges = await _load_locked_pipeline_graph(
                session,
                pipeline_id,
                pipeline_row=locked,
            )
            agent = await create_agent_from_catalogue_bundle(
                session,
                org_id=principal.organisation_id,
                workspace_id=require_workspace_id(locked.workspace_id),
                account_id=principal.account_id,
                bundle=bundle,
            )
            node_id = uuid.uuid4()
            nodes.append(
                {
                    "id": str(node_id),
                    "node_type": "agent",
                    "agent_id": str(agent.id),
                    "position": {"x": 0, "y": 0},
                    "label": bundle.name,
                }
            )
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                actor_user_id=principal.account_id,
                event_type="agent_created",
                resource_type="agent",
                resource_id=agent.id,
                payload_json={
                    "source": "agents_catalogue",
                    "bundle_identifier": bundle.identifier,
                    "bundle_version": bundle.version,
                    "bundle_digest": bundle_digest(bundle),
                },
            )
            await append_audit_event(
                session,
                org_id=principal.organisation_id,
                actor_user_id=principal.account_id,
                event_type="pipeline_catalogue_agent_added",
                resource_type="pipeline",
                resource_id=pipeline_id,
                payload_json={
                    "node_id": str(node_id),
                    "agent_id": str(agent.id),
                    "bundle_identifier": bundle.identifier,
                    "bundle_version": bundle.version,
                    "bundle_digest": bundle_digest(bundle),
                },
            )
            saved = await _save_locked_graph(
                session,
                pipeline_id=pipeline_id,
                org_id=principal.organisation_id,
                principal=principal,
                pipeline_owner_team_id=locked.owner_team_id,
                environment_profile_id=getattr(locked, "environment_profile_id", None),
                pipeline_config=read_pipeline_config(locked),
                nodes=nodes,
                edges=edges,
                run_context_defaults=locked.run_context_defaults,
            )
            if saved is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_PIPELINE_NOT_FOUND)
    except SnapshotLockNotAvailableError as exc:
        _raise_snapshot_lock_busy(exc, log_prefix="agent_catalogue.add_to_pipeline", action="save")
    except (HitlReviewWeakeningDenied, GuardrailBindingStripDenied, GitContentRefError, ProgrammingError) as exc:
        await _finalize_locked_graph_save(exc, session, principal=principal, pipeline_id=pipeline_id)
    return AgentCatalogueAddToPipelineResponse(
        pipeline_id=pipeline_id,
        node_id=node_id,
        agent=AgentResponse.model_validate(agent),
    )
