"""Pipeline template REST API — browse templates and instantiate pipelines."""

import copy
import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import MSG_INTERNAL_SERVER_ERROR
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import (
    get_db_session,
    require_permission,
    require_permission_any_credential,
)
from farna.api.pagination_params import validate_page
from farna.api.routes._connector_team_gate import enforce_connector_team_gate
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.audit_coverage import audited
from farna.core.library_service.install import (
    TRIGGERS_UNSUPPORTED_MESSAGE,
    ConnectorBindingUnresolvedError,
    copy_template_node_fields,
    materialise_connector_bindings,
    remap_template_node_references,
    template_declares_triggers,
)
from farna.core.secret_use import (
    SURFACE_PIPELINE_NODE_ENV_VAR,
    SecretUsePolicy,
    actor_from_principal,
    enforce_graph_secret_use,
    record_graph_secret_ref_stamps,
)
from farna.core.team_visibility import extract_connector_bindings
from farna.db.crud.pipeline import (
    ManualNodeOutputSchemaError,
    create_pipeline,
    enforce_manual_node_output_schemas,
    strip_declared_policy_gates,
)
from farna.db.crud.template import (
    _agent_count_from_content,
    _preview_data_from_content,
    get_template,
    list_templates,
)
from farna.db.crud.workspace import ensure_default_workspace
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.pipeline_edge import PipelineEdge
from farna.db.rls import set_rls_org, set_rls_user_context

_CODE_TEMPLATES_LIST_TEMPLATES_ENDPOINT = "templates.list_templates_endpoint"
_CODE_TEMPLATES_CREATE_PIPELINE_TEMPLATE = "templates.create_pipeline_from_template_endpoint"

# FAR-2682: browsing the pipeline-template catalogue is a pipeline read. This
# router's write route already gates on ``pipeline.create``, so the read takes
# the pipeline list's viewer-level key rather than a new one — and the
# any-credential variant, because an ``mk_`` org API key already lists
# pipelines (``GET /api/v1/pipelines``, ``pipeline.list``) and reads a pipeline
# graph (``pipeline.graph.read``). A template is that same agents/nodes/edges
# blueprint; refusing the key here made it the one pipeline-shaped catalogue a
# permitted key could not read. The response carries only a preview skeleton
# plus counts — no prompts, node ``env_vars`` or other credential-bearing
# fields.
_PERM_TEMPLATES_LIST = "pipeline.list"


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["templates"])


class TemplateResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    category: str | None
    tags: list[str]
    agent_count: int
    preview_data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def from_primitive(cls, prim: LibraryPrimitive) -> "TemplateResponse":
        content = prim.content_json or {}
        return cls(
            id=prim.id,
            name=prim.name,
            description=prim.description,
            category=prim.category or content.get("category"),
            tags=prim.tags or [],
            agent_count=_agent_count_from_content(content),
            preview_data=_preview_data_from_content(content),
            created_at=prim.created_at,
            updated_at=prim.updated_at,
        )


class TemplateListResponse(BaseModel):
    items: list[TemplateResponse]
    total: int
    page: int
    page_size: int


class FromTemplateResponse(BaseModel):
    pipeline_id: uuid.UUID
    pipeline_name: str
    agent_count: int
    edge_count: int


# FAR-2682: any-credential read. The permission floor is ``pipeline.list``
# (viewer) — this router's write path already requires ``pipeline.create`` — and
# the any-credential variant matches the pipeline list / graph reads an ``mk_``
# key can already make. The org boundary is the RLS org context set below
# (recorded as a comment: a handler docstring would become the public OpenAPI
# description).
@router.get(
    "/templates",
    responses={
        409: {"description": "Conflict"},
        500: {"description": "Internal Server Error"},
        501: {"description": "Not Implemented"},
    },
)
@handle_db_errors(_CODE_TEMPLATES_LIST_TEMPLATES_ENDPOINT)
async def list_templates_endpoint(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    category: str | None = None,
    search: str | None = None,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_PERM_TEMPLATES_LIST),
) -> TemplateListResponse:
    validate_page(page)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            result = await list_templates(
                session,
                org_id=principal.organisation_id,
                page=page,
                page_size=page_size,
                category=category,
                search=search,
            )
        return TemplateListResponse(
            items=[TemplateResponse.from_primitive(p) for p in result.items],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        )
    except HTTPException:
        raise
    except IntegrityError as exc:
        logger.exception(_CODE_TEMPLATES_LIST_TEMPLATES_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A resource with this value already exists",
        ) from exc
    except ProgrammingError as exc:
        logger.exception(_CODE_TEMPLATES_LIST_TEMPLATES_ENDPOINT)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This feature is not available. Run database migrations to enable it.",
        ) from exc
    except Exception as e:
        logger.exception(_CODE_TEMPLATES_LIST_TEMPLATES_ENDPOINT)
        raise HTTPException(status_code=500, detail=MSG_INTERNAL_SERVER_ERROR) from e


def _allocate_template_agent_ids(agent_configs: list[dict[str, Any]]) -> dict[int, uuid.UUID]:
    """One fresh agent id per template agent config, keyed by config index."""
    agent_ids: dict[int, uuid.UUID] = {}
    for idx, _agent_cfg in enumerate(agent_configs):
        agent_ids[idx] = uuid.uuid4()
    return agent_ids


def _resolve_template_nodes(
    graph_nodes: list[dict[str, Any]],
    agent_configs: list[dict[str, Any]],
    agent_ids: dict[int, uuid.UUID],
) -> list[dict[str, Any]]:
    """Resolve template graph nodes to concrete node dicts.

    A node with a valid ``agent_index`` becomes an agent node bound to the
    freshly allocated agent id; anything else becomes a manual step.

    FAR-1666: a template is not a pipeline, so it cannot carry declared policy
    gates (checks/gates are not cloned on create-from-template). Strip any
    ``policy_gate`` block from the source nodes through the shared helper so
    the persisted graph can never hold an INERT declaration, and record what
    was dropped.

    Every other live graph-node field the template declares is carried verbatim
    (connector bindings, router/HITL config, sandbox fields, ...) through the
    shared ``copy_template_node_fields`` helper, so the template path cannot
    silently drop a field the live graph model supports.
    """
    graph_nodes, dropped_policy_gates = strip_declared_policy_gates(graph_nodes)
    if dropped_policy_gates:
        logger.warning(
            "policy_gate declaration(s) stripped when creating a pipeline from template: %s",
            "; ".join(dropped_policy_gates),
        )
    resolved_nodes: list[dict[str, Any]] = []
    # One fresh id per template node, keyed by its template id, so nested
    # Router/HITL references can be remapped onto the same ids the nodes get.
    node_id_map: dict[str, str] = {node["id"]: str(uuid.uuid4()) for node in graph_nodes if isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"]}
    for node in graph_nodes:
        agent_idx = node.get("agent_index", -1)
        is_agent = isinstance(agent_idx, int) and not isinstance(agent_idx, bool) and agent_idx >= 0 and agent_idx in agent_ids
        resolved_node = copy_template_node_fields(node)
        template_node_id = node.get("id")
        resolved_node["id"] = (node_id_map.get(template_node_id) if isinstance(template_node_id, str) else None) or str(uuid.uuid4())
        remap_template_node_references(resolved_node, node_id_map)
        resolved_node.setdefault("position", {"x": 100, "y": 100})

        if is_agent:
            resolved_node["node_type"] = node.get("node_type", "agent")
            resolved_node["agent_id"] = str(agent_ids[agent_idx])
            resolved_node.setdefault("label", agent_configs[agent_idx].get("name", ""))
        else:
            resolved_node["node_type"] = node.get("node_type", "manual")
            resolved_node.setdefault("label", "Manual Step")
            if resolved_node["node_type"] == "manual":
                # FAR-889: carry every output-schema form through so the
                # write-path guard accepts template manual gates.
                resolved_node["output_schema_id"] = node.get("output_schema_id")
        resolved_nodes.append(resolved_node)
    return resolved_nodes


async def _persist_template_edges(
    session: AsyncSession,
    edges: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    resolved_nodes: list[dict[str, Any]],
    pipeline_id: uuid.UUID,
    organisation_id: uuid.UUID,
    owner_team_id: uuid.UUID | None = None,
) -> list[Any]:
    """Create PipelineEdge rows for the template's edges; flush and return them.

    Edges whose endpoints don't map to a resolved node id are skipped. The
    flush runs inside the caller's transaction.
    """
    persisted_edges: list[PipelineEdge] = []

    source_map = {n.get("id", str(i)): resolved_nodes[i]["id"] for i, n in enumerate(graph_nodes)}

    for edge in edges:
        source_id = source_map.get(edge.get("source_node_id", ""))
        target_id = source_map.get(edge.get("target_node_id", ""))
        if source_id is None or target_id is None:
            continue
        # FAR-2927: ``on_failure_target`` is a node reference, so remap it onto
        # the materialised node ids exactly like the endpoints.
        failure_target = edge.get("on_failure_target")
        if isinstance(failure_target, str) and failure_target in source_map:
            failure_target = source_map[failure_target]
        default_target = edge.get("default_target")
        if isinstance(default_target, str) and default_target in source_map:
            default_target = source_map[default_target]
        pe = PipelineEdge(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            pipeline_id=pipeline_id,
            # ADR 070 Phase 1A: the template's edges become the new pipeline's
            # live graph, so they take its owner (migration 0369).
            owner_team_id=owner_team_id,
            source_node_id=uuid.UUID(source_id),
            target_node_id=uuid.UUID(target_id),
            edge_type=edge.get("edge_type", "normal"),
            condition_expression=edge.get("condition_expression"),
            hitl_review_config=edge.get("hitl_review_config"),
            retry=copy.deepcopy(edge.get("retry")),
            on_failure_target=failure_target,
            max_iterations=edge.get("max_iterations"),
            default_target=default_target,
            source_port=edge.get("source_port", "out"),
            target_port=edge.get("target_port", "in"),
        )
        session.add(pe)
        persisted_edges.append(pe)

    await session.flush()
    return persisted_edges


_TEMPLATE_CREATE_PERMISSION = require_permission("pipeline.create")


async def _enforce_connector_team_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    owner_team_id: uuid.UUID | None,
    bindings: list[dict[str, Any]],
) -> None:
    """Refuse a from-template graph that pins another team's private connector.

    FAR-1515 MAJOR 4 parity with every other graph-save path: the connector
    bindings this route persists are the same ones the REST/MCP graph writers
    gate, so a team pipeline must not inherit another team's team-private
    connector. The shared predicate lives in ``api/routes/_connector_team_gate``,
    which imports the team-visibility helpers from the service layer
    (``farna.core.team_visibility``, never from another route module). An empty
    binding list has nothing to judge; this wrapper exists only so the route
    handler keeps its call site.
    """
    await enforce_connector_team_gate(
        session,
        org_id=org_id,
        owner_team_id=owner_team_id,
        bindings=bindings,
    )


@router.post(
    "/pipelines/from-template/{template_id}",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("pipeline_created_from_template", "pipeline", principal_dep=get_current_tenant_user))],
)
@handle_db_errors(_CODE_TEMPLATES_CREATE_PIPELINE_TEMPLATE)
async def create_pipeline_from_template_endpoint(
    template_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = _TEMPLATE_CREATE_PERMISSION,
) -> FromTemplateResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            template = await get_template(session, template_id, org_id=principal.organisation_id)
        if template is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Template not found",
            )

        content = template.content_json or {}
        # A template cannot materialise triggers (this route creates no Trigger
        # rows), so a template that declares one is refused loudly rather than
        # installed with a trigger that would never fire.
        if template_declares_triggers(content):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Pipeline template '{template.name}' declares triggers; {TRIGGERS_UNSUPPORTED_MESSAGE}.",
            )
        agent_configs: list[dict[str, Any]] = content.get("agents", [])
        graph_nodes: list[dict[str, Any]] = content.get("graph_nodes", [])
        edges: list[dict[str, Any]] = content.get("edges", [])
        # FAR-1666: this writer persists ``graph_nodes_json`` directly and cannot
        # carry the template's declared policy gates (checks/gates are not cloned),
        # so ``_resolve_template_nodes`` strips any ``policy_gate`` block through
        # the shared helper and records a warning rather than failing or storing
        # an INERT declaration.

        agent_ids = _allocate_template_agent_ids(agent_configs)
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)

            resolved_nodes = _resolve_template_nodes(graph_nodes, agent_configs, agent_ids)
            # FAR-2887: a template's connector binding names a TYPE, never a
            # live instance here. Resolve to an ACTIVE instance in this org and
            # rewrite to the live ``ConnectorBinding`` shape BEFORE any write; an
            # unresolvable type is a loud 422 (arm below), so a foreign binding
            # is never persisted.
            await materialise_connector_bindings(session, principal.organisation_id, resolved_nodes, item_name=template.name)
            # FAR-889: reject manual nodes without output schemas at write time.
            enforce_manual_node_output_schemas(resolved_nodes)
            # FAR-3193: refuse a sandbox node whose command configuration the
            # run snapshot would reject, BEFORE any row is written. This writer
            # persists ``graph_nodes_json`` directly; it creates no Agent rows
            # (the template binds agents by index to freshly allocated ids), so
            # the shared overlay loader is a no-op here and the check runs
            # against the node's own commands — exactly what the run
            # evaluates. It routes through the SHARED
            # ``validate_sandbox_command_overlay`` helper (never a copy of the
            # rule) and is deliberately not the full ``validate_definition``.
            from farna.core.graph_validator import validate_sandbox_command_overlay

            sandbox_overlay = await validate_sandbox_command_overlay({"nodes": resolved_nodes}, session, name_bound_agent=True)
            if not sandbox_overlay.is_valid:
                first_error = next(issue for issue in sandbox_overlay.issues if issue.severity == "error")
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=first_error.message,
                )

            # FAR-3512: this writer persists graph_nodes_json directly, so it
            # must run the same node environment-profile validation (flag, type,
            # same-org existence, team visibility) as every pipeline graph writer
            # BEFORE creating the pipeline row.
            from farna.api.routes.pipelines import (
                _validate_node_agent_version_bindings,
                _validate_node_environment_profile_bindings,
            )

            await _validate_node_environment_profile_bindings(
                session,
                resolved_nodes,
                principal.organisation_id,
                None,
            )
            await enforce_graph_secret_use(
                session,
                actor=actor_from_principal(principal),
                org_id=principal.organisation_id,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=None,
                incoming_nodes=resolved_nodes,
                stored_nodes=None,
                operation="templates.create_pipeline",
                resource_type="pipeline",
                policy=SecretUsePolicy(is_new_resource=True, copy_or_import=True),
                audit_context={"template_id": str(template_id)},
            )
            await _validate_node_agent_version_bindings(
                session,
                resolved_nodes,
                principal.organisation_id,
            )

            workspace = await ensure_default_workspace(
                session,
                org_id=principal.organisation_id,
                created_by=principal.account_id,
            )
            pipeline = await create_pipeline(
                session,
                org_id=principal.organisation_id,
                name=f"{template.name} (from template)",
                account_id=principal.account_id,
                description=template.description or f"Created from template: {template.name}",
                workspace_id=workspace.id,
                org_role=principal.org_role,
            )

            pipeline.graph_nodes_json = resolved_nodes
            await record_graph_secret_ref_stamps(
                session,
                org_id=principal.organisation_id,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=pipeline.id,
                nodes=resolved_nodes,
                pipeline_default_profile_id=getattr(pipeline, "environment_profile_id", None),
            )
            # FAR-1515 MAJOR 4 parity: the materialised graph must not pin a
            # team-private connector from another team; the named 409 rolls the
            # whole create back.
            await _enforce_connector_team_gate(
                session,
                org_id=principal.organisation_id,
                owner_team_id=pipeline.owner_team_id,
                bindings=extract_connector_bindings(resolved_nodes),
            )

            persisted_edges = await _persist_template_edges(
                session,
                edges,
                graph_nodes,
                resolved_nodes,
                pipeline.id,
                principal.organisation_id,
                pipeline.owner_team_id,
            )

        return FromTemplateResponse(
            pipeline_id=pipeline.id,
            pipeline_name=pipeline.name,
            agent_count=len(agent_configs),
            edge_count=len(persisted_edges),
        )
    except HTTPException:
        raise
    except IntegrityError as exc:
        logger.exception(_CODE_TEMPLATES_CREATE_PIPELINE_TEMPLATE)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A resource with this value already exists",
        ) from exc
    except ProgrammingError as exc:
        logger.exception(_CODE_TEMPLATES_CREATE_PIPELINE_TEMPLATE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This feature is not available. Run database migrations to enable it.",
        ) from exc
    except ManualNodeOutputSchemaError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ConnectorBindingUnresolvedError as exc:
        # FAR-2887: the template bound a connector type this organisation has no
        # active instance for — refuse clearly (422) rather than persist a
        # binding the live write model rejects and the node could never resolve.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None
    except Exception as e:
        logger.exception(_CODE_TEMPLATES_CREATE_PIPELINE_TEMPLATE)
        raise HTTPException(  # NOSONAR S8415 - response documented by the shared error handler
            status_code=500, detail=MSG_INTERNAL_SERVER_ERROR
        ) from e
