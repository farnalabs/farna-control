"""Runners aggregate REST API (FAR-591, D5) — the Runners page's read model.

``GET /api/v1/runners/status`` is the ONE endpoint the page's persistent
status strip + Profiles tab consume: per-machine cached probe rows (mapped
to strip states, staleness computed server-side), the worst-of aggregate,
per-profile health + template-drift, and the org's sandbox-concurrency
contract with the engine-resource preflight. EVERYTHING here reads the
``runner_probe_cache`` table — never a synchronous engine probe on the
request path.

``POST /api/v1/runners/profiles/{profile_id}/apply-template`` refreshes the
template-owned fields of a drifted seeded Bundled Runner row (D4's live
drift helper decides; this route only applies).

Authz: the page is an admin surface — the status read requires
``runners.status`` (admin), covering the per-machine strip, the per-profile
health, AND the org sandbox-concurrency contract. It deliberately does NOT
reuse the viewer-granted ``environment_profile.list`` key: the pipeline
editor (member-readable) reads ``GET /api/v1/environment-profiles`` on mount,
so the profile list stays broadly readable while this capacity read does not
(FAR-1955). Apply-template requires ``environment_profile.update``.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import (
    MSG_DATABASE_ERROR_OCCURRED_PLEASE,
    MSG_ENVIRONMENT_PROFILE_NOT_FOUND,
    MSG_FEATURE_NOT_AVAILABLE,
    MSG_UNEXPECTED_ERROR,
)
from farna.api.db_error_handling import handle_db_errors, raise_session_contract_error
from farna.api.dependencies import (
    get_db_session,
    require_feature,
    require_feature_any_credential,
    require_permission,
    require_permission_any_credential,
)
from farna.auth.dependencies import apply_principal_credential_scope, get_current_tenant_user
from farna.auth.jwt import TenantPrincipal
from farna.core.air_gap import air_gap_provider_type_filter
from farna.core.audit_coverage import audited
from farna.core.audit_logger import append_audit_event_isolated
from farna.core.bundled_runner import template_drift_status
from farna.core.bundled_runner.health_probe import (
    PER_CONTAINER_CPU,
    PER_CONTAINER_MEM_MB,
    StripState,
    aggregate_strip_state,
    docker_engine_configured,
    strip_state_for_row,
)
from farna.core.runtime_provider import configured_runner_providers
from farna.core.runtime_provider.process_sandbox import local_runner_status
from farna.core.workspace_allowlist import (
    RunnerWorkspaceFolder,
    WorkspaceFolderAlreadyAllowedError,
    WorkspaceFolderLimitError,
    add_runner_workspace_folder,
    folder_exists_on_disk,
    list_runner_workspace_folders,
    remove_runner_workspace_folder,
)
from farna.core.workspace_paths import (
    WorkspacePathValidationError,
    default_workspace_path,
)
from farna.db.crud.environment_profile import (
    apply_bundled_runner_template,
    list_environment_profiles,
)
from farna.db.crud.run import count_active_runner_dispatches_for_org, get_sandbox_concurrency_limit
from farna.db.crud.runner_probe import (
    PROBE_INTERVAL_SECONDS,
    PROBE_RETENTION_SECONDS,
    PROBE_STALENESS_THRESHOLD_SECONDS,
    list_runner_probe_cache,
    probe_age_seconds,
)
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.rls import set_rls_org, set_rls_user_context

_log = logging.getLogger(__name__)

_CODE_RUNNERS_STATUS = "runners.status"
_CODE_RUNNERS_APPLY_TEMPLATE = "runners.apply_template"
_CODE_RUNNERS_WORKSPACES = "runners.workspaces"
_MSG_ORGANISATION_NOT_FOUND = "Organisation not found."

#: qa F17: the preflight states are a closed contract — Literal types pin
#: the wire shape AND the frontend derives its switches from the same union.
PreflightState = Literal["ok", "exceeds_cpu", "exceeds_mem", "exceeds_cpu_and_mem", "uncapped", "unknown"]

#: FAR-3279: which execution path (if any) can run a sandbox_agent node today.
#:   - "local_sandboxed": an MXC executor resolved AND its host probe succeeded
#:     for the CURRENT executor (within the discovery TTL) — the only proven
#:     state;
#:   - "local_sandboxed_unproven": an executor resolved but its probe failed
#:     (never "available"/proven);
#:   - "engine_configured": no proven local sandbox, but a configured execution
#:     engine (Docker, Kubernetes runtime provider or E2B) is registered;
#:   - "no_execution_path": neither a proven local sandbox nor a configured
#:     execution engine.
LocalExecutionPath = Literal["local_sandboxed", "local_sandboxed_unproven", "engine_configured", "no_execution_path"]


router = APIRouter(
    prefix="/api/v1/runners",
    tags=["runners"],
)


def _engine_gate_snapshot() -> tuple[bool, tuple[str, ...]]:
    return docker_engine_configured(), configured_runner_providers()


class MachineProbeResponse(BaseModel):
    machine_id: str
    state: StripState
    engine_reachable: bool
    images_present: bool | None = None
    probed_at: datetime
    age_seconds: int
    engine_info: dict[str, Any] = Field(default_factory=dict)
    image_checks: dict[str, Any] = Field(default_factory=dict)
    probe_error: str | None = None


class ProfileDriftResponse(BaseModel):
    is_seeded: bool = False
    drifted: bool = False
    drifted_fields: list[str] = Field(default_factory=list)


class ConcurrencyPreflightResponse(BaseModel):
    state: PreflightState
    detail: str | None = None
    engine_cpu_count: int | None = None
    engine_mem_total_mb: int | None = None
    needed_cpu: float | None = None
    needed_mem_mb: int | None = None


class ConcurrencyContractResponse(BaseModel):
    sandbox_concurrency_limit: int | None = None
    is_default: bool = False
    preflight: ConcurrencyPreflightResponse


class ProfileHealthResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    provider_type: str
    image_ref: str | None = None
    #: The resolved profile config (resource limits, hardening, timeout) —
    #: the Bundled Runner detail panel renders its resource-limit summary.
    config_json: dict[str, Any] = Field(default_factory=dict)
    network_policy: str
    persistence_policy: str
    status: str
    #: Worst-of machine strip state for runner_docker rows; null when no
    #: probe applies (Kubernetes / E2B / local tiers are not Docker-probed).
    health_state: StripState | None = None
    #: True when the row can dispatch right now (Docker healthy; a Kubernetes
    #: row only when the Kubernetes runtime provider is registered; an
    #: un-probed non-Kubernetes non-local tier; local only when proven); the
    #: editor greys/hides rows where this is False.
    available: bool
    placeholder_digest: bool = False
    drift: ProfileDriftResponse = Field(default_factory=ProfileDriftResponse)
    #: How many live workspaces are currently provisioned against this
    #: profile. Markers carry NO profile id (node-level binding is post-GA),
    #: so this is the ORG-scoped count of active (running) runs bearing a
    #: live ``runner_docker`` dispatch marker — the same value on every
    #: Bundled profile of the org until per-profile markers land.
    active_workspaces: int = 0


class RunnersStatusResponse(BaseModel):
    aggregate_state: StripState
    #: Docker-specific: False when this deployment has no Docker engine endpoint
    #: that would register (no ``FARNA_CONTROL_DOCKER_HOST``/``DOCKER_HOST``
    #: passing the FAR-1038 TLS gate and import gate). The UI shows a neutral
    #: "not available" state instead of "engine unreachable" for Docker rows
    #: (FAR-2239); a configured-but-failing Docker engine keeps ``True``.
    engine_configured: bool = True
    #: Execution-engine-wide: False when no execution engine at all is
    #: configured (no Docker endpoint that would register, no Kubernetes
    #: runtime provider and no E2B key). Distinct from the Docker-specific
    #: ``engine_configured`` so a Kubernetes- or E2B-only install does not turn
    #: leftover Docker runner rows red.
    execution_engine_configured: bool = True
    probe_interval_seconds: int
    staleness_threshold_seconds: int
    machines: list[MachineProbeResponse] = Field(default_factory=list)
    profiles: list[ProfileHealthResponse] = Field(default_factory=list)
    concurrency: ConcurrencyContractResponse
    #: FAR-3279: the OS-sandboxed local runner's execution-path state, so the
    #: UI can distinguish "local sandbox proven", "resolved but unproven",
    #: "Docker engine only" and "no execution path at all" without claiming a
    #: tier is available when it is not. Optional so older fixtures / clients
    #: that predate the field keep type-checking; the route always populates it.
    execution_path: LocalExecutionPath | None = None
    #: True only when an MXC host probe actually succeeded (never an inference).
    local_runner_proven: bool | None = None


def _preflight(limit_cap: int | None, engine_infos: list[dict[str, Any]]) -> ConcurrencyPreflightResponse:
    """Engine-resource preflight (D5): limit x per-container limits vs ``/info``.

    ``null`` cap → ``uncapped`` (cannot assess host headroom); no engine info
    (engine unreachable / never probed) → ``unknown``.

    qa F7: multi-machine deployments aggregate WORST-OF across machines —
    the minimum reported CPU count and the minimum reported memory — since
    dispatches can land on ANY machine; sizing against the biggest engine
    would overcommit the smallest one.
    """
    if limit_cap is None:
        return ConcurrencyPreflightResponse(
            state="uncapped",
            detail="No concurrency cap is set — host headroom cannot be assessed.",
        )
    cpu_counts = [info["cpu_count"] for info in engine_infos if info.get("cpu_count") is not None]
    mem_totals = [info["mem_total_mb"] for info in engine_infos if info.get("mem_total_mb") is not None]
    cpu_count = min(cpu_counts) if cpu_counts else None
    mem_total_mb = min(mem_totals) if mem_totals else None
    if cpu_count is None and mem_total_mb is None:
        return ConcurrencyPreflightResponse(
            state="unknown",
            detail="Engine resources are unknown (no recent probe result).",
        )
    needed_cpu = limit_cap * PER_CONTAINER_CPU
    needed_mem_mb = limit_cap * PER_CONTAINER_MEM_MB
    over_cpu = cpu_count is not None and needed_cpu > cpu_count
    over_mem = mem_total_mb is not None and needed_mem_mb > mem_total_mb
    if over_cpu and over_mem:
        state = "exceeds_cpu_and_mem"
    elif over_cpu:
        state = "exceeds_cpu"
    elif over_mem:
        state = "exceeds_mem"
    else:
        state = "ok"
    return ConcurrencyPreflightResponse(
        state=state,
        detail=None if state == "ok" else "The concurrency cap exceeds the engine's reported resources.",
        engine_cpu_count=cpu_count,
        engine_mem_total_mb=mem_total_mb,
        needed_cpu=needed_cpu,
        needed_mem_mb=needed_mem_mb,
    )


def _profile_health(
    profile: EnvironmentProfile,
    worst_state: StripState | None,
    active_workspaces: int = 0,
    *,
    local_runner_state: str | None = None,
    kubernetes_configured: bool = False,
) -> ProfileHealthResponse:
    from farna.db.bundled_runner_template import is_placeholder_bundled_runner_image_ref

    drift = template_drift_status(profile)
    provider_type = (profile.provider_type or "").strip().lower()
    is_runner = provider_type == "runner_docker"
    is_kubernetes = provider_type == "kubernetes"
    is_local = provider_type == "local"
    state = worst_state if is_runner else None
    placeholder = is_placeholder_bundled_runner_image_ref(profile.image_ref)
    # Availability: healthy (or an un-probed non-local non-Kubernetes tier)
    # dispatches; the placeholder digest can NEVER provision (no registry image
    # exists). A Kubernetes profile is available ONLY when the Kubernetes
    # runtime provider is registered (it is never Docker-probed). A local
    # profile is available ONLY when the shared local-runner status says
    # "available" (the current executor was probed successfully) — never by
    # default with no executor.
    if placeholder:
        available = False
    elif is_local:
        available = local_runner_state == "available"
    elif is_kubernetes:
        available = kubernetes_configured and bool((profile.image_ref or "").strip())
    elif state is None:
        available = True
    else:
        available = state == "healthy"
    return ProfileHealthResponse(
        id=profile.id,
        name=profile.name,
        description=profile.description,
        provider_type=profile.provider_type,
        image_ref=profile.image_ref,
        config_json=profile.config_json or {},
        network_policy=profile.network_policy,
        persistence_policy=profile.persistence_policy,
        status=profile.status,
        health_state=state,
        available=available,
        placeholder_digest=placeholder,
        drift=ProfileDriftResponse(**drift),
        active_workspaces=active_workspaces if is_runner else 0,
    )


async def _list_all_profiles_for_status(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    provider_types: frozenset[str] | None,
) -> list[EnvironmentProfile]:
    profiles_page: list[EnvironmentProfile] = []
    page = 1
    while True:
        result_page = await list_environment_profiles(
            session,
            org_id=org_id,
            page=page,
            page_size=100,
            provider_types=provider_types,
        )
        profiles_page.extend(result_page.items)
        if page * 100 >= result_page.total or not result_page.items:
            return profiles_page
        page += 1


@router.get("/status", dependencies=[require_feature("environment_profiles")])
@handle_db_errors(_CODE_RUNNERS_STATUS)
async def get_runners_status(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission(_CODE_RUNNERS_STATUS)],
) -> RunnersStatusResponse:
    now = datetime.now(UTC)
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await apply_principal_credential_scope(session, principal)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            all_rows = await list_runner_probe_cache(session, org_id=principal.organisation_id)
            # qa F8: orphaned machine rows are pruned by the probe tick, but
            # the read ALSO bounds by the same retention window so a corpse
            # row (a machine decommissioned mid-window) never pins the
            # worst-of aggregate to "stale" between ticks.
            retention_cutoff = now - timedelta(seconds=PROBE_RETENTION_SECONDS)
            rows = [row for row in all_rows if row.probed_at and row.probed_at >= retention_cutoff]
            # qa F18: paginate the profile read — the single page-1 call
            # silently capped at 100 profiles; loop until the org's rows are
            # exhausted.
            # FAR-1784: air-gap mode filters the SAME provider-type allowlist as
            # ``GET /api/v1/environment-profiles`` (shared helper, no second
            # inline list), so no cloud substrate is offered in the runner
            # choices. The filter rides the query before pagination, so the
            # loop's ``total`` termination condition stays correct.
            provider_types = air_gap_provider_type_filter()
            profiles_page = await _list_all_profiles_for_status(
                session,
                org_id=principal.organisation_id,
                provider_types=provider_types,
            )
            contract = await get_sandbox_concurrency_limit(session, principal.organisation_id)
            # FAR-771: active workspace count = org-scoped running runs with
            # a live runner_docker dispatch marker. Markers carry NO profile
            # id (node-level binding is post-GA), so the value is the same on
            # every Bundled profile of the org — computed once here and
            # threaded through the per-profile detail response.
            active_workspaces = await count_active_runner_dispatches_for_org(session, principal.organisation_id)
    except ProgrammingError:
        _log.exception(_CODE_RUNNERS_STATUS)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "runners.get_runners_status")
        _log.exception(_CODE_RUNNERS_STATUS)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except HTTPException:
        raise
    except Exception as exc:
        _log.exception("Unexpected error reading runners status: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None

    # qa F18: the per-row strip state is computed once here and reused via
    # ``machine_states`` below for both the worst-of aggregate AND the
    # per-profile health — the old code computed the same states three times.
    machines = [
        MachineProbeResponse(
            machine_id=row.machine_id,
            state=strip_state_for_row(
                engine_reachable=row.engine_reachable,
                images_present=row.images_present,
                probed_at=row.probed_at,
                now=now,
            ),
            engine_reachable=row.engine_reachable,
            images_present=row.images_present,
            probed_at=row.probed_at,
            age_seconds=probe_age_seconds(row.probed_at, now),
            engine_info=row.engine_info_json or {},
            image_checks=row.image_checks_json or {},
            probe_error=row.probe_error,
        )
        for row in rows
    ]
    machine_states = [m.state for m in machines]
    aggregate = aggregate_strip_state(machine_states)

    # FAR-3279: resolve the OS-sandboxed local runner through the ONE shared
    # status function (same vocabulary as `farna-control doctor`). This route
    # uses the TTL-cached discovery: a fresh successful platform probe of the
    # CURRENT executor (resolved path + mtime + size) is reused without a
    # subprocess; a miss/expired/absent entry probes now. "available" is NEVER
    # reported without a successful probe of the current executor, and another
    # process's cache is not visible here (the discovery cache is process-local).
    from farna.core.runtime_provider.process_sandbox import local_runner_status

    local_status = await local_runner_status(use_cache=True)

    docker_configured, configured_providers = await asyncio.to_thread(_engine_gate_snapshot)
    kubernetes_configured = "kubernetes" in configured_providers
    execution_engine_configured = docker_configured or kubernetes_configured or "e2b" in configured_providers

    # Per-profile health: runner_docker rows inherit the worst-of machine
    # state (per-machine rows collapse per-profile — the profile executes on
    # whichever machine dispatches, so worst-of is the safe display). With
    # NO machine rows at all (the probe never ran) the aggregate reads
    # "stale" — absent cache must NOT read healthy (the strip shows
    # "status unknown", and the profile row shows the same unknown state).
    profiles = [
        _profile_health(
            p,
            aggregate if p.provider_type == "runner_docker" else None,
            active_workspaces,
            local_runner_state=local_status.state,
            kubernetes_configured=kubernetes_configured,
        )
        for p in profiles_page
    ]

    engine_infos = [m.engine_info for m in machines if m.engine_info]
    concurrency = ConcurrencyContractResponse(
        sandbox_concurrency_limit=contract.cap,
        is_default=contract.is_default,
        preflight=_preflight(contract.cap, engine_infos),
    )

    # Map the shared status onto the route's execution_path vocabulary:
    # available+proven -> local_sandboxed; executor resolved but probe failed
    # -> local_sandboxed_unproven; nothing local -> a configured execution
    # engine (Docker, Kubernetes or E2B), else no execution path at all.
    proven = local_status.state == "available"
    if proven:
        execution_path: LocalExecutionPath = "local_sandboxed"
    elif local_status.state == "executor_unusable":
        execution_path = "local_sandboxed_unproven"
    elif execution_engine_configured:
        execution_path = "engine_configured"
    else:
        execution_path = "no_execution_path"

    return RunnersStatusResponse(
        aggregate_state=aggregate,
        engine_configured=docker_configured,
        execution_engine_configured=execution_engine_configured,
        probe_interval_seconds=PROBE_INTERVAL_SECONDS,
        staleness_threshold_seconds=PROBE_STALENESS_THRESHOLD_SECONDS,
        machines=machines,
        profiles=profiles,
        concurrency=concurrency,
        execution_path=execution_path,
        local_runner_proven=proven,
    )


class ApplyTemplateResponse(BaseModel):
    id: uuid.UUID
    name: str
    image_ref: str | None = None
    network_policy: str
    persistence_policy: str
    config_json: dict[str, Any]
    drift: ProfileDriftResponse


def _apply_response(p: EnvironmentProfile) -> ApplyTemplateResponse:
    drift = template_drift_status(p)
    return ApplyTemplateResponse(
        id=p.id,
        name=p.name,
        image_ref=p.image_ref,
        network_policy=p.network_policy,
        persistence_policy=p.persistence_policy,
        config_json=p.config_json,
        drift=ProfileDriftResponse(**drift),
    )


@router.post(
    "/profiles/{profile_id}/apply-template",
    dependencies=[
        require_feature("environment_profiles"),
        Depends(audited("environment_profile_template_applied", "environment_profile", principal_dep=get_current_tenant_user)),
    ],
)
@handle_db_errors(_CODE_RUNNERS_APPLY_TEMPLATE)
async def apply_template(
    profile_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission("environment_profile.update")],
) -> ApplyTemplateResponse:
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            profile = await apply_bundled_runner_template(session, profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ProgrammingError:
        _log.exception(_CODE_RUNNERS_APPLY_TEMPLATE)
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=MSG_FEATURE_NOT_AVAILABLE,
        ) from None
    except SQLAlchemyError as exc:
        raise_session_contract_error(exc, "runners.apply_template")
        _log.exception(_CODE_RUNNERS_APPLY_TEMPLATE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=MSG_DATABASE_ERROR_OCCURRED_PLEASE,
        ) from None
    except Exception as exc:
        _log.exception("Unexpected error applying runner template: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=MSG_UNEXPECTED_ERROR,
        ) from None
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=MSG_ENVIRONMENT_PROFILE_NOT_FOUND + " (or not a seeded template row)",
        )
    return _apply_response(profile)


# ---------------------------------------------------------------------------
# Host workspace folder allowlist for the built-in runner
# ---------------------------------------------------------------------------

#: Read/capability gate: operators (the floor that configures/run pipelines)
#: can inspect the path-free allowlist summaries and runner readiness so they
#: can pick an allowlisted folder for a profile; the admin Runners page also
#: satisfies it. The resolved absolute host paths stay behind the admin-only
#: management list endpoint. Mutation reuses the admin-only ``runners.status``
#: key (the dedicated runners namespace key already classified admin) rather
#: than inventing a near-colliding permission name.
_WORKSPACE_READ_PERMISSION = "environment_profile.test"
_WORKSPACE_MANAGE_PERMISSION = _CODE_RUNNERS_STATUS


class WorkspaceFolderResponse(BaseModel):
    id: uuid.UUID
    name: str
    path: str
    read_only: bool
    is_default: bool
    created_at: str | None = None


class WorkspaceFolderCreateRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    name: str | None = Field(None, max_length=255)
    read_only: bool = False


class WorkspaceFolderSummary(BaseModel):
    """Path-free allowlist entry usable by an operator to select a folder."""

    id: uuid.UUID
    name: str
    read_only: bool
    is_default: bool
    exists_on_disk: bool | None = None


class RunnerWorkspaceCapabilityResponse(BaseModel):
    """Runner readiness + workspace-selection capability for onboarding.

    Non-sensitive only: carries path-free allowlist summaries (id, name and
    flags — never an absolute host path), so an operator with
    ``environment_profile.test`` can enumerate an allowlisted folder to select.
    The admin-gated management list endpoint remains the one place a resolved
    host path is returned.
    """

    allowlist_enforced: bool = True
    local_runner_available: bool
    local_runner_state: str
    default_workspace_exists: bool
    local_supports_read_only: bool = False
    docker_supports_read_only: bool = True
    docker_engine_configured: bool
    workspace_selection_field: str = "config_json.workspace_folder_id"
    folders: list[WorkspaceFolderSummary] = Field(default_factory=list)


class RunnerWorkspaceFoldersResponse(BaseModel):
    folders: list[WorkspaceFolderResponse]
    capability: RunnerWorkspaceCapabilityResponse


def _workspace_folder_response(folder: RunnerWorkspaceFolder) -> WorkspaceFolderResponse:
    return WorkspaceFolderResponse(
        id=folder.id,
        name=folder.name,
        path=folder.path,
        read_only=folder.read_only,
        is_default=folder.is_default,
        created_at=folder.created_at,
    )


async def _runner_workspace_capability(folders: list[RunnerWorkspaceFolder]) -> RunnerWorkspaceCapabilityResponse:
    """Build the onboarding capability read (readiness + path-free folder summaries)."""
    local_status = await local_runner_status(use_cache=True)
    default_exists = await asyncio.to_thread(lambda: Path(default_workspace_path()).is_dir())
    docker_configured, _providers = await asyncio.to_thread(_engine_gate_snapshot)
    exists_by_id = await asyncio.to_thread(lambda: {folder.id: folder_exists_on_disk(folder) for folder in folders})
    return RunnerWorkspaceCapabilityResponse(
        local_runner_available=local_status.state == "available",
        local_runner_state=local_status.state,
        default_workspace_exists=default_exists,
        docker_engine_configured=docker_configured,
        folders=[
            WorkspaceFolderSummary(
                id=folder.id,
                name=folder.name,
                read_only=folder.read_only,
                is_default=folder.is_default,
                exists_on_disk=exists_by_id[folder.id],
            )
            for folder in folders
        ],
    )


@router.get("/workspaces", dependencies=[require_feature_any_credential("environment_profiles")])
@handle_db_errors(_CODE_RUNNERS_WORKSPACES)
async def list_runner_workspace_folders_route(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential(_WORKSPACE_MANAGE_PERMISSION)],
) -> RunnerWorkspaceFoldersResponse:
    """List the organisation's allowlisted host workspace folders + capability.

    Admin-gated because the response returns resolved absolute host paths;
    operators read the path-free folder summaries and capability from the
    capability endpoint instead.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await apply_principal_credential_scope(session, principal)
            folders = await list_runner_workspace_folders(session, principal.organisation_id)
    except WorkspacePathValidationError as exc:
        _log.exception(_CODE_RUNNERS_WORKSPACES)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Default workspace folder configuration is invalid: {exc}") from exc
    except LookupError as exc:
        _log.exception(_CODE_RUNNERS_WORKSPACES)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ORGANISATION_NOT_FOUND) from exc
    capability = await _runner_workspace_capability(folders)
    return RunnerWorkspaceFoldersResponse(
        folders=[_workspace_folder_response(folder) for folder in folders],
        capability=capability,
    )


@router.get("/workspaces/capability", dependencies=[require_feature_any_credential("environment_profiles")])
@handle_db_errors(_CODE_RUNNERS_WORKSPACES)
async def get_runner_workspace_capability(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission_any_credential(_WORKSPACE_READ_PERMISSION)],
) -> RunnerWorkspaceCapabilityResponse:
    """Runner readiness, default-folder status and path-free allowlist summaries.

    Non-sensitive only: never returns an absolute host path, so an operator
    can enumerate an allowlisted folder (id/name/flags) to select for a profile
    without the admin-only path-returning management list.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            await apply_principal_credential_scope(session, principal)
            folders = await list_runner_workspace_folders(session, principal.organisation_id)
    except WorkspacePathValidationError as exc:
        _log.exception(_CODE_RUNNERS_WORKSPACES)
        # Path-free detail: this endpoint is operator-readable and must never
        # echo a resolved host path (the raw validation message names it).
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Default workspace folder configuration is invalid ({exc.code}).",
        ) from exc
    except LookupError as exc:
        _log.exception(_CODE_RUNNERS_WORKSPACES)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ORGANISATION_NOT_FOUND) from exc
    return await _runner_workspace_capability(folders)


@router.post(
    "/workspaces",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        require_feature("environment_profiles"),
        Depends(
            audited(
                "api_access_post",
                "runner_workspace_folder",
                principal_dep=get_current_tenant_user,
            )
        ),
    ],
)
@handle_db_errors(_CODE_RUNNERS_WORKSPACES)
async def add_runner_workspace_folder_route(
    req: WorkspaceFolderCreateRequest,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission(_WORKSPACE_MANAGE_PERMISSION)],
) -> WorkspaceFolderResponse:
    """Add one canonical host folder to the runner workspace allowlist (admin)."""
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            folder = await add_runner_workspace_folder(
                session,
                principal.organisation_id,
                path=req.path,
                name=req.name,
                read_only=req.read_only,
            )
    except WorkspacePathValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except WorkspaceFolderAlreadyAllowedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except WorkspaceFolderLimitError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ORGANISATION_NOT_FOUND) from exc
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="runner_workspace_folder",
        resource_id=folder.id,
        event_type="runner_workspace_folder_added",
        payload={
            "name": folder.name,
            "read_only": folder.read_only,
            "is_default": folder.is_default,
        },
        log_key="runners.workspace_folder_added_audit_failed",
    )
    return _workspace_folder_response(folder)


@router.delete(
    "/workspaces/{folder_id}",
    dependencies=[
        require_feature("environment_profiles"),
        Depends(
            audited(
                "api_access_delete",
                "runner_workspace_folder",
                principal_dep=get_current_tenant_user,
            )
        ),
    ],
)
@handle_db_errors(_CODE_RUNNERS_WORKSPACES)
async def remove_runner_workspace_folder_route(
    folder_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    principal: Annotated[TenantPrincipal, require_permission(_WORKSPACE_MANAGE_PERMISSION)],
) -> WorkspaceFolderResponse:
    """Remove one folder from the runner workspace allowlist (admin).

    Only the allowlist entry is removed; the host folder and its contents are
    never deleted.
    """
    try:
        async with session.begin():
            await set_rls_org(session, principal.organisation_id)
            await set_rls_user_context(session, principal.account_id, principal.org_role)
            removed = await remove_runner_workspace_folder(session, principal.organisation_id, folder_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_MSG_ORGANISATION_NOT_FOUND) from exc
    if removed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace folder not found in the allowlist.")
    await append_audit_event_isolated(
        session,
        principal,
        resource_type="runner_workspace_folder",
        resource_id=removed.id,
        event_type="runner_workspace_folder_removed",
        payload={
            "name": removed.name,
            "read_only": removed.read_only,
            "is_default": removed.is_default,
        },
        log_key="runners.workspace_folder_removed_audit_failed",
    )
    return _workspace_folder_response(removed)
