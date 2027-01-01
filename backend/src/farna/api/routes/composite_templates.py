"""CompositeTemplate CRUD REST API."""

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, TypeGuard

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import (
    MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
    MSG_FEATURE_NOT_AVAILABLE,
    MSG_INTERNAL_SERVER_ERROR,
)
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import (
    get_db_session,
    require_permission,
    require_permission_any_credential,
)
from farna.api.middleware.sensitive_mask import mask_pipeline_graph_node, resolve_and_reject_mask_sentinels
from farna.api.pagination_params import validate_page
from farna.auth.dependencies import get_current_tenant_user, set_rls_credential_scope_for_principal
from farna.auth.jwt import TenantPrincipal
from farna.core.agent_resolution import validate_node_agent_version_bindings
from farna.core.audit_coverage import audited
from farna.core.composite_engine.expander import (
    _PARAM_PLACEHOLDER_RE,
    _PROMPT_FIELDS,
)
from farna.core.environment_profile_pinning import (
    AgentVersionBindingError,
    EnvironmentProfileBindingError,
    validate_node_environment_profile_bindings,
)
from farna.core.secret_use import (
    SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
    SecretUsePolicy,
    actor_from_principal,
    enforce_graph_secret_use,
    record_graph_secret_ref_stamps,
)
from farna.db.crud.composite_template import (
    create_composite_template,
    get_composite_template,
    list_composite_templates,
    restore_composite_template,
    soft_delete_composite_template,
    update_composite_template,
)
from farna.db.crud.workspace import require_workspace_id, require_workspace_open
from farna.db.models.composite_template import CompositeTemplate
from farna.db.rls import set_rls_org

_MSG_COMPOSITE_TEMPLATE_NOT_FOUND = "Composite template not found"
_PERM_PIPELINE_UPDATE = "pipeline.update"
# FAR-2681: reading a composite template is reading a sub-pipeline graph, so it
# carries the same viewer-level permission as the pipeline graph read — and the
# any-credential variant, because a caller holding an ``mk_`` org key can
# already read the pipeline graph that references this template by id.
_PERM_COMPOSITE_READ = "pipeline.graph.read"

_CODE_LIST_COMPOSITE_TEMPLATES_ENDPOINT = "composite_templates.list_composite_templates_endpoint"
_CODE_CREATE_COMPOSITE_TEMPLATE_ENDPOINT = "composite_templates.create_composite_template_endpoint"
_CODE_GET_COMPOSITE_TEMPLATE_ENDPOINT = "composite_templates.get_composite_template_endpoint"
_CODE_UPDATE_COMPOSITE_TEMPLATE_ENDPOINT = "composite_templates.update_composite_template_endpoint"
_CODE_DELETE_COMPOSITE_TEMPLATE_ENDPOINT = "composite_templates.delete_composite_template_endpoint"
_CODE_RESTORE_COMPOSITE_TEMPLATE_ENDPOINT = "composite_templates.restore_composite_template_endpoint"
_CODE_SAVE_COMPOSITE_EDITOR_ENDPOINT = "composite_templates.save_composite_editor_endpoint"
_CODE_PUBLISH_COMPOSITE_ENDPOINT = "composite_templates.publish_composite_endpoint"


def _mask_sub_pipeline_graph(graph: dict[str, Any] | None) -> dict[str, Any]:
    """Mask credential-bearing node fields inside a sub-pipeline graph (FAR-1181).

    Every org member who holds the viewer-level ``pipeline.graph.read``
    permission can read a template (JWT or ``mk_`` org API key, no team gate —
    Phase 1 templates are org-visible; ``visibility`` and ``owner_team_id``
    exist for Phase 2 but no writer sets a team owner yet), and ``save-as-composite`` can
    copy a pipeline's node ``env_vars`` verbatim, so the template's
    ``sub_pipeline_graph_json`` must never surface a raw secret. Reuses the
    same per-node masker the pipeline graph read applies — no new detection
    logic.
    """
    if not isinstance(graph, dict):
        return {}
    masked = dict(graph)
    nodes = graph.get("nodes")
    if isinstance(nodes, list):
        masked["nodes"] = [mask_pipeline_graph_node(n) if isinstance(n, dict) else n for n in nodes]
    return masked


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/composite-templates", tags=["composite-templates"])


class SelectOption(BaseModel):
    label: str
    value: str


class TargetInjection(BaseModel):
    mode: str = "prompt_replace"
    node_id: str
    injection_point: str = "prompt_template"


class ParameterPort(BaseModel):
    id: str
    name: str
    label: str
    description: str | None = None
    type: Literal["string", "number", "boolean", "select", "model_backend_ref", "schema_ref"]
    required: bool = False
    default_value: Any = None
    multiline: bool = False
    options: list[SelectOption] | None = None
    target_injection: TargetInjection


class CompositeTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    workspace_id: uuid.UUID | None = Field(None, description="Workspace this composite template belongs to (required).")
    description: str | None = Field(None, max_length=2000)
    sub_pipeline_graph_json: dict[str, Any]
    parameter_ports_json: list[ParameterPort] = Field(default_factory=list)
    input_schema_id: uuid.UUID | None = None
    output_schema_id: uuid.UUID | None = None
    parameter_schema_id: uuid.UUID | None = None
    version: str = "1.0.0"


class CompositeTemplateUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = Field(None, max_length=2000)
    sub_pipeline_graph_json: dict[str, Any] | None = None
    parameter_ports_json: list[ParameterPort] | None = None
    input_schema_id: uuid.UUID | None = None
    output_schema_id: uuid.UUID | None = None
    parameter_schema_id: uuid.UUID | None = None
    version: str | None = None


class CompositeTemplateResponse(BaseModel):
    id: uuid.UUID
    organisation_id: uuid.UUID
    name: str
    description: str | None
    sub_pipeline_graph_json: dict[str, Any]
    parameter_ports_json: list[dict[str, Any]]
    input_schema_id: uuid.UUID | None
    output_schema_id: uuid.UUID | None
    parameter_schema_id: uuid.UUID | None
    version: str
    created_by: uuid.UUID = Field(validation_alias="account_id")
    visibility: str = "org"
    owner_team_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True, "populate_by_name": True}


class CompositeTemplateListResponse(BaseModel):
    items: list[CompositeTemplateResponse]
    total: int
    page: int
    page_size: int


def _mask_template_response(template: Any) -> CompositeTemplateResponse:
    """Serialise a template with its sub-pipeline graph nodes masked (FAR-1181).

    Every read surface that returns a CompositeTemplateResponse (list / get /
    create / patch / restore) goes through this so credential-bearing node
    fields can never reach an org member unmasked.
    """
    resp = CompositeTemplateResponse.model_validate(template)
    resp.sub_pipeline_graph_json = _mask_sub_pipeline_graph(resp.sub_pipeline_graph_json)
    return resp


def _template_visible_to(
    template: CompositeTemplate | None,
    principal: TenantPrincipal,
) -> TypeGuard[CompositeTemplate]:
    """Return whether *template* belongs to the caller's organisation (FAR-2681).

    The by-id lookup is already org-scoped by RLS (Postgres) / the tenant
    filter (test SQLite), so a cross-tenant id normally resolves to ``None``.
    This request-time guard is defence-in-depth on the same terms as the
    agents / connectors / model-backends IDOR deny: a route that ever executes
    with RLS inactive (break-glass or misconfigured deployment) must still
    404 a foreign row rather than return it.

    A ``TypeGuard`` so a true result also narrows the ORM row for the caller.
    """
    return template is not None and template.organisation_id == principal.organisation_id


@router.get("")
@handle_db_errors(_CODE_LIST_COMPOSITE_TEMPLATES_ENDPOINT)
async def list_composite_templates_endpoint(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    workspace_id: Annotated[uuid.UUID | None, Query()] = None,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_COMPOSITE_READ),
) -> CompositeTemplateListResponse:
    validate_page(page)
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
            result = await list_composite_templates(
                session,
                org_id=principal.organisation_id,
                workspace_id=workspace_id,
                page=page,
                page_size=page_size,
            )
    except ProgrammingError:
        logger.exception(_CODE_LIST_COMPOSITE_TEMPLATES_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_LIST_COMPOSITE_TEMPLATES_ENDPOINT)
        logger.exception(_CODE_LIST_COMPOSITE_TEMPLATES_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in list_composite_templates_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    return CompositeTemplateListResponse(
        items=[_mask_template_response(t) for t in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


async def _validate_sub_graph_agent_versions(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph: dict[str, Any],
) -> None:
    raw_nodes = graph.get("nodes")
    if not isinstance(raw_nodes, list):
        return
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        node_id = str(raw.get("id") or "")
        if "_resolved_agent_version_id" in raw:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"_resolved_agent_version_id is server-reserved and cannot be supplied by clients (node '{node_id}')",
            )
        raw_version = raw.get("agent_version_id")
        if raw_version is None:
            continue
        node_type = str(raw.get("node_type") or "")
        if node_type not in ("sandbox_agent", "agent"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"agent_version_id is only allowed on sandbox_agent and agent nodes (node '{node_id}' is {node_type or 'unknown'})",
            )
    try:
        await validate_node_agent_version_bindings(session, raw_nodes, org_id, require_uuid_node_ids=False)
    except AgentVersionBindingError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None


async def _validate_sub_graph_environment_profiles(  # NOSONAR S3776 - recursive sub-graph binding validation contract
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    graph: dict[str, Any],
) -> None:
    """Validate a composite template graph via the shared binding helper.

    Templates are org-wide in Phase 1 (``owner_team_id`` is unused until
    Phase 2), so the helper runs in its composite-template mode: it traverses
    nested composite templates, rejects the server-reserved runtime stamp, and
    refuses team-private profiles that an org-wide template cannot safely bind.
    """
    raw_nodes = graph.get("nodes")
    if not isinstance(raw_nodes, list):
        return
    try:
        await validate_node_environment_profile_bindings(
            session,
            raw_nodes,
            org_id,
            None,
            mode="composite_template",
        )
    except EnvironmentProfileBindingError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("composite_template_created", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_CREATE_COMPOSITE_TEMPLATE_ENDPOINT)
async def create_composite_template_endpoint(
    req: CompositeTemplateCreate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("pipeline.create"),
) -> CompositeTemplateResponse:
    workspace_id = require_workspace_id(req.workspace_id)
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
            # FAR-1374: resolve masked echoes first (a graph copied from a
            # masked read has nothing to resolve against on create), then fail
            # closed with 422 on any sentinel the resolve could not map — the
            # template stores the caller's declared credential values as-is.
            graph = dict(req.sub_pipeline_graph_json)
            raw_nodes = graph.get("nodes")
            if isinstance(raw_nodes, list):
                graph["nodes"] = resolve_and_reject_mask_sentinels(list(raw_nodes), [])
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=None,
                incoming_nodes=list(graph.get("nodes") or []),
                stored_nodes=None,
                operation="composite_template.create",
                resource_type="composite_template",
                policy=SecretUsePolicy(is_new_resource=True),
            )
            await _validate_sub_graph_environment_profiles(session, org_id=principal.organisation_id, graph=graph)
            await _validate_sub_graph_agent_versions(session, org_id=principal.organisation_id, graph=graph)
            template = await create_composite_template(
                session,
                org_id=principal.organisation_id,
                workspace_id=workspace_id,
                account_id=principal.account_id,
                name=req.name,
                description=req.description,
                sub_pipeline_graph_json=graph,
                parameter_ports_json=[p.model_dump() for p in req.parameter_ports_json],
                input_schema_id=req.input_schema_id,
                output_schema_id=req.output_schema_id,
                parameter_schema_id=req.parameter_schema_id,
                version=req.version,
            )
            await record_graph_secret_ref_stamps(
                session,
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template.id,
                nodes=list(graph.get("nodes") or []),
            )
        return _mask_template_response(template)
    except ProgrammingError:
        logger.exception(_CODE_CREATE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_CREATE_COMPOSITE_TEMPLATE_ENDPOINT)
        logger.exception(_CODE_CREATE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in create_composite_template_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None


@router.get("/{template_id}")
@handle_db_errors(_CODE_GET_COMPOSITE_TEMPLATE_ENDPOINT)
async def get_composite_template_endpoint(
    template_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_COMPOSITE_READ),
) -> CompositeTemplateResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_credential_scope_for_principal(session, principal)
            template = await get_composite_template(session, template_id)
    except ProgrammingError:
        logger.exception(_CODE_GET_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_GET_COMPOSITE_TEMPLATE_ENDPOINT)
        logger.exception(_CODE_GET_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in get_composite_template_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if not _template_visible_to(template, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    return _mask_template_response(template)


def _build_composite_updates(req: CompositeTemplateUpdate) -> dict[str, Any]:
    """Serialise the PATCH payload, preserving parameter-port dicts."""
    updates: dict[str, Any] = {}
    for k, v in req.model_dump(exclude_unset=True).items():
        if k == "parameter_ports_json" and v is not None:
            updates[k] = [p.model_dump() if isinstance(p, BaseModel) else p for p in v]
        else:
            updates[k] = v
    return updates


async def _resolve_incoming_graph_masks(
    session: AsyncSession,
    template_id: uuid.UUID,
    updates: dict[str, Any],
) -> None:
    """Resolve masked-node echoes against the stored template (FAR-1181/1374).

    FAR-1181 + FAR-1374: a PATCH round-tripping the masked GET must not persist
    mask literals over the template's stored node values (resolve echoes
    against the current template first), and a sentinel the resolve cannot map
    to a stored value is refused 422 rather than silently dropping the key.
    """
    incoming_graph = updates.get("sub_pipeline_graph_json")
    if not isinstance(incoming_graph, dict) or not isinstance(incoming_graph.get("nodes"), list):
        return
    current = await get_composite_template(session, template_id)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    current_graph = current.sub_pipeline_graph_json
    stored_nodes: list[dict[str, Any]] = []
    if isinstance(current_graph, dict) and isinstance(current_graph.get("nodes"), list):
        stored_nodes = [n for n in current_graph["nodes"] if isinstance(n, dict)]
    incoming_graph["nodes"] = resolve_and_reject_mask_sentinels(
        list(incoming_graph["nodes"]),
        stored_nodes,
    )


async def _persist_composite_update(
    session: AsyncSession,
    *,
    template_id: uuid.UUID,
    updates: dict[str, Any],
    principal: TenantPrincipal,
) -> CompositeTemplate | None:
    """Apply the PATCH inside the org-scoped transaction."""
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        current_template = await get_composite_template(session, template_id)
        await _resolve_incoming_graph_masks(session, template_id, updates)
        incoming_graph = updates.get("sub_pipeline_graph_json")
        if isinstance(incoming_graph, dict):
            current_graph = getattr(current_template, "sub_pipeline_graph_json", None) if current_template is not None else None
            current_nodes = list(current_graph.get("nodes") or []) if isinstance(current_graph, dict) else []
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template_id,
                incoming_nodes=list(incoming_graph.get("nodes") or []),
                stored_nodes=current_nodes,
                operation="composite_template.update",
                resource_type="composite_template",
            )
            await _validate_sub_graph_environment_profiles(session, org_id=principal.organisation_id, graph=incoming_graph)
            await _validate_sub_graph_agent_versions(session, org_id=principal.organisation_id, graph=incoming_graph)
        template = await update_composite_template(session, template_id, updates)
        if template is not None and isinstance(incoming_graph, dict):
            await record_graph_secret_ref_stamps(
                session,
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template_id,
                nodes=list(incoming_graph.get("nodes") or []),
            )
        # Refresh the ORM row inside the transaction so the DB-computed
        # ``updated_at`` (onupdate=func.current_timestamp()) is loaded while
        # the transaction is active. A real UPDATE's flush expires it, and
        # reading it after commit in ``_mask_template_response`` raises a
        # Pydantic ValidationError -> 422 "Data validation failed." with the
        # write already committed. A no-op PATCH emitted no UPDATE, so it
        # never expired and returned 200.
        if template is not None:
            await session.refresh(template)
        return template


@router.patch(
    "/{template_id}",
    dependencies=[Depends(audited("composite_template_updated", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_UPDATE_COMPOSITE_TEMPLATE_ENDPOINT)
async def update_composite_template_endpoint(
    template_id: uuid.UUID,
    req: CompositeTemplateUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERM_PIPELINE_UPDATE),
) -> CompositeTemplateResponse:
    updates = _build_composite_updates(req)
    try:
        template = await _persist_composite_update(
            session,
            template_id=template_id,
            updates=updates,
            principal=principal,
        )
    except ProgrammingError:
        logger.exception(_CODE_UPDATE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_UPDATE_COMPOSITE_TEMPLATE_ENDPOINT)
        logger.exception(_CODE_UPDATE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in update_composite_template_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    return _mask_template_response(template)


@router.delete(
    "/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(audited("composite_template_deleted", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_DELETE_COMPOSITE_TEMPLATE_ENDPOINT)
async def delete_composite_template_endpoint(
    template_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("pipeline.delete"),
) -> None:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            deleted = await soft_delete_composite_template(session, template_id)
    except ProgrammingError:
        logger.exception(_CODE_DELETE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_DELETE_COMPOSITE_TEMPLATE_ENDPOINT)
        logger.exception(_CODE_DELETE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in delete_composite_template_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)


@router.post(
    "/{template_id}/restore",
    dependencies=[Depends(audited("composite_template_restored", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_RESTORE_COMPOSITE_TEMPLATE_ENDPOINT)
async def restore_composite_template_endpoint(
    template_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission("pipeline.create"),
) -> CompositeTemplateResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            existing = await get_composite_template(session, template_id, include_deleted=True)
            if existing is not None:
                existing_graph = getattr(existing, "sub_pipeline_graph_json", None)
                existing_nodes = list(existing_graph.get("nodes") or []) if isinstance(existing_graph, dict) else []
                await enforce_graph_secret_use(
                    session,
                    actor=actor_from_principal(principal),
                    org_id=principal.organisation_id,
                    surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                    resource_id=template_id,
                    incoming_nodes=existing_nodes,
                    stored_nodes=existing_nodes,
                    operation="composite_template.restore",
                    resource_type="composite_template",
                    policy=SecretUsePolicy(always_required_reason="restore_requires_secret_use"),
                )
            template = await restore_composite_template(session, template_id)
    except ProgrammingError:
        logger.exception(_CODE_RESTORE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_RESTORE_COMPOSITE_TEMPLATE_ENDPOINT)
        logger.exception(_CODE_RESTORE_COMPOSITE_TEMPLATE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in restore_composite_template_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    return _mask_template_response(template)


# ---------------------------------------------------------------------------
# Editor: open composite sub-pipeline graph for editing
# ---------------------------------------------------------------------------


class EditorGraphResponse(BaseModel):
    """Mirrors the pipeline graph shape but within a composite scope."""

    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


class EditorGraphUpdate(BaseModel):
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


@router.get("/{template_id}/editor")
@handle_db_errors("composite_templates.get_composite_editor_endpoint")
async def get_composite_editor_endpoint(
    template_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_COMPOSITE_READ),
) -> EditorGraphResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_credential_scope_for_principal(session, principal)
            template = await get_composite_template(session, template_id)
    except ProgrammingError:
        logger.exception("composite_templates.get_composite_editor_endpoint")
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in get_composite_editor_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if not _template_visible_to(template, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    graph = template.sub_pipeline_graph_json
    # FAR-1181: mask the same credential-bearing node fields the pipeline graph
    # read masks — an org member opening the composite editor must never see a
    # raw secret regardless of how the template was created.
    masked = _mask_sub_pipeline_graph(graph)
    return EditorGraphResponse(
        nodes=masked.get("nodes", []),
        edges=masked.get("edges", []),
    )


@router.put(
    "/{template_id}/editor",
    dependencies=[Depends(audited("composite_template_editor_saved", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_SAVE_COMPOSITE_EDITOR_ENDPOINT)
async def save_composite_editor_endpoint(
    template_id: uuid.UUID,
    req: EditorGraphUpdate,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERM_PIPELINE_UPDATE),
) -> EditorGraphResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            template = await get_composite_template(session, template_id)
            if template is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
            graph = dict(template.sub_pipeline_graph_json) if template.sub_pipeline_graph_json else {}
            # FAR-1181 + FAR-1374: an editor PUT round-tripping the masked GET
            # resolves mask echoes against the stored template nodes so the mask
            # literals are never persisted over the stored values (parity with
            # the pipeline graph write paths); a sentinel the resolve cannot map
            # to a stored value is refused 422 instead of silently dropped.
            raw_nodes = graph.get("nodes")
            stored_nodes: list[dict[str, Any]] = [n for n in raw_nodes if isinstance(n, dict)] if isinstance(raw_nodes, list) else []
            resolved_nodes = resolve_and_reject_mask_sentinels(list(req.nodes), stored_nodes)
            graph["nodes"] = resolved_nodes
            graph["edges"] = req.edges
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template_id,
                incoming_nodes=resolved_nodes,
                stored_nodes=stored_nodes,
                operation="composite_template.editor_save",
                resource_type="composite_template",
            )
            await _validate_sub_graph_environment_profiles(session, org_id=principal.organisation_id, graph=graph)
            await _validate_sub_graph_agent_versions(session, org_id=principal.organisation_id, graph=graph)
            template = await update_composite_template(
                session,
                template_id,
                {
                    "sub_pipeline_graph_json": graph,
                },
            )
            await record_graph_secret_ref_stamps(
                session,
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template_id,
                nodes=resolved_nodes,
            )
    except ProgrammingError:
        logger.exception(_CODE_SAVE_COMPOSITE_EDITOR_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_SAVE_COMPOSITE_EDITOR_ENDPOINT)
        logger.exception(_CODE_SAVE_COMPOSITE_EDITOR_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in save_composite_editor_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    # FAR-1181: mask the save response too — the editor round-trip never
    # re-displays a raw secret after the write.
    masked = _mask_sub_pipeline_graph(template.sub_pipeline_graph_json)
    return EditorGraphResponse(
        nodes=masked.get("nodes", []),
        edges=masked.get("edges", []),
    )


# ---------------------------------------------------------------------------
# Publish: mark composite as published with a version
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Detect: scan sub-pipeline prompts for {{parameter.*}} placeholders
# ---------------------------------------------------------------------------


class DetectParamsRequest(BaseModel):
    node_ids: list[str] = Field(default_factory=list)
    nodes: list[dict[str, Any]] = Field(default_factory=list)


class DetectParamsResponse(BaseModel):
    ports: list[ParameterPort] = Field(default_factory=list)


# Placeholder format and prompt-bearing fields are shared with the runtime
# expander (farna.core.composite_engine.expander) so detection and expansion
# stay consistent.


def _detect_parameter_ports(nodes: list[dict[str, Any]]) -> list[ParameterPort]:
    """Scan *nodes* for ``{{parameter.<name>}}`` placeholders.

    Each unique placeholder yields one ``ParameterPort`` whose
    ``target_injection.node_id`` points at the first node that referenced it.
    """
    ports: list[ParameterPort] = []
    seen: set[str] = set()
    for node in nodes:
        raw_id = node.get("id")
        node_id = str(raw_id) if raw_id is not None else ""
        for field in _PROMPT_FIELDS:
            text = node.get(field)
            if not isinstance(text, str):
                continue
            for name in _PARAM_PLACEHOLDER_RE.findall(text):
                if name in seen:
                    continue
                seen.add(name)
                ports.append(
                    ParameterPort(
                        id=str(uuid.uuid4()),
                        name=name,
                        label=name.replace("_", " ").title(),
                        description=None,
                        type="string",
                        required=False,
                        default_value=None,
                        multiline=False,
                        options=None,
                        target_injection=TargetInjection(
                            mode="prompt_replace",
                            node_id=node_id,
                            injection_point="prompt_template",
                        ),
                    )
                )
    return ports


# FAR-1472 audit-coverage exemption (audit_coverage_baseline.txt): read-only
# POST - scans the caller-supplied nodes for {{parameter.*}} placeholders and
# returns the detected ports; it persists nothing.
@router.post("/detect-params")
@handle_db_errors("composite_templates.detect_params_endpoint")
async def detect_params_endpoint(
    req: DetectParamsRequest,
    _principal: TenantPrincipal = Depends(get_current_tenant_user),
) -> DetectParamsResponse:
    """Scan sub-pipeline node prompts for ``{{parameter.*}}`` placeholders.

    Best-effort detection: every unique ``{{parameter.<name>}}`` placeholder
    found on the supplied node definitions (``prompt``, ``prompt_template``,
    ``agent_prompt`` fields) yields a ``ParameterPort``. Nodes without matches
    produce no ports, and the frontend merges new ports with existing ones.
    """
    try:
        return DetectParamsResponse(ports=_detect_parameter_ports(req.nodes))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in detect_params_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None


class PublishRequest(BaseModel):
    version: str | None = Field(
        default=None,
        min_length=1,
        pattern=r"^\d+\.\d+\.\d+$",
        description="Override version string, defaults to '1.0.0'",
    )


class PublishResponse(BaseModel):
    id: uuid.UUID
    version: str
    published: bool


@router.post(
    "/{template_id}/publish",
    dependencies=[Depends(audited("composite_template_published", "composite_template", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_PUBLISH_COMPOSITE_ENDPOINT)
async def publish_composite_endpoint(
    template_id: uuid.UUID,
    req: PublishRequest,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(_PERM_PIPELINE_UPDATE),
) -> PublishResponse:
    version = req.version or "1.0.0"
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            current = await get_composite_template(session, template_id)
            current_graph = getattr(current, "sub_pipeline_graph_json", None) if current is not None else None
            current_nodes = list(current_graph.get("nodes") or []) if isinstance(current_graph, dict) else []
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
                resource_id=template_id,
                incoming_nodes=current_nodes,
                stored_nodes=current_nodes,
                operation="composite_template.publish",
                resource_type="composite_template",
                policy=SecretUsePolicy(always_required_reason="publish_requires_secret_use"),
            )
            template = await update_composite_template(session, template_id, {"version": version})
    except ProgrammingError:
        logger.exception(_CODE_PUBLISH_COMPOSITE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, _CODE_PUBLISH_COMPOSITE_ENDPOINT)
        logger.exception(_CODE_PUBLISH_COMPOSITE_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_TEMPORARILY_UNAVAILABLE,
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error in publish_composite_endpoint")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_INTERNAL_SERVER_ERROR,
        ) from None
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_COMPOSITE_TEMPLATE_NOT_FOUND)
    return PublishResponse(id=template.id, version=template.version, published=True)
