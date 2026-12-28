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
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import _get_engine, get_db_session, require_permission, require_permission_any_credential
from farna.api.services.ticket_to_pr_delivery import (
    assemble_source_host_adapter,
    assemble_tracker_adapter,
    connector_team_mismatch_rows,
    initialise_connector_hub,
    load_active_connector_rows,
)
from farna.auth.dependencies import get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.composition_root.workspace_rules import build_workspace_rules_view
from farna.core.audit_coverage import audited
from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.first_run.reference_stack_wizard import (
    ReferenceStackPreflight,
    ReferenceStackReceipt,
    ReferenceStackRunRefusedError,
    check_reference_stack_run_requirements,
    execute_reference_stack_run,
    load_reference_stack_preflight,
    resolve_reference_stack_run_requirements,
)
from farna.core.ticket_to_pr.service import TicketToPrInputError, branch_name_for_ticket
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.rls import set_rls_org, set_rls_user_context
from farna.reference_bindings import SOURCE_HOST_BINDING_IDENTIFIERS, TRACKER_BINDING_IDENTIFIERS
from farna.tracker_source_host_bindings import (
    build_configured_source_host_binding,
    build_configured_tracker_binding,
)

router = APIRouter(prefix="/api/v1/onboarding", tags=["onboarding"])

_PIPELINE_CREATE_PERMISSION = "pipeline.create"
_REFERENCE_STACK_READ_PERMISSION = "pipeline.list"


class ReferenceStackRunRequest(BaseModel):
    """The ticket and repository the wizard's governed ticket-to-PR run targets."""

    ticket_ref: str = Field(min_length=1, max_length=255)
    repository: str = Field(min_length=1, max_length=255)
    base_branch: str = Field(default="main", min_length=1, max_length=64)

    @field_validator("ticket_ref")
    @classmethod
    def _strip_ticket_ref(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("ticket_ref must not be blank")
        try:
            branch_name_for_ticket(stripped)
        except TicketToPrInputError as exc:
            raise ValueError("ticket_ref is not a usable ticket reference") from exc
        return stripped

    @field_validator("repository")
    @classmethod
    def _strip_repository(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("repository must not be blank")
        if any(char.isspace() for char in stripped):
            raise ValueError("repository must not contain whitespace")
        return stripped

    @field_validator("base_branch")
    @classmethod
    def _strip_base_branch(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("base_branch must not be blank")
        if any(char.isspace() for char in stripped):
            raise ValueError("base_branch must not contain whitespace")
        return stripped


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


def _normalised_connector_type(row: ConnectorInstance) -> str:
    raw = row.connector_type_id
    return raw.strip().lower() if isinstance(raw, str) else ""


def _build_tracker_port(row: ConnectorInstance, connector: Any) -> Any:
    kind = _normalised_connector_type(row)
    if kind not in TRACKER_BINDING_IDENTIFIERS:
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.tracker_connection_unsupported",
            message=f"The connected ticket tracker ({row.connector_type_id}) is not a supported tracker.",
            remedy="Reconnect a supported ticket tracker on the Connections page, then run the wizard again.",
        )
    return assemble_tracker_adapter(kind, connector, row)


def _build_source_host_port(row: ConnectorInstance, connector: Any) -> Any:
    kind = _normalised_connector_type(row)
    if kind not in SOURCE_HOST_BINDING_IDENTIFIERS:
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.source_host_connection_unsupported",
            message=f"The connected source host ({row.connector_type_id}) is not a supported source host.",
            remedy="Reconnect a supported source host on the Connections page, then run the wizard again.",
        )
    return assemble_source_host_adapter(kind, connector, row)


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
    credentials once at run start. A missing, inactive, team-private or
    unopenable connection fails closed with a named error and remedy rather
    than falling back to an ungoverned path.
    """
    rows = await load_active_connector_rows(
        organisation_id=organisation_id,
        connector_ids=[tracker_connector_id, source_host_connector_id],
        engine=engine,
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
    if connector_team_mismatch_rows([tracker_row], pipeline_owner_team_id=None):
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.tracker_connection_team_private",
            message="The only active ticket tracker connection is team-private and cannot be used by the organisation-wide wizard.",
            remedy="Open Connections and add an organisation-wide ticket tracker connection, then run the wizard again.",
        )
    if connector_team_mismatch_rows([source_host_row], pipeline_owner_team_id=None):
        raise ReferenceStackRunRefusedError(
            code="first_run.reference_stack.source_host_connection_team_private",
            message="The only active source host connection is team-private and cannot be used by the organisation-wide wizard.",
            remedy="Open Connections and add an organisation-wide source host connection, then run the wizard again.",
        )
    async with AsyncExitStack() as stack:
        hub, skipped = await initialise_connector_hub(
            stack,
            organisation_id=organisation_id,
            engine=engine,
            rows=[tracker_row, source_host_row],
        )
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
    engine_configured = await asyncio.to_thread(docker_engine_configured)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            requirements = await resolve_reference_stack_run_requirements(
                session,
                organisation_id=principal.organisation_id,
                engine_configured=engine_configured,
            )
            tracker_choice, source_host_choice, environment_profile_id = check_reference_stack_run_requirements(requirements)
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
