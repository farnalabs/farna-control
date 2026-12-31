"""Deploy-drain admission deferral per run class (FAR-3135).

A drain refuses NEW sandbox-graph runs. For an interactive origin that refusal
is honest; for a FIRE origin it silently loses a one-shot event (a cron epoch is
already consumed by the time the fire job runs, a webhook delivery is acked
``paused``, an agent-signal child is skipped). These tests pin the decision and
its implementation at the ``create_run`` choke point — against a REAL SQLite
database, no mock of the function under test:

* every fire-originated class is PERSISTED as a deferred ``pending`` run, not
  refused;
* every interactive class still gets the caller-retryable refusal;
* a deferred run has executed no node (no dispatch marker, no claim), so a
  re-dispatch cannot repeat an external side effect;
* a non-sandbox graph is still admitted during a drain (the drain freezes
  sandbox work, it is not a global quiesce);
* the operator visibility count reports the deferred population.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest
from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.exceptions import DeploymentDrainError
from farna.db.crud.run import (
    DRAIN_DEFERRABLE_TRIGGER_TYPES,
    count_admission_deferred_runs,
    create_run,
)
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.db.models.trigger import OBSERVABILITY_ALERT_TRIGGER_TYPE
from farna.db.models.variant_group import VariantGroup

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")

_TABLES = cast(
    list[Table],
    [
        Organisation.__table__,
        Pipeline.__table__,
        Team.__table__,
        Run.__table__,
        PolicyDecisionRecord.__table__,
        PipelineSnapshot.__table__,
        EnvironmentProfile.__table__,
        Journey.__table__,
        VariantGroup.__table__,
        Check.__table__,
        SystemConfig.__table__,
        ObservationCapture.__table__,
        RunBindingSnapshot.__table__,
    ],
)

_INTERACTIVE_ORIGINS = ("manual", "rerun", "correction")
_SANDBOX_GRAPH = {"nodes": [{"id": "sandbox", "node_type": "sandbox_agent"}], "edges": []}


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed(session: AsyncSession, graph: dict[str, Any] | None = None) -> None:
    session.add(Organisation(id=_ORG, name="org", slug="org"))
    await session.flush()
    session.add(Pipeline(id=_PIPELINE, organisation_id=_ORG, name="pipeline", account_id=_ORG, visibility="org", workspace_id=uuid.uuid4()))
    await session.flush()
    from tests.helpers.run_binding import seed_bound_local_profile

    profile_id = await seed_bound_local_profile(session, org_id=_ORG)
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            snapshot_version=1,
            graph_json=graph if graph is not None else _SANDBOX_GRAPH,
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            config_json={},
            run_context_defaults={},
            environment_profile_id=profile_id,
        )
    )
    await session.flush()


async def _set_drain(session: AsyncSession, *, active: bool) -> None:
    session.add(SystemConfig(key="deployment_drain", value={"active": active}))
    await session.flush()


async def _create(session: AsyncSession, trigger_type: str = "webhook") -> Run:
    return await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type=trigger_type,
        input_payload={"event": "opened"},
        alert_provider="sentry" if trigger_type == OBSERVABILITY_ALERT_TRIGGER_TYPE else None,
    )


class TestFireOriginsAreDeferred:
    @pytest.mark.parametrize("trigger_type", sorted(DRAIN_DEFERRABLE_TRIGGER_TYPES))
    async def test_each_fire_origin_is_persisted_not_refused(self, session: AsyncSession, trigger_type: str) -> None:
        """Every fire origin is PERSISTED as a deferred run during a drain.

        Nothing is lost: the run row exists with its origin (``trigger_type``)
        and its payload, so it can be re-dispatched after the drain releases.
        """
        await _seed(session)
        await _set_drain(session, active=True)

        run = await _create(session, trigger_type)

        assert run.status == "pending"
        assert run.admission_deferred_at is not None
        assert run.trigger_type == trigger_type
        assert run.input_payload == {"event": "opened"}

    async def test_cron_fire_deferred_so_the_consumed_epoch_still_runs(self, session: AsyncSession) -> None:
        """A cron fire is deferred, not skipped.

        ``fire_due_triggers`` advances ``next_fire_at`` BEFORE the fire job runs,
        so a skipped fire is a permanently lost epoch. The deferred run row is
        what makes the consumed epoch still execute after the deploy.
        """
        await _seed(session)
        await _set_drain(session, active=True)

        run = await _create(session, "cron")

        assert run.admission_deferred_at is not None
        assert run.status == "pending"

    async def test_webhook_fire_deferred_so_the_delivery_is_not_acked_away(self, session: AsyncSession) -> None:
        await _seed(session)
        await _set_drain(session, active=True)

        run = await _create(session, "webhook")

        assert run.admission_deferred_at is not None

    async def test_agent_signal_child_deferred_so_it_is_not_dropped(self, session: AsyncSession) -> None:
        await _seed(session)
        await _set_drain(session, active=True)

        run = await _create(session, "agent_signal")

        assert run.admission_deferred_at is not None
        assert run.status == "pending"


class TestInteractiveOriginsStillRefused:
    @pytest.mark.parametrize("trigger_type", _INTERACTIVE_ORIGINS)
    async def test_interactive_origin_gets_the_retryable_refusal(self, session: AsyncSession, trigger_type: str) -> None:
        """A caller-present origin is refused, not silently deferred.

        A human (or an API caller) is waiting; a clear 409 they can retry beats
        a run that starts by surprise minutes later. Nothing is lost silently —
        the refusal is the response.
        """
        await _seed(session)
        await _set_drain(session, active=True)

        with pytest.raises(DeploymentDrainError, match="Deployment drain is active"):
            await _create(session, trigger_type)


class TestDrainScopeIsUnchanged:
    async def test_non_sandbox_graph_is_admitted_during_a_drain(self, session: AsyncSession) -> None:
        """The drain freezes SANDBOX work; it is not a global quiesce."""
        await _seed(session, graph={"nodes": [{"id": "agent", "node_type": "agent"}], "edges": []})
        await _set_drain(session, active=True)

        run = await _create(session, "webhook")

        assert run.admission_deferred_at is None
        assert run.status == "pending"

    async def test_released_drain_admits_a_fire_origin_normally(self, session: AsyncSession) -> None:
        await _seed(session)
        await _set_drain(session, active=False)

        run = await _create(session, "cron")

        assert run.admission_deferred_at is None


class TestDeferredRunHasNoSideEffectToRepeat:
    async def test_deferred_run_never_dispatched_a_node(self, session: AsyncSession) -> None:
        """The idempotency contract's foundation.

        A deferred run has executed ZERO nodes — no dispatch timestamp, no
        dispatch phase, no claim — so re-dispatching it cannot repeat an
        external side effect (a connector write, PR comment or git push are all
        node-level).
        """
        await _seed(session)
        await _set_drain(session, active=True)

        run = await _create(session, "cron")

        assert run.dispatched_at is None
        assert run.dispatcher is None
        assert run.dispatch_phase is None
        assert run.claim_count == 0
        assert run.started_at is None


class TestOperatorVisibility:
    async def test_count_reports_the_deferred_population_and_oldest_marker(self, session: AsyncSession) -> None:
        await _seed(session)
        await _set_drain(session, active=True)
        first = await _create(session, "cron")
        second = await _create(session, "webhook")
        await session.flush()

        count, oldest = await count_admission_deferred_runs(session)

        assert count == 2
        assert oldest is not None
        assert first.admission_deferred_at is not None
        assert second.admission_deferred_at is not None

    async def test_count_is_zero_when_nothing_is_deferred(self, session: AsyncSession) -> None:
        await _seed(session)
        await _set_drain(session, active=False)
        await _create(session, "cron")
        await session.flush()

        count, oldest = await count_admission_deferred_runs(session)

        assert count == 0
        assert oldest is None

    async def test_count_defaults_to_zero_when_the_query_returns_no_row(self) -> None:
        """A result with no row is the empty population, never an unpack error."""
        from unittest.mock import AsyncMock, MagicMock

        session = MagicMock()
        result = MagicMock()
        result.one_or_none.return_value = None
        session.execute = AsyncMock(return_value=result)

        count, oldest = await count_admission_deferred_runs(session)

        assert count == 0
        assert oldest is None

    async def test_a_deferred_run_is_queryable_by_its_marker(self, session: AsyncSession) -> None:
        """The operator's drill-down: the run is a normal pending row."""
        await _seed(session)
        await _set_drain(session, active=True)
        run = await _create(session, "agent_signal")
        await session.flush()

        found = (await session.execute(select(Run).where(Run.admission_deferred_at.is_not(None)))).scalars().all()

        assert [row.id for row in found] == [run.id]
