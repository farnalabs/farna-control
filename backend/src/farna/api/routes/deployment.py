"""Deployment info endpoint — returns build and runtime metadata."""

import hmac
import os
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_system_db_session
from farna.core.system_audit_logger import append_system_audit_event
from farna.core.takeover_redispatch import nudge_dispatcher_reconcile
from farna.db.crud._gate_advisory_lock import acquire_deployment_drain_lock
from farna.db.crud.run import count_active_runner_dispatches_for_deployment, count_admission_deferred_runs
from farna.db.crud.system_config import update_config
from farna.db.models.system_config import SystemConfig
from farna.version import get_version

_DRAIN_KEY = "deployment_drain"
_DRAIN_TOKEN_ENV = "FARNA_CONTROL_DEPLOY_DRAIN_TOKEN"


def _require_drain_token(authorization: str | None) -> None:
    expected = os.environ.get(_DRAIN_TOKEN_ENV, "")
    if not expected or not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="deployment drain control unavailable",
        )
    supplied = authorization.removeprefix("Bearer ")
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid deployment drain credential")


def _drain_value(active: bool) -> dict[str, object]:
    return {"active": active, "updated_at": datetime.now(UTC).isoformat(), "source": "deploy-workflow"}


async def _set_drain(session: AsyncSession, active: bool, *, admission_deferred_runs: int | None = None) -> None:
    await acquire_deployment_drain_lock(session)
    await update_config(session, _DRAIN_KEY, _drain_value(active))
    payload: dict[str, object] = {"active": active, "source": "deploy-workflow"}
    if admission_deferred_runs is not None:
        # FAR-3135: releasing the drain is the moment the deferred fires are
        # unblocked, so the count the release admits belongs on the audit row.
        payload["admission_deferred_runs"] = admission_deferred_runs
    await append_system_audit_event(
        session,
        event_type="deployment_drain_changed",
        resource_type="deployment",
        payload_json=payload,
    )


router = APIRouter(prefix="/api/v1/deployment", tags=["deployment"])

_start_time = time.time()
_started_at = datetime.now(UTC)


@router.get("", include_in_schema=True)
@handle_db_errors("deployment.deployment_info")
async def deployment_info(
    session: AsyncSession = Depends(get_system_db_session),
) -> dict[str, object]:
    """Return deployment metadata for operational visibility.

    Served unauthenticated on purpose: the CI/CD deploy pipelines
    (deploy.yml, rc-validate.yml, deploy-watchdog.yml,
    deploy-staleness-check.yml) call it without a principal to verify which
    build is live. Only public-safe build identifiers are returned; source-repo
    free text (git_branch, git_commit_message) and other non-public locals
    (hostname, ci_job_url) are omitted. If values are absent they fall back to
    empty strings so the endpoint is always safe to call.
    """
    # The deploy pipelines consume only ``git_sha`` / ``build_timestamp`` /
    # ``version`` (deploy.yml, rc-validate.yml, deploy-watchdog.yml,
    # deploy-staleness-check.yml). ``git_branch`` and ``git_commit_message``
    # are deliberately NOT returned: they are free text from the DEPLOYMENT's
    # source repository, which is not necessarily public (a self-hosted
    # customer may build from a private fork), and no consumer reads them
    # (FAR-1975). Keep the response to build identifiers that are useless
    # without the repo itself.
    async with session.begin():
        active_sandbox_runs = await count_active_runner_dispatches_for_deployment(session)
        # FAR-3135: the deploy-drain deferred-admission population — fires that
        # a drain persisted instead of refusing (a cron epoch, webhook delivery,
        # agent-signal child or Slack mention), waiting for the release. This is
        # the operator-visible "nothing was dropped" signal.
        deferred_admission_runs, deferred_admission_oldest_at = await count_admission_deferred_runs(session)
        drain = await session.execute(select(SystemConfig.value).where(SystemConfig.key == _DRAIN_KEY))
        drain_value = drain.scalar_one_or_none()
    return {
        "version": get_version(),
        "uptime_seconds": int(time.time() - _start_time),
        "started_at": _started_at.isoformat(),
        "python_version": os.environ.get("PYTHON_VERSION", ""),
        "environment": os.environ.get("FARNA_CONTROL_ENV", "development"),
        "git_sha": os.environ.get("GIT_SHA", ""),
        "git_commit_timestamp": os.environ.get("GIT_COMMIT_TIMESTAMP", ""),
        "build_timestamp": os.environ.get("BUILD_TIMESTAMP", ""),
        "active_sandbox_runs": active_sandbox_runs,
        "deferred_admission_runs": deferred_admission_runs,
        "deferred_admission_oldest_at": deferred_admission_oldest_at.isoformat() if deferred_admission_oldest_at is not None else None,
        "deployment_drain": bool(isinstance(drain_value, dict) and drain_value.get("active") is True),
    }


@router.post("/drain")
@handle_db_errors("deployment.drain")
async def set_deployment_drain(
    active: bool,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_system_db_session),
) -> dict[str, object]:
    """Enter or leave the deploy drain; workflow failures must fail closed."""
    # FAR-3149: RELEASING the drain is the point a rollout declares itself done
    # — the deploy workflow calls this after the new release's workers are
    # healthy. A runs worker drained during the rollout hands its in-flight runs
    # back as pending with no SAQ job, and only the 60s dispatcher_reconcile
    # cron would re-dispatch them. Nudge that same reconcile immediately, so
    # takeover of handed-back work is bounded by one reconcile instead of one
    # cron cadence. Best-effort and deliberately after the drain write commits:
    # a nudge that cannot be enqueued must never fail the drain release — the
    # cron remains the backstop. (Kept OUT of the docstring: a docstring is the
    # route's OpenAPI description, and changing it would force a generated
    # schema.ts update in this change.)
    _require_drain_token(authorization)
    deferred_released: int | None = None
    async with session.begin():
        if not active:
            deferred_released, _ = await count_admission_deferred_runs(session)
        await _set_drain(session, active, admission_deferred_runs=deferred_released)
    if not active:
        # FAR-3149 pin: the reconcile nudge is what makes the release PROMPT.
        # It now also re-drives every deferred-admission run: the nudge runs
        # dispatcher_reconcile immediately, its pending-not-dispatched leg
        # reaches dispatch_run for each deferred run, and dispatch_run clears
        # ``admission_deferred_at`` and enqueues — one nudge, not one
        # cron cadence.
        await nudge_dispatcher_reconcile(source="deploy-drain-released")
    return {"active": active, "admission_deferred_runs_released": deferred_released}
