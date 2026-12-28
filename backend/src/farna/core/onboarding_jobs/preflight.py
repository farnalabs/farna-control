"""Fail-closed runner preflight for the first-run onboarding flow."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.bundled_runner.health_probe import docker_engine_configured
from farna.core.first_run.readiness import resolve_runner_readiness
from farna.core.onboarding_jobs.contracts import CredentialScopeError, JobKind, validate_credential_scopes
from farna.core.runtime_provider import configured_runner_providers
from farna.core.runtime_provider.process_sandbox import local_runner_status
from farna.core.workspace_allowlist import get_runner_workspace_folder
from farna.core.workspace_selection import (
    SUPPORTED_WORKSPACE_PROVIDERS,
    WorkspaceSelectionRefusedError,
    validate_profile_workspace_selection_for_dispatch,
)
from farna.db.bundled_runner_template import is_placeholder_bundled_runner_image_ref
from farna.db.crud.runner_probe import list_runner_probe_cache
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.execution_environment_capabilities import (
    execution_environment_capabilities_for_provider_type,
)

PreflightState = Literal["ready", "refused"]
STATUS_FIELD = "status"
SELECTED_KEY = "selected"
READ_ONLY_KEY = "read_only"
FOLDER_ID_KEY = "folder_id"
NAME_KEY = "name"
IS_DEFAULT_KEY = "is_default"
ID_KEY = "id"
ACTIVE_VALUE = "active"


class RunnerPreflightRequest(BaseModel):
    profile_id: uuid.UUID
    job: JobKind
    required_capabilities: list[str] = Field(default_factory=list)
    credential_scopes: list[str] = Field(default_factory=list)
    read_only: bool = False
    source_ref: str | None = None
    source_sha: str | None = None
    model_backend_id: uuid.UUID | None = None


class RunnerPreflightResponse(BaseModel):
    state: PreflightState
    profile_id: uuid.UUID
    profile_name: str
    provider_type: str
    runner: str
    workspace: dict[str, Any]
    capabilities: list[str]
    missing_capabilities: list[str] = Field(default_factory=list)
    source: dict[str, str | None] = Field(default_factory=dict)
    model: dict[str, str | None] = Field(default_factory=dict)
    error_code: str | None = None
    detail: str | None = None


def _refused(
    request: RunnerPreflightRequest,
    profile: EnvironmentProfile | None,
    code: str,
    detail: str,
    *,
    capabilities: Iterable[str] = (),
) -> RunnerPreflightResponse:
    return RunnerPreflightResponse(
        state="refused",
        profile_id=profile.id if profile is not None else request.profile_id,
        profile_name=profile.name if profile is not None else "",
        provider_type=profile.provider_type if profile is not None else "",
        runner=profile.name if profile is not None else "",
        workspace={},
        capabilities=sorted(capabilities),
        source={"ref": request.source_ref, "sha": request.source_sha},
        model={ID_KEY: str(request.model_backend_id) if request.model_backend_id else None, STATUS_FIELD: None},
        error_code=code,
        detail=detail,
    )


async def _workspace_summary(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    profile: EnvironmentProfile,
) -> dict[str, Any]:
    raw = (profile.config_json or {}).get("workspace_folder_id") if isinstance(profile.config_json, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return {SELECTED_KEY: False, "mode": "ephemeral"}
    try:
        folder_id = uuid.UUID(raw)
    except ValueError:
        return {SELECTED_KEY: True, FOLDER_ID_KEY: None, NAME_KEY: None, READ_ONLY_KEY: None, IS_DEFAULT_KEY: None}
    folder = await get_runner_workspace_folder(session, org_id, folder_id, seed_default=False)
    if folder is None:
        return {SELECTED_KEY: True, FOLDER_ID_KEY: str(folder_id), NAME_KEY: None, READ_ONLY_KEY: None, IS_DEFAULT_KEY: None}
    return {
        SELECTED_KEY: True,
        FOLDER_ID_KEY: str(folder.id),
        NAME_KEY: folder.name,
        READ_ONLY_KEY: folder.read_only,
        IS_DEFAULT_KEY: folder.is_default,
    }


async def _runner_available(session: AsyncSession, org_id: uuid.UUID, profile: EnvironmentProfile) -> bool:
    provider = str(profile.provider_type or "").strip().lower()
    if provider == "local":
        local = await local_runner_status(use_cache=True)
        return local.state == "available"
    if provider == "runner_docker":
        docker_configured = await asyncio.to_thread(docker_engine_configured)
        if not docker_configured:
            return False
        probe_rows = await list_runner_probe_cache(session, org_id=org_id)
        readiness = resolve_runner_readiness(
            engine_configured=docker_configured,
            runner_profiles=[profile],
            probe_rows=probe_rows,
            now=datetime.now(UTC),
            configured_providers=configured_runner_providers(),
        )
        return readiness.state == "ready" and profile.name in (readiness.runner or "").split(", ")
    if provider == "e2b":
        return "e2b" in configured_runner_providers()
    if provider == "kubernetes":
        image_ref = (profile.image_ref or "").strip()
        return "kubernetes" in configured_runner_providers() and bool(image_ref) and not is_placeholder_bundled_runner_image_ref(image_ref)
    return False


def _check_capabilities(request: RunnerPreflightRequest, profile: EnvironmentProfile, provider: str) -> tuple[RunnerPreflightResponse | None, set[str]]:
    try:
        validate_credential_scopes(request.job, frozenset(request.credential_scopes))
    except CredentialScopeError as exc:
        return (
            _refused(
                request,
                profile,
                "capability_not_approved",
                f"The selected job does not approve the requested credential capabilities: {', '.join(sorted(exc.excess))}.",
            ),
            set(),
        )
    declared = {str(value).strip() for value in (profile.capabilities_json or []) if str(value).strip()}
    available = declared | set(execution_environment_capabilities_for_provider_type(provider))
    required = {str(value).strip() for value in request.required_capabilities if str(value).strip()}
    missing = sorted(required - available)
    if missing:
        return (
            _refused(
                request,
                profile,
                "capability_not_approved",
                f"The selected runner does not approve required capabilities: {', '.join(missing)}.",
                capabilities=available,
            ),
            available,
        )
    return None, available


async def _check_workspace(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    profile: EnvironmentProfile,
    provider: str,
    request: RunnerPreflightRequest,
    available: set[str],
) -> RunnerPreflightResponse | None:
    try:
        await validate_profile_workspace_selection_for_dispatch(
            session,
            org_id=org_id,
            profile_config=profile.config_json,
            provider_type=provider,
        )
    except WorkspaceSelectionRefusedError as exc:
        return _refused(request, profile, exc.code, exc.detail, capabilities=available)
    if request.read_only:
        summary = await _workspace_summary(session, org_id=org_id, profile=profile)
        if summary.get(SELECTED_KEY) and (provider == "local" or summary.get(READ_ONLY_KEY) is not True):
            return _refused(
                request,
                profile,
                "workspace_read_only_unsupported",
                "The selected runner cannot enforce a read-only workspace for this folder; use a read-only workspace folder with the Docker runner or clear the read-only request.",
                capabilities=available,
            )
    return None


async def _resolve_model(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    profile: EnvironmentProfile,
    request: RunnerPreflightRequest,
    available: set[str],
) -> tuple[RunnerPreflightResponse | None, dict[str, str | None]]:
    model: dict[str, str | None] = {ID_KEY: None, STATUS_FIELD: None}
    if request.model_backend_id is None:
        return None, model
    model_result = await session.execute(select(ModelBackend).where(ModelBackend.id == request.model_backend_id, ModelBackend.organisation_id == org_id))
    backend = model_result.scalar_one_or_none()
    if backend is None:
        return _refused(request, profile, "model_unavailable", "The selected model backend is not available to this organisation.", capabilities=available), model
    model = {ID_KEY: str(backend.id), STATUS_FIELD: str(backend.status or "unknown"), "provider": str(backend.provider)}
    if str(backend.status or "") != ACTIVE_VALUE:
        return _refused(request, profile, "model_unavailable", "The selected model backend is not active.", capabilities=available), model
    return None, model


async def build_runner_preflight(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    request: RunnerPreflightRequest,
) -> RunnerPreflightResponse:
    """Validate one selected profile never falling back; host paths never enter the response."""
    result = await session.execute(
        select(EnvironmentProfile).where(
            EnvironmentProfile.id == request.profile_id,
            EnvironmentProfile.organisation_id == org_id,
            EnvironmentProfile.deleted_at.is_(None),
        )
    )
    profile = result.scalar_one_or_none()
    if profile is None:
        return _refused(request, None, "runner_profile_unavailable", "The selected runner profile is not available to this organisation.")
    if str(profile.status or ACTIVE_VALUE) != ACTIVE_VALUE:
        return _refused(request, profile, "runner_unavailable", "The selected runner profile is not active.")
    provider = str(profile.provider_type or "").strip().lower()
    configured = set(configured_runner_providers())
    if provider not in SUPPORTED_WORKSPACE_PROVIDERS and provider not in configured:
        return _refused(request, profile, "unsupported_provider", f"Provider '{provider}' is not configured on this deployment.")
    if not await _runner_available(session, org_id, profile):
        return _refused(request, profile, "runner_unavailable", "The selected runner has not passed its availability check.")
    capability_refusal, available = _check_capabilities(request, profile, provider)
    if capability_refusal is not None:
        return capability_refusal
    workspace_refusal = await _check_workspace(session, org_id=org_id, profile=profile, provider=provider, request=request, available=available)
    if workspace_refusal is not None:
        return workspace_refusal
    model_refusal, model = await _resolve_model(session, org_id=org_id, profile=profile, request=request, available=available)
    if model_refusal is not None:
        return model_refusal
    workspace = await _workspace_summary(session, org_id=org_id, profile=profile)
    return RunnerPreflightResponse(
        state="ready",
        profile_id=profile.id,
        profile_name=profile.name,
        provider_type=provider,
        runner=profile.name,
        workspace=workspace,
        capabilities=sorted(available),
        source={"ref": request.source_ref, "sha": request.source_sha},
        model=model,
    )


__all__ = ["RunnerPreflightRequest", "RunnerPreflightResponse", "build_runner_preflight"]
