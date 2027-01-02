"""Claim-time deploy-drain gate for the SAQ runs worker.

The deploy drain froze ADMISSION only: a sandbox-graph
run created while the drain is active is refused (interactive origin) or
persisted with ``admission_deferred_at`` (fire origin). A run that was already
admitted - queued with a SAQ job, or re-enqueued by the reconciler - could
still be claimed and START a sandbox execution during the drain, so the deploy
workflow's "wait for active sandbox runs to finish" gate was racy and could
fail to converge.

This gate closes that hole at the one remaining entry point, the SAQ runs
worker's claim: while ``system_config.deployment_drain`` is active, a
``pending`` run whose frozen snapshot graph contains a ``sandbox_agent`` node
is NOT claimed. It is parked exactly like a drain-deferred fire
(``runs.admission_deferred_at`` stamped, ``dispatched_at`` / ``dispatcher`` /
``heartbeat_at`` cleared, status left ``pending``), so the reconnaissance
machinery already built for FAR-3135 owns its release:

* ``dispatch_run``'s ``_held_by_deploy_drain`` holds it while the drain is
  active and clears the marker + enqueues once the drain releases;
* ``dispatcher_reconcile``'s pending-not-dispatched leg re-drives it without
  stamping a capacity marker (``admission_deferred_at`` is excluded);
* the stale-run ``never_dispatched`` sweep excludes it (same exclusion).

Already-running sandbox runs are NOT touched: in-flight executions finish
under their own worker, and the FAR-1627 shutdown handback decision is
unchanged. The cheap path (drain inactive/absent) is one indexed
``system_config`` read and no run query. Any DB read error PROPAGATES — the
gate fails hard (never silently executes a sandbox run during a drain).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.db.background import background_session
from farna.db.crud.run import DEPLOYMENT_DRAIN_CONFIG_KEY, _graph_contains_sandbox_agent
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.system_config import SystemConfig

_log = logging.getLogger(__name__)


def _drain_is_active(value: Any) -> bool:
    """Only an exact ``{"active": true}`` flag counts as an active drain."""
    return isinstance(value, dict) and value.get("active") is True


def _deferral_required(status: Any, cancellation_requested: Any, graph_json: Any) -> bool:
    """Pure decision: defer only a pending, non-cancelled sandbox-graph run.

    Mirrors the creation-time drain scope (``_graph_contains_sandbox_agent``,
    fail-open on a malformed graph) and leaves every other run to the existing
    claim path: a non-pending run is already executing or terminal, and a
    cancellation-requested run belongs to the cancel path.
    """
    if status != "pending":
        return False
    if bool(cancellation_requested):
        return False
    return _graph_contains_sandbox_agent(graph_json)


async def defer_sandbox_run_by_deploy_drain(async_engine: AsyncEngine, *, run_id: str, org_id: str) -> bool:
    """Defer this pending sandbox-graph run when a deploy drain is active.

    Returns ``True`` when the execution WAS deferred (the run row was parked
    with ``admission_deferred_at`` and the dispatch fields cleared), ``False``
    when the caller may proceed with the ordinary claim path.

    Runs inside the team-blind background transaction
    (:func:`farna.db.background.background_session`): the same org-scoped grant
    with the execution-context arm the FAR-1627 handback uses, so the
    ``runs`` family stays readable/writable under the execution-context grant.
    """
    rid = uuid.UUID(str(run_id))
    oid = uuid.UUID(str(org_id))
    async with background_session(oid, engine=async_engine) as session:
        # A read error PROPAGATES: the gate fails hard and never silently
        # executes a sandbox run into a possibly-active drain.
        result = await session.execute(select(SystemConfig.value).where(SystemConfig.key == DEPLOYMENT_DRAIN_CONFIG_KEY))
        if not _drain_is_active(result.scalar_one_or_none()):
            return False

        found = (
            await session.execute(
                select(Run.status, Run.cancellation_requested, PipelineSnapshot.graph_json)
                .outerjoin(
                    PipelineSnapshot,
                    and_(
                        PipelineSnapshot.id == Run.snapshot_id,
                        PipelineSnapshot.organisation_id == Run.organisation_id,
                    ),
                )
                .where(Run.id == rid, Run.organisation_id == oid)
            )
        ).one_or_none()
        if found is None:
            return False
        status, cancellation_requested, graph_json = found
        if not _deferral_required(status, cancellation_requested, graph_json):
            return False

        deferred = await session.execute(
            update(Run)
            .where(
                Run.id == rid,
                Run.organisation_id == oid,
                Run.status == "pending",
                Run.cancellation_requested.is_(False),
            )
            .values(
                admission_deferred_at=func.coalesce(Run.admission_deferred_at, datetime.now(UTC)),
                dispatched_at=None,
                dispatcher=None,
                heartbeat_at=None,
            )
            .returning(Run.id)
            .execution_options(synchronize_session=False)
        )
        if deferred.fetchone() is None:
            # A concurrent claim or cancellation changed the row between the
            # read and the fenced write — the existing claim path owns it.
            return False
        _log.warning(
            "saq_worker.execute_run_deferred_deploy_drain run=%s org=%s (active deploy drain; sandbox execution not claimed)",
            rid,
            oid,
        )
        return True
