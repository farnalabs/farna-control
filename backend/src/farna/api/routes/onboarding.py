"""First-run onboarding REST API."""

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session, require_permission, require_permission_any_credential
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.auth.permissions import PIPELINE_CREATE_PERMISSION
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event_isolated
from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.first_run import FirstRunReadiness, build_first_run_readiness, read_onboarding_dismissed
from farna.core.onboarding_jobs.preflight import (
    RunnerPreflightRequest,
    RunnerPreflightResponse,
    build_runner_preflight,
)
from farna.core.repository_probe import RepositoryProbeResult, probe_repository_path
from farna.db.crud.agent import create_agent
from farna.db.crud.pipeline import GraphWriteActor, create_pipeline, replace_pipeline_graph
from farna.db.crud.schema import create_schema, create_schema_version
from farna.db.crud.workspace import ensure_default_workspace
from farna.db.models.model_backend import ModelBackend
from farna.db.models.onboarding_dismissal import OnboardingDismissal
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import Settings, get_settings

_ONBOARDING_RESOURCE = "onboarding"
router = APIRouter(prefix="/api/v1/onboarding", tags=[_ONBOARDING_RESOURCE])

_TRUTH_CLASSIFIER_NAME = "Truth Classifier"
_STATEMENT_KEY = "statement"
_STRING_TYPE = "string"


class DismissResponse(BaseModel):
    dismissed: bool


class RepositoryProbeRequest(BaseModel):
    stack_id: str = Field(min_length=1)
    repository_path: str = Field(min_length=1)


class SeedExamplesResponse(BaseModel):
    agent_id: uuid.UUID | None = None
    schema_id: uuid.UUID | None = None
    pipeline_id: uuid.UUID | None = None


class StarterPipelineResponse(BaseModel):
    pipeline_id: uuid.UUID
    name: str


async def _record_dismissal(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
) -> None:
    """Record the caller's dismissal, idempotent under concurrent requests.

    Savepoint + ``IntegrityError`` recovery on the (org, account) unique key,
    matching ``seed_demo``: a concurrent POST /dismiss that loses the insert
    race rolls back only its own savepoint, then confirms the winning row is
    present (re-raising if the violation was some other integrity failure).
    """
    dismissal = OnboardingDismissal(organisation_id=org_id, account_id=account_id)
    try:
        async with session.begin_nested():
            session.add(dismissal)
            await session.flush()
    except IntegrityError:
        if not await read_onboarding_dismissed(session, org_id, account_id):
            raise


@router.get("/first-run")
@handle_db_errors("onboarding.get_first_run_readiness")
async def get_first_run_readiness(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential("pipeline.list"),
) -> FirstRunReadiness:
    """Per-step readiness for the first-run setup wizard.

    Reports whether an active model backend, a runnable pipeline and a
    successful run exist, plus the bundled runner's readiness as an explicit
    ``ready`` / ``not_ready`` / ``unknown`` (never an invented green) and a
    per-caller ``should_show`` that is true only when this caller can complete
    at least one outstanding step and has not dismissed the wizard. The first
    run is the in-process workflow, so runner readiness is reported but is not
    required to complete it. Every action behind these steps stays authorised
    by its own route.
    """
    engine_configured = await asyncio.to_thread(docker_engine_configured)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        return await build_first_run_readiness(
            session,
            org_id=principal.organisation_id,
            account_id=principal.account_id,
            org_role=principal.org_role,
            key_grants=principal.key_grants,
            engine_configured=engine_configured,
        )


@router.post(
    "/runner-preflight",
    dependencies=[Depends(audited("onboarding_runner_preflight", _ONBOARDING_RESOURCE, principal_dep=get_current_tenant_user))],
)
@handle_db_errors("onboarding.runner_preflight")
async def runner_preflight(
    request: RunnerPreflightRequest,
    http_request: Request,
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(PIPELINE_CREATE_PERMISSION),
) -> RunnerPreflightResponse:
    """Validate the selected runner without selecting a fallback.

    The response carries only observed, path-free facts. A refusal is a typed
    response because the onboarding step renders the reason in place rather than
    hiding it behind a generic 500.
    """
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        response = await build_runner_preflight(
            session,
            org_id=principal.organisation_id,
            request=request,
        )
    if response.state == "refused":
        http_request.state.audit_no_change = True
        await append_audit_event_isolated(
            session,
            principal,
            resource_type="environment_profile",
            resource_id=request.profile_id,
            event_type="onboarding_runner_preflight_refused",
            payload={"job": request.job.value, "error_code": response.error_code or "unknown"},
            log_key="onboarding.runner_preflight_audit_failed",
        )
    return response


@router.post(
    "/repository-probe",
    dependencies=[Depends(audited("repository_probed", "repository", principal_dep=get_current_tenant_user))],
)
async def probe_repository_endpoint(
    request: RepositoryProbeRequest,
    principal: TenantPrincipal = require_permission(PIPELINE_CREATE_PERMISSION),
    settings: Settings = Depends(get_settings),
) -> RepositoryProbeResult:
    """Probe a repository for a named supported stack tuple.

    Returns a pass result with the discovered toolchain, lint and test commands
    recorded with provenance, or a decline result with a named reason the
    wizard shows before stopping. The probe never guesses and never claims
    support for a repository outside the named stack tuple. Requires the
    operator-level ``pipeline.create`` permission because it reads fixed
    configuration file names from an operator-supplied path.
    """
    del principal
    return await asyncio.to_thread(
        probe_repository_path,
        request.stack_id,
        request.repository_path,
        base_root=(settings.repository_probe_root or "").strip() or None,
    )


@router.post(
    "/dismiss",
    dependencies=[Depends(audited("onboarding_dismissed", _ONBOARDING_RESOURCE, principal_dep=get_current_tenant_user))],
)
@handle_db_errors("onboarding.dismiss")
async def dismiss_onboarding(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = Depends(get_current_tenant_user),
) -> DismissResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        await _record_dismissal(session, principal.organisation_id, principal.account_id)

    return DismissResponse(dismissed=True)


@router.post(
    "/seed-examples",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("onboarding_examples_seeded", _ONBOARDING_RESOURCE, principal_dep=get_current_tenant_user))],
)
@handle_db_errors("onboarding.seed_examples")
async def seed_examples(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(PIPELINE_CREATE_PERMISSION),
    _agent_perm: TenantPrincipal = require_permission("agent.create"),
    _schema_perm: TenantPrincipal = require_permission("schema.create"),
) -> SeedExamplesResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        mb_result = await session.execute(select(ModelBackend).where(ModelBackend.organisation_id == principal.organisation_id).limit(1))
        model_backend = mb_result.scalar_one_or_none()
        if model_backend is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=("Cannot seed example primitives: no AI model backend is configured for this org. Configure an AI model backend first, then seed the examples again."),
            )

        workspace = await ensure_default_workspace(
            session,
            org_id=principal.organisation_id,
            created_by=principal.account_id,
        )
        truth_schema = await create_schema(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace.id,
            name=_TRUTH_CLASSIFIER_NAME,
            account_id=principal.account_id,
            description="Classifies statements as TRUE, FALSE, or UNDETERMINED.",
        )

        definition_json: dict[str, Any] = {
            "type": "object",
            "properties": {
                _STATEMENT_KEY: {"type": _STRING_TYPE},
                "classification": {"type": _STRING_TYPE, "enum": ["TRUE", "FALSE", "UNDETERMINED"]},
                "confidence": {"type": "number"},
            },
            "required": [_STATEMENT_KEY, "classification", "confidence"],
        }
        await create_schema_version(
            session,
            org_id=principal.organisation_id,
            schema_id=truth_schema.id,
            version="1.0",
            version_number=1,
            definition_json=definition_json,
            account_id=principal.account_id,
            published=True,
        )

        statement_schema = await create_schema(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace.id,
            name="Statement Input",
            account_id=principal.account_id,
            description="Input schema containing a single statement string.",
        )
        statement_def: dict[str, Any] = {
            "type": "object",
            "properties": {
                _STATEMENT_KEY: {"type": _STRING_TYPE},
            },
            "required": [_STATEMENT_KEY],
        }
        await create_schema_version(
            session,
            org_id=principal.organisation_id,
            schema_id=statement_schema.id,
            version="1.0",
            version_number=1,
            definition_json=statement_def,
            account_id=principal.account_id,
            published=True,
        )

        agent = await create_agent(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace.id,
            name=_TRUTH_CLASSIFIER_NAME,
            account_id=principal.account_id,
            is_executable=True,
            input_schema_id=statement_schema.id,
            input_schema_version="1.0",
            output_schema_id=truth_schema.id,
            output_schema_version="1.0",
            prompt_template=("Classify the following statement as TRUE, FALSE, or UNDETERMINED. Respond with a JSON object containing 'classification' and 'confidence'."),
            model_backend_id=model_backend.id,
        )
        agent_id = agent.id

        pipeline = await create_pipeline(
            session,
            org_id=principal.organisation_id,
            name="Truth Classifier Pipeline",
            account_id=principal.account_id,
            description="Classifies statements using the Truth Classifier agent.",
            workspace_id=workspace.id,
            org_role=principal.org_role,
        )

        node_id = uuid.uuid4()
        nodes = [
            {
                "id": str(node_id),
                "node_type": "agent",
                "position": {"x": 250, "y": 200},
                "label": _TRUTH_CLASSIFIER_NAME,
                "output_schema_id": str(truth_schema.id),
                "agent_id": str(agent_id),
                "connector_binding": None,
                "role": None,
                "autonomy_recommendation": None,
                "composite_ref": None,
                "composite_parameter_values": None,
                "composite_input_mapping": None,
                "composite_output_mapping": None,
            }
        ]
        await replace_pipeline_graph(
            session,
            pipeline_id=pipeline.id,
            org_id=principal.organisation_id,
            nodes=nodes,
            edges=[],
            actor=GraphWriteActor(
                is_privileged=True,
                caller_type="rest",
                account_id=principal.account_id,
            ),
        )

    return SeedExamplesResponse(
        agent_id=agent_id,
        schema_id=truth_schema.id,
        pipeline_id=pipeline.id,
    )


@router.post(
    "/starter-pipeline",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited("starter_pipeline_created", _ONBOARDING_RESOURCE, principal_dep=get_current_tenant_user))],
)
@handle_db_errors("onboarding.create_starter_pipeline")
async def create_starter_pipeline(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission(PIPELINE_CREATE_PERMISSION),
    _schema_perm: TenantPrincipal = require_permission("schema.create"),
) -> StarterPipelineResponse:
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)

        workspace = await ensure_default_workspace(
            session,
            org_id=principal.organisation_id,
            created_by=principal.account_id,
        )
        schema = await create_schema(
            session,
            org_id=principal.organisation_id,
            workspace_id=workspace.id,
            name="Starter Pipeline Schema",
            account_id=principal.account_id,
            description="Auto-generated schema for the SDLC starter pipeline.",
        )
        pipeline = await create_pipeline(
            session,
            org_id=principal.organisation_id,
            name="SDLC Starter Pipeline",
            account_id=principal.account_id,
            description=("A starter pipeline mapping your SDLC workflow. Customise each stage to match your team's process."),
            workspace_id=workspace.id,
            org_role=principal.org_role,
        )

        schema_id = schema.id
        node_defs = [
            ("Task Review", 50, 200),
            ("Development", 350, 200),
            ("Review & QA", 650, 200),
            ("Promote to Staging", 950, 200),
            ("Promote to Prod", 1250, 200),
        ]

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        prev_id: uuid.UUID | None = None
        for label, x, y in node_defs:
            node_id = uuid.uuid4()
            nodes.append(
                {
                    "id": str(node_id),
                    "node_type": "manual",
                    "position": {"x": x, "y": y},
                    "label": label,
                    "output_schema_id": str(schema_id),
                    "agent_id": None,
                    "connector_binding": None,
                    "role": None,
                    "autonomy_recommendation": None,
                    "composite_ref": None,
                    "composite_parameter_values": None,
                    "composite_input_mapping": None,
                    "composite_output_mapping": None,
                }
            )
            if prev_id is not None:
                edges.append(
                    {
                        "id": str(uuid.uuid4()),
                        "source_node_id": str(prev_id),
                        "target_node_id": str(node_id),
                        "edge_type": "normal",
                        "condition_expression": None,
                        "hitl_review_config": None,
                    }
                )
            prev_id = node_id

        await replace_pipeline_graph(
            session,
            pipeline_id=pipeline.id,
            org_id=principal.organisation_id,
            nodes=nodes,
            edges=edges,
            actor=GraphWriteActor(
                is_privileged=True,
                caller_type="rest",
                account_id=principal.account_id,
            ),
        )

    return StarterPipelineResponse(
        pipeline_id=pipeline.id,
        name=pipeline.name,
    )
