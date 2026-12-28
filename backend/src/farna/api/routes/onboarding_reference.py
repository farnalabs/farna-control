"""First-run wizard over the Beta reference stack (WIZ-01, WIZ-02).

Two routes on the onboarding prefix:

* ``GET /api/v1/onboarding/reference-stack`` returns the five guided setup
  steps (Connections, Model routing, Workspace rules, Execution environment,
  Components) with buyer-facing labels, honest states, named remedies and
  per-field provenance. It reads the organisation's connector rows, active
  model backends, workspace-rules view, runner readiness contract and pinned
  version manifest; it accepts a browser JWT or an organisation API key under
  ``pipeline.list``, the same credential basis as the first-run readiness read.
* ``POST /api/v1/onboarding/reference-stack/run`` executes (or replays) the one
  governed ticket-to-PR run on the named Beta stack tuple and returns its
  provenance-labelled receipt. It requires the operator-level
  ``pipeline.create`` permission, fails closed with a named error and remedy
  when a required connection or environment is missing, and reuses the
  ticket-to-PR delivery record as the idempotency backstop so a repeated
  request never creates a second run or pull request.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import _get_engine, get_db_session, require_permission, require_permission_any_credential
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.composition_root.source_host import build_gitlab_source_host_adapter, build_source_host_adapter
from farna.composition_root.tracker import build_jira_tracker_adapter, build_tracker_adapter
from farna.composition_root.workspace_rules import build_workspace_rules_view
from farna.core.audit_coverage import audited
from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.connector_hub import ConnectorHub
from farna.core.first_run.reference_stack import (
    ReferenceStackPreflight,
    ReferenceStackReceipt,
    ReferenceStackRunRefusedError,
    check_reference_stack_run_requirements,
    execute_reference_stack_run,
    load_reference_stack_preflight,
    resolve_reference_stack_run_requirements,
)
from farna.core.secrets_backend import create_secrets_backend
from farna.db.background import background_session
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.settings import get_settings
from farna.tracker_source_host_bindings import (
    build_configured_source_host_binding,
    build_configured_tracker_binding,
)

router = APIRouter(prefix="/api/v1/onboarding", tags=["onboarding"])

_PIPELINE_CREATE_PERMISSION = "pipeline.create"
_REFERENCE_STACK_READ_PERMISSION = "pipeline.list"
_TRACKER_TYPE_LINEAR = "linear"
_TRACKER_TYPE_JIRA = "jira"
_SOURCE_HOST_TYPE_GITHUB = "github"
_SOURCE_HOST_TYPE_GITLAB = "gitlab"


class ReferenceStackRunRequest(BaseModel):
    """The ticket and repository the wizard's governed ticket-to-PR run targets."""

    ticket_ref: str = Field(min_length=1, max_length=255)
    repository: str = Field(min_length=1, max_length=255)
    base_branch: str = Field(default="main", min_length=1, max_length=64)


def _refused_http_error(exc: ReferenceStackRunRefusedError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"error": exc.code, "detail": f"{exc.message} {exc.remedy}"},
    )


@router.get("/reference-stack")
@handle_db_errors("onboarding.get_reference_stack_preflight")
async def get_reference_stack_preflight(
    session: AsyncSession = Depends(get_db_session),
    principal: TenantPrincipal = require_permission_any_credential(_REFERENCE_STACK_READ_PERMISSION),
) -> ReferenceStackPreflight:
    """Return the five guided setup steps for the Beta reference stack."""
    engine_configured = await asyncio.to_thread(docker_engine_configured)
    async with session.begin():
        await set_rls_org(session, principal.organisation_id)
        await set_rls_user_context(session, principal.account_id, principal.org_role)
        return await load_reference_stack_preflight(
            session,
            organisation_id=principal.organisation_id,
            engine_configured=engine_configured,
            workspace_rules_view_builder=build_workspace_rules_view,
        )


def _build_tracker_port(row: ConnectorInstance, connector: Any) -> Any:
    kind = row.connector_type_id.strip().lower() if isinstance(row.connector_type_id, str) else ""
    if kind == _TRACKER_TYPE_LINEAR:
        return build_tracker_adapter(
            connector,
            allowed_operations=row.allowed_operations,
            visibility=row.visibility,
            connector_type_id=row.connector_type_id,
        )
    if kind == _TRACKER_TYPE_JIRA:
        return build_jira_tracker_adapter(
            connector,
            allowed_operations=row.allowed_operations,
            visibility=row.visibility,
            connector_type_id=row.connector_type_id,
        )
    raise ReferenceStackRunRefusedError(
        code="first_run.reference_stack.tracker_connection_unsupported",
        message=f"The connected ticket tracker ({row.connector_type_id}) is not a supported tracker.",
        remedy="Reconnect a supported ticket tracker on the Connections page, then run the wizard again.",
    )


def _build_source_host_port(row: ConnectorInstance, connector: Any) -> Any:
    kind = row.connector_type_id.strip().lower() if isinstance(row.connector_type_id, str) else ""
    if kind == _SOURCE_HOST_TYPE_GITHUB:
        return build_source_host_adapter(
            connector,
            allowed_operations=row.allowed_operations,
            visibility=row.visibility,
            connector_type_id=row.connector_type_id,
        )
    if kind == _SOURCE_HOST_TYPE_GITLAB:
        return build_gitlab_source_host_adapter(
            connector,
            allowed_operations=row.allowed_operations,
            visibility=row.visibility,
            connector_type_id=row.connector_type_id,
        )
    raise ReferenceStackRunRefusedError(
        code="first_run.reference_stack.source_host_connection_unsupported",
        message=f"The connected source host ({row.connector_type_id}) is not a supported source host.",
        remedy="Reconnect a supported source host on the Connections page, then run the wizard again.",
    )


async def resolve_ticket_to_pr_ports(
    *,
    engine: AsyncEngine,
    organisation_id: uuid.UUID,
    tracker_connector_id: uuid.UUID,
    source_host_connector_id: uuid.UUID,
) -> tuple[Any, Any]:
    """Resolve the live tracker and source-host adapters for the chosen connectors.

    The connector rows are read fresh inside a tenant-scoped background session
    and initialised through the connector hub, which decrypts the stored
    credentials once at run start. A missing, inactive or unopenable connection
    fails closed with a named error and remedy rather than falling back to an
    ungoverned path.
    """
    async with background_session(organisation_id, engine=engine) as session:
        rows = (
            (
                await session.execute(
                    select(ConnectorInstance).where(
                        ConnectorInstance.organisation_id == organisation_id,
                        ConnectorInstance.id.in_([tracker_connector_id, source_host_connector_id]),
                        ConnectorInstance.status == "active",
                        ConnectorInstance.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    by_id = {row.id: row for row in rows}
    tracker_row = by_id.get(tracker_connector_id)
    source_host_row = by_id.get(source_host_connector_id)
    if tracker_row is None or source_host_row is None:
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.connection_missing",
            message="A required tracker or source host connection is no longer active.",
            remedy="Open Connections and reconnect the ticket tracker and source host, then run the wizard again.",
        )
    async with AsyncExitStack() as stack:
        async with background_session(organisation_id, engine=engine) as secret_session:
            secrets_backend = create_secrets_backend(
                fernet_key=get_settings().fernet_key,
                session=secret_session,
            )
            hub = await stack.enter_async_context(ConnectorHub(secrets_backend=secrets_backend, org_id=str(organisation_id)))
            await hub.initialise([tracker_row, source_host_row])
        skipped = dict(getattr(hub, "skipped", {}) or {})
        for row in (tracker_row, source_host_row):
            if row.id in skipped:
                raise ReferenceStackRunRefusedError(
                    code="first_run.reference_stack.connection_credentials_invalid",
                    message="A connected tracker or source host could not be opened with its stored credentials.",
                    remedy="Reconnect the ticket tracker and source host on the Connections page with valid credentials, then run the wizard again.",
                )
        tracker_port = _build_tracker_port(tracker_row, hub.get(tracker_row.id))
        source_host_port = _build_source_host_port(source_host_row, hub.get(source_host_row.id))
        return tracker_port, source_host_port


@router.post(
    "/reference-stack/run",
    dependencies=[Depends(audited("onboarding_reference_run", "onboarding", principal_dep=get_current_tenant_user))],
)
@handle_db_errors("onboarding.run_reference_stack")
async def run_reference_stack_endpoint(
    request: ReferenceStackRunRequest,
    session: AsyncSession = Depends(get_db_session),
    engine: AsyncEngine = Depends(_get_engine),
    principal: TenantPrincipal = require_permission(_PIPELINE_CREATE_PERMISSION),
) -> ReferenceStackReceipt:
    """Execute or replay the one governed ticket-to-PR run and return its receipt."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            requirements = await resolve_reference_stack_run_requirements(
                session,
                organisation_id=principal.organisation_id,
            )
            tracker_choice = check_reference_stack_run_requirements(requirements)
            source_host_choice = requirements.source_host
            environment_profile_id = requirements.environment_profile_id
            if source_host_choice is None or environment_profile_id is None:
                raise ReferenceStackRunRefusedError(
                    code="first_run.reference_stack.requirements_missing",
                    message="The wizard setup is incomplete.",
                    remedy="Complete the Connections and Execution environment steps, then run the wizard again.",
                )
            tracker_binding = build_configured_tracker_binding(tracker_choice.connector_type_id, tracker_choice.surface())
            source_host_binding = build_configured_source_host_binding(source_host_choice.connector_type_id, source_host_choice.surface())
            if tracker_binding is None or source_host_binding is None:
                raise ReferenceStackRunRefusedError(
                    code="first_run.reference_stack.connection_capability_missing",
                    message="The connected ticket tracker or source host does not provide the required capabilities.",
                    remedy="Reconnect a supported ticket tracker and source host on the Connections page, then run the wizard again.",
                )
            tracker_connector_id = tracker_choice.instance_id
            source_host_connector_id = source_host_choice.instance_id
            tracker_author = tracker_choice.connector_type_id
        tracker_port, source_host_port = await resolve_ticket_to_pr_ports(
            engine=engine,
            organisation_id=principal.organisation_id,
            tracker_connector_id=tracker_connector_id,
            source_host_connector_id=source_host_connector_id,
        )
        session_factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        return await execute_reference_stack_run(
            session_factory,
            organisation_id=principal.organisation_id,
            account_id=principal.account_id,
            ticket_ref=request.ticket_ref,
            ticket_kind=tracker_choice.connector_type_id,
            repository=request.repository,
            base_branch=request.base_branch,
            tracker=tracker_port,
            source_host=source_host_port,
            tracker_author=tracker_author,
            environment_profile_id=environment_profile_id,
            tracker_binding=tracker_binding,
            source_host_binding=source_host_binding,
        )
    except ReferenceStackRunRefusedError as exc:
        raise _refused_http_error(exc) from exc


__all__ = [
    "ReferenceStackRunRequest",
    "get_reference_stack_preflight",
    "resolve_ticket_to_pr_ports",
    "router",
    "run_reference_stack_endpoint",
]
