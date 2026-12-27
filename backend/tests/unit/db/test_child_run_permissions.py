"""FAR-3614: agent_signal child runs and reruns are held to the CURRENT policy.

Drives the real ``fire_agent_signal`` / ``create_rerun_run`` / ``create_run``
paths against in-memory SQLite (no mock of the run-minting code):

  * a child whose policy cannot be loaded, or whose policy decision cannot be
    recorded, leaves no run behind,
  * a child is judged by the guardrails bound to its pipeline NOW, whatever the
    parent produced,
  * a rerun replays the source run's snapshot but is still judged by the
    guardrails bound NOW (the source run having passed earlier is no licence).

There is no parent-to-child permission inheritance to test: a child resolves
its restrictions from its own pipeline and snapshot.
"""

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import Table, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.services import run_application
from farna.core.trigger_engine.agent_signal import fire_agent_signal
from farna.db.crud.run import create_run
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult
from farna.db.models.environment_profile import EnvironmentProfile
from farna.db.models.evidence import Evidence
from farna.db.models.journey import Journey
from farna.db.models.observation_capture import ObservationCapture
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.policy_decision import PolicyDecisionRecord
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.db.models.run_node_outputs import RunNodeOutput
from farna.db.models.system_config import SystemConfig
from farna.db.models.team import Team
from farna.db.models.trigger import Trigger
from farna.db.models.trigger_event import TriggerEvent

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_PARENT_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_CHILD_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_SECRET = "SECRET_ABC12345"

_TABLES: list[Table] = cast(
    list[Table],
    [
        model.__table__
        for model in (
            Organisation,
            Account,
            Pipeline,
            Team,
            Run,
            PolicyDecisionRecord,
            PipelineSnapshot,
            EnvironmentProfile,
            Journey,
            Check,
            CheckResult,
            Evidence,
            AuditEvent,
            AuditChainHead,
            RunNodeOutput,
            SystemConfig,
            ObservationCapture,
            RunBindingSnapshot,
            Trigger,
            TriggerEvent,
        )
    ],
)


@pytest.fixture(autouse=True)
def _no_capacity_probe() -> Any:
    """The DB capacity probe opens the configured Postgres engine; keep these tests hermetic."""
    with patch("farna.db.capacity.enforce_capacity_gate", AsyncMock()):
        yield


def _disable_driver_transactions(dbapi_connection: Any, _record: Any) -> None:
    dbapi_connection.isolation_level = None


def _emit_begin(connection: Any) -> None:
    connection.exec_driver_sql("BEGIN")


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    # pysqlite needs an explicit BEGIN for SAVEPOINT rollback to be real; the
    # agent_signal path isolates child creation in a SAVEPOINT.
    event.listen(eng.sync_engine, "connect", _disable_driver_transactions)
    event.listen(eng.sync_engine, "begin", _emit_begin)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s


async def _seed(session: AsyncSession) -> Run:
    """Seed both pipelines and return a completed parent run (committed)."""
    from tests.helpers.run_binding import seed_bound_local_profile

    session.add(Organisation(id=_ORG, name="test org", slug="test-org"))
    session.add(Account(id=_ACCOUNT, email="admin@example.com", display_name="admin"))
    await session.flush()
    for pipeline_id, name in ((_PARENT_PIPELINE, "parent"), (_CHILD_PIPELINE, "child")):
        session.add(Pipeline(id=pipeline_id, organisation_id=_ORG, name=name, account_id=_ACCOUNT, visibility="org"))
    await session.flush()
    profile_id = await seed_bound_local_profile(session, org_id=_ORG, account_id=_ACCOUNT)
    session.add(
        PipelineSnapshot(
            id=_SNAPSHOT,
            organisation_id=_ORG,
            pipeline_id=_CHILD_PIPELINE,
            snapshot_version=1,
            graph_json={"nodes": [{"id": "node-1"}], "edges": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            run_context_defaults={},
            environment_profile_id=profile_id,
        )
    )
    await session.flush()
    parent = await create_run(
        session,
        org_id=_ORG,
        pipeline_id=_CHILD_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        input_payload={"body": f"payload {_SECRET}"},
    )
    parent.status = "complete"
    await session.commit()
    return parent


async def _bind_block_guardrail(session: AsyncSession, *, field: str) -> None:
    session.add(
        Check(
            id=uuid.uuid4(),
            organisation_id=_ORG,
            pipeline_id=_CHILD_PIPELINE,
            node_id=None,
            name="no-secrets",
            check_type="guardrail",
            config_json={
                "action": "block",
                "interception_point": "input",
                "type": "regex",
                "field": field,
                "pattern": r"SECRET_[A-Z0-9]{8}",
            },
            account_id=_ACCOUNT,
        )
    )
    await session.commit()


async def _bind_signal_trigger(session: AsyncSession) -> None:
    session.add(
        Trigger(
            id=uuid.uuid4(),
            organisation_id=_ORG,
            pipeline_id=_CHILD_PIPELINE,
            name="on-parent",
            trigger_type="agent_signal",
            account_id=_ACCOUNT,
            active=True,
            max_concurrent_runs=5,
            config_json={
                "source_pipeline_id": str(_PARENT_PIPELINE),
                "source_node_id": "node-1",
                "snapshot_id": str(_SNAPSHOT),
            },
        )
    )
    await session.commit()


async def _fire(session: AsyncSession, parent: Run) -> list[dict[str, Any]]:
    results = await fire_agent_signal(
        session,
        org_id=_ORG,
        source_run_id=parent.id,
        source_pipeline_id=_PARENT_PIPELINE,
        completed_node_id="node-1",
        node_output={"body": f"produced {_SECRET}"},
    )
    await session.commit()
    return results


async def _children(session: AsyncSession, parent_id: uuid.UUID) -> list[Run]:
    return list((await session.execute(select(Run).where(Run.parent_run_id == parent_id))).scalars().all())


async def _run_count(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(Run))).scalar_one())


async def _rerun(session: AsyncSession, source: Run) -> Run:
    principal = SimpleNamespace(organisation_id=_ORG, account_id=_ACCOUNT)
    with patch.object(run_application, "_require_rerun_team_gate", AsyncMock()):
        return await run_application.create_rerun_run(session, cast("Any", principal), source)


_POLICY_FAILURES = [
    # Guardrail set cannot be read (before the run row is written).
    "farna.db.crud.guardrail_config.load_pipeline_guardrail_rows",
    # Dispatch decision cannot be recorded (after the run row is written).
    "farna.core.policy_decision.control_plane.record_run_dispatch_policy_decision",
]


@pytest.mark.parametrize("failing", _POLICY_FAILURES)
async def test_signal_child_does_not_start_when_policy_cannot_be_applied(session: AsyncSession, failing: str) -> None:
    parent = await _seed(session)
    await _bind_signal_trigger(session)

    with patch(failing, AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("down")))):
        results = await _fire(session, parent)

    assert [r["status"] for r in results] == ["error"]
    assert await _run_count(session) == 1
    outcomes = (await session.execute(select(TriggerEvent.validation_result))).scalars().all()
    assert list(outcomes) == ["validation_failed"]


@pytest.mark.parametrize("failing", _POLICY_FAILURES)
async def test_rerun_does_not_start_when_policy_cannot_be_applied(session: AsyncSession, failing: str) -> None:
    source = await _seed(session)

    with (
        patch(failing, AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("down")))),
        pytest.raises(OperationalError),
    ):
        await _rerun(session, source)
    await session.rollback()

    assert await _run_count(session) == 1


async def test_signal_child_is_blocked_by_its_pipelines_guardrail_on_parent_output(session: AsyncSession) -> None:
    parent = await _seed(session)
    await _bind_signal_trigger(session)
    await _bind_block_guardrail(session, field="node_output.body")

    await _fire(session, parent)

    children = await _children(session, parent.id)
    assert [(c.trigger_type, c.status, c.error_code) for c in children] == [("agent_signal", "check_failed", "check.blocked")]


async def test_rerun_is_judged_by_guardrails_bound_after_the_source_run(session: AsyncSession) -> None:
    source = await _seed(session)
    assert source.input_payload == {"body": f"payload {_SECRET}"}
    await _bind_block_guardrail(session, field="body")

    rerun = await _rerun(session, source)

    assert (rerun.parent_run_id, rerun.snapshot_id) == (source.id, source.snapshot_id)
    assert (rerun.status, rerun.error_code) == ("check_failed", "check.blocked")
