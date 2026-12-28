"""First-run readiness contract for the setup wizard.

The wizard is driven by four per-step readiness facts, an honest tri-state
runner answer, and a per-caller ``should_show``:

* the first run is the in-process workflow and needs only a model backend, so
  runner readiness is REPORTED but never gates ``should_show`` — a runner is a
  prerequisite only for later ``sandbox_agent`` pipelines;
* ``should_show`` is derived from the live permission registry
  (``model_backend.create`` / ``pipeline.create`` / ``run.trigger``), never a
  hardcoded role string, so a caller who cannot complete any step is not told
  to open the wizard;
* runner readiness is never invented: an install with no configured execution
  engine reads ``not_ready``; a configured E2B engine (the only profile-less
  default route) reads ``ready`` as ``E2B``; a configured Kubernetes runtime
  provider reads ``ready`` when its seeded ``Kubernetes Runner`` profile exists
  with a real (non-placeholder) ``image_ref`` and ``not_ready`` with the
  no-profile or image reason when it does not; Docker profile
  health still comes only from the 60s Docker health-probe cache, so a Docker
  engine with no fresh probe row reads ``unknown`` (never a fabricated green).
  Each configured engine is evaluated honestly and readiness is ``ready`` when
  any configured engine is dispatch-ready, naming only that engine's runner(s):
  only ``runner_docker`` profiles count toward Docker readiness, and a missing
  Kubernetes profile never masks a healthy Docker profile (nor does a leftover
  or unregistered ``kubernetes`` profile read as Docker-ready);
* detection is independent of the retired six-action ``_ONBOARDING_ACTIONS``
  vocabulary and deliberately does not reuse ``_check_auto_completion`` (which
  counted ANY run, including a failed first run).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.permissions import PermissionDenied, assert_org_role, grants_permit, resolve_required
from farna.core.bundled_runner.health_probe import aggregate_strip_state, strip_state_for_row
from farna.core.runtime_provider import configured_runner_providers
from farna.db.bundled_runner_template import (
    BUNDLED_RUNNER_PROVIDER_TYPE,
    KUBERNETES_RUNNER_PROVIDER_TYPE,
    SEEDED_RUNNER_PROVIDER_TYPES,
    is_placeholder_bundled_runner_image_ref,
)
from farna.db.crud.runner_probe import list_runner_probe_cache
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.model_backend import ModelBackend
from farna.db.models.onboarding_dismissal import OnboardingDismissal
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run
from farna.db.models.runner_probe_cache import RunnerProbeCache
from farna.lifecycle import SUCCESS_STATUSES

RunnerReadinessState = Literal["ready", "not_ready", "unknown"]

MODEL_BACKEND_STEP = "model_backend"
PIPELINE_STEP = "pipeline"
FIRST_RUN_STEP = "first_run"

MODEL_BACKEND_STEP_PERMISSION = "model_backend.create"
PIPELINE_STEP_PERMISSION = "pipeline.create"
FIRST_RUN_STEP_PERMISSION = "run.trigger"

_ACTIVE_MODEL_BACKEND_STATUS = "active"

_REASON_NO_ENGINE = "No execution engine is configured on this deployment, so the bundled runner cannot dispatch."
_FIX_NO_ENGINE = "Configure an execution engine and restart: set FARNA_CONTROL_KUBERNETES_ENABLED=1 for the Kubernetes runtime provider, FARNA_CONTROL_DOCKER_HOST (or DOCKER_HOST) for the Bundled Runner (Docker), or FARNA_CONTROL_E2B_API_KEY for E2B."
_REASON_NO_PROFILE = "No runner profile exists in this organisation."
_FIX_NO_PROFILE = "Seed or create a runner environment profile on the Runners page, then re-check."
_REASON_NO_KUBERNETES_PROFILE = "No Kubernetes Runner profile exists in this organisation."
_FIX_NO_KUBERNETES_PROFILE = "Seed or create the Kubernetes Runner environment profile on the Runners page, then re-check."
_REASON_KUBERNETES_IMAGE_MISSING = "The Kubernetes Runner profile declares no image_ref, so it cannot provision a workspace pod."
_FIX_KUBERNETES_IMAGE_MISSING = "Set the Kubernetes Runner profile's image_ref to a runner container image on the Runners page, then re-check."
_REASON_KUBERNETES_IMAGE_PLACEHOLDER = "The Kubernetes Runner profile still carries the release placeholder image_ref, so it cannot provision a workspace pod."
_FIX_KUBERNETES_IMAGE_PLACEHOLDER = "Set the Kubernetes Runner profile's image_ref to a real runner container image on the Runners page, then re-check."
_REASON_IMAGE_MISSING = "The Docker engine is reachable but the pinned runner image is not present on it."
_FIX_IMAGE_MISSING = "Pull the runner image from the Runners page (re-apply the bundled template), then re-check."
_REASON_ENGINE_UNREACHABLE = "The Docker engine is configured but unreachable."
_FIX_ENGINE_UNREACHABLE = "Start the Docker engine (or fix its endpoint), then re-check the Runners page."
_REASON_UNKNOWN = "The Docker engine health probe has not produced a fresh result yet; the Docker health probe refreshes a cache every 60 seconds."
_FIX_UNKNOWN = "Wait for the next Docker health-probe tick (every 60 seconds), then re-check."


class RunnerReadiness(BaseModel):
    """Honest runner answer: ``ready``, ``not_ready`` (with a reason and fix) or ``unknown``."""

    state: RunnerReadinessState
    runner: str | None = None
    reason: str | None = None
    fix: str | None = None
    required_for_first_run: bool = False


class FirstRunReadiness(BaseModel):
    """Per-step readiness for the first-run wizard."""

    model_backend_configured: bool
    pipeline_exists: bool
    successful_terminal_run_exists: bool
    runner_readiness: RunnerReadiness
    actionable_steps: list[str] = Field(default_factory=list)
    dismissed: bool
    should_show: bool


def caller_can(
    org_role: str | None,
    key_grants: frozenset[str] | None,
    permission: str,
) -> bool:
    """Whether the caller's live org role AND API-key grant-set permit ``permission``.

    ``assert_org_role`` is the single place that consults the org-role
    hierarchy; the grant-set leg narrows an ``mk_`` key exactly as the route
    gate does. The answer can be conservative while the org authz kill switch
    is off (the ContextVar is unset outside a dependency), which only ever
    hides the wizard — it never grants an action the route would refuse.
    """
    required = resolve_required(permission)
    try:
        assert_org_role(org_role, required, permission)
    except PermissionDenied:
        return False
    return grants_permit(key_grants, permission)


def _docker_readiness(
    docker_names: list[str],
    probe_rows: Sequence[RunnerProbeCache],
    now: datetime,
) -> RunnerReadiness:
    """Docker-leg readiness from the org's Docker profiles and probe cache.

    Only ``runner_docker`` profiles count toward this leg, and their health
    comes solely from the 60s Docker health-probe cache: with no fresh probe
    row the answer is ``unknown`` (never a fabricated green).
    """
    if not docker_names:
        return RunnerReadiness(state="not_ready", reason=_REASON_NO_PROFILE, fix=_FIX_NO_PROFILE)
    runner_names = ", ".join(docker_names)
    aggregate = aggregate_strip_state(
        [
            strip_state_for_row(
                engine_reachable=row.engine_reachable,
                images_present=row.images_present,
                probed_at=row.probed_at,
                now=now,
            )
            for row in probe_rows
        ]
    )
    if aggregate == "healthy":
        return RunnerReadiness(state="ready", runner=runner_names)
    if aggregate == "image_not_pulled":
        return RunnerReadiness(state="not_ready", runner=runner_names, reason=_REASON_IMAGE_MISSING, fix=_FIX_IMAGE_MISSING)
    if aggregate == "engine_unreachable":
        return RunnerReadiness(state="not_ready", runner=runner_names, reason=_REASON_ENGINE_UNREACHABLE, fix=_FIX_ENGINE_UNREACHABLE)
    return RunnerReadiness(state="unknown", runner=runner_names, reason=_REASON_UNKNOWN, fix=_FIX_UNKNOWN)


def _kubernetes_readiness(
    runner_profiles: Sequence[EnvironmentProfile],
) -> tuple[list[str], RunnerReadiness | None]:
    """Kubernetes-leg ready runner names, or its failure when none are ready.

    A profile is ready only with a usable (non-placeholder) ``image_ref``; a
    missing or placeholder image reports the matching not-ready failure, and no
    Kubernetes profile reports the no-profile failure.
    """
    kubernetes_profiles = [profile for profile in runner_profiles if profile.provider_type == KUBERNETES_RUNNER_PROVIDER_TYPE]
    kubernetes_names: list[str] = []
    kubernetes_placeholder = False
    for profile in kubernetes_profiles:
        image_ref = (profile.image_ref or "").strip()
        if image_ref and not is_placeholder_bundled_runner_image_ref(image_ref):
            kubernetes_names.append(profile.name)
        elif image_ref:
            kubernetes_placeholder = True
    if kubernetes_names:
        return sorted(kubernetes_names), None
    if not kubernetes_profiles:
        return [], RunnerReadiness(state="not_ready", reason=_REASON_NO_KUBERNETES_PROFILE, fix=_FIX_NO_KUBERNETES_PROFILE)
    if kubernetes_placeholder:
        return [], RunnerReadiness(state="not_ready", reason=_REASON_KUBERNETES_IMAGE_PLACEHOLDER, fix=_FIX_KUBERNETES_IMAGE_PLACEHOLDER)
    return [], RunnerReadiness(state="not_ready", reason=_REASON_KUBERNETES_IMAGE_MISSING, fix=_FIX_KUBERNETES_IMAGE_MISSING)


def resolve_runner_readiness(
    *,
    engine_configured: bool,
    runner_profiles: Sequence[EnvironmentProfile],
    probe_rows: Sequence[RunnerProbeCache],
    now: datetime,
    configured_providers: Sequence[str] = (),
) -> RunnerReadiness:
    """Map deployment engine state + the probe cache to an honest runner answer.

    ``engine_configured`` is the Docker leg (the route's
    ``docker_engine_configured()``), and ``configured_providers`` is the shared
    runtime-provider registration gate's answer
    (``configured_runner_providers()``). Each configured engine is evaluated
    honestly, and readiness is ``ready`` when any configured engine is
    dispatch-ready, naming only the ready engine's runner(s):

    * E2B is the only profile-less default engine, so its registration is a
      definite ``ready`` as ``E2B``;
    * Kubernetes is ready when its provider is registered AND the seeded
      ``Kubernetes Runner`` profile exists with a usable (non-placeholder)
      ``image_ref``; a configured Kubernetes provider without such a profile
      does not mask another ready engine;
    * Docker counts only ``runner_docker`` profiles toward probe-based
      readiness, and still requires a fresh probe row (``unknown`` when none);
      a leftover or unregistered ``kubernetes`` profile never reads as
      Docker-ready.

    When no configured engine is dispatch-ready, a Docker leg with Docker
    profiles that was probed reports unknown/image/unreachable, else a missing
    Kubernetes profile, else the no-profile answer.
    """
    docker_configured = engine_configured
    if not _runner_engine_configured(docker_configured, configured_providers):
        return RunnerReadiness(state="not_ready", reason=_REASON_NO_ENGINE, fix=_FIX_NO_ENGINE)

    ready_runner_names: list[str] = []
    no_profile_failures: list[RunnerReadiness] = []
    docker_specific_failure: RunnerReadiness | None = None

    if "e2b" in configured_providers:
        ready_runner_names.append("E2B")

    if KUBERNETES_RUNNER_PROVIDER_TYPE in configured_providers:
        kubernetes_names, kubernetes_failure = _kubernetes_readiness(runner_profiles)
        ready_runner_names.extend(kubernetes_names)
        if kubernetes_failure is not None:
            no_profile_failures.append(kubernetes_failure)

    if docker_configured:
        docker_names = sorted(profile.name for profile in runner_profiles if profile.provider_type == BUNDLED_RUNNER_PROVIDER_TYPE)
        docker_result = _docker_readiness(docker_names, probe_rows, now)
        if docker_result.state == "ready":
            ready_runner_names.extend(docker_names)
        elif docker_result.runner is not None:
            docker_specific_failure = docker_result
        else:
            no_profile_failures.append(docker_result)

    if ready_runner_names:
        return RunnerReadiness(state="ready", runner=", ".join(sorted(ready_runner_names)))
    if docker_specific_failure is not None:
        return docker_specific_failure
    return no_profile_failures[0]


async def read_onboarding_dismissed(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> bool:
    """The caller's own per-account wizard dismissal."""
    result = await session.execute(
        select(OnboardingDismissal.id).where(
            OnboardingDismissal.organisation_id == org_id,
            OnboardingDismissal.account_id == account_id,
        )
    )
    return result.first() is not None


async def _model_backend_configured(session: AsyncSession, org_id: uuid.UUID) -> bool:
    result = await session.execute(
        select(ModelBackend.id)
        .where(
            ModelBackend.organisation_id == org_id,
            ModelBackend.status == _ACTIVE_MODEL_BACKEND_STATUS,
        )
        .limit(1)
    )
    return result.first() is not None


async def _pipeline_exists(session: AsyncSession, org_id: uuid.UUID) -> bool:
    result = await session.execute(
        select(Pipeline.id)
        .where(
            Pipeline.organisation_id == org_id,
            Pipeline.archived_at.is_(None),
            Pipeline.deleted_at.is_(None),
        )
        .limit(1)
    )
    return result.first() is not None


async def _successful_terminal_run_exists(session: AsyncSession, org_id: uuid.UUID) -> bool:
    result = await session.execute(
        select(Run.id)
        .where(
            Run.organisation_id == org_id,
            Run.status.in_(sorted(SUCCESS_STATUSES)),
        )
        .limit(1)
    )
    return result.first() is not None


async def _runner_profiles(session: AsyncSession, org_id: uuid.UUID) -> list[EnvironmentProfile]:
    result = await session.execute(
        select(EnvironmentProfile).where(
            EnvironmentProfile.organisation_id == org_id,
            EnvironmentProfile.provider_type.in_(sorted(SEEDED_RUNNER_PROVIDER_TYPES)),
            EnvironmentProfile.deleted_at.is_(None),
        )
    )
    return list(result.scalars().all())


def _runner_engine_configured(docker_engine_configured: bool, configured_providers: Sequence[str]) -> bool:
    return docker_engine_configured or "kubernetes" in configured_providers or "e2b" in configured_providers


async def build_first_run_readiness(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    org_role: str | None,
    key_grants: frozenset[str] | None,
    engine_configured: bool,
    now: datetime | None = None,
) -> FirstRunReadiness:
    """Build the first-run readiness read model for one caller in one organisation."""
    observed_at = now or datetime.now(UTC)
    model_backend_configured = await _model_backend_configured(session, org_id)
    pipeline_exists = await _pipeline_exists(session, org_id)
    successful_run = await _successful_terminal_run_exists(session, org_id)
    dismissed = await read_onboarding_dismissed(session, org_id, account_id)
    configured_providers = configured_runner_providers()
    runner_readiness = resolve_runner_readiness(
        engine_configured=engine_configured,
        runner_profiles=await _runner_profiles(session, org_id),
        probe_rows=await list_runner_probe_cache(session, org_id=org_id),
        now=observed_at,
        configured_providers=configured_providers,
    )

    actionable_steps: list[str] = []
    if not model_backend_configured and caller_can(org_role, key_grants, MODEL_BACKEND_STEP_PERMISSION):
        actionable_steps.append(MODEL_BACKEND_STEP)
    if not pipeline_exists and caller_can(org_role, key_grants, PIPELINE_STEP_PERMISSION):
        actionable_steps.append(PIPELINE_STEP)
    if model_backend_configured and pipeline_exists and not successful_run and caller_can(org_role, key_grants, FIRST_RUN_STEP_PERMISSION):
        actionable_steps.append(FIRST_RUN_STEP)

    return FirstRunReadiness(
        model_backend_configured=model_backend_configured,
        pipeline_exists=pipeline_exists,
        successful_terminal_run_exists=successful_run,
        runner_readiness=runner_readiness,
        actionable_steps=actionable_steps,
        dismissed=dismissed,
        should_show=(not dismissed) and bool(actionable_steps),
    )
