"""Claim-time deploy-drain gate for the SAQ runs worker (FAR-3841).

The deploy drain used to stop only ADMISSION: a sandbox-graph run already
queued (or re-enqueued) could still be claimed and START during the active
drain, racing the deploy workflow's active-run wait gate. These tests pin the
claim-time gate's decision and its fenced, org-scoped deferral write against a
REAL SQLite engine (no mock of the function under test), plus the
``execute_run`` wiring that returns ``deferred_deploy_drain`` instead of
claiming.

Covered:

* the pure decision helper: pending + non-cancelled + sandbox graph defers;
  any other status, a cancellation request, a non-sandbox graph, or a
  malformed graph does not;
* the cheap path: an inactive / absent / non-dict drain flag returns False
  immediately without needing the run row at all;
* the deferral write: ``admission_deferred_at`` is stamped (COALESCE keeps an
  existing marker), ``dispatched_at`` / ``dispatcher`` / ``heartbeat_at`` are
  cleared, ``status`` stays ``pending`` and zero nodes were executed;
* the fail-closed read: a DB error reading the flag PROPAGATES;
* ``execute_run`` returns ``{"status": "deferred_deploy_drain"}`` and never
  reaches ``claim_run_async`` when the gate defers the run.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.core.deploy_drain_gate import (
    _deferral_required,
    _drain_is_active,
    defer_sandbox_run_by_deploy_drain,
)
from farna.db.models.base import Base
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.system_config import SystemConfig

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000b1")

_SANDBOX_GRAPH = {"nodes": [{"id": "sandbox", "node_type": "sandbox_agent"}], "edges": []}
_AGENT_GRAPH = {"nodes": [{"id": "agent", "node_type": "agent"}], "edges": []}

_TABLES = [SystemConfig.__table__, PipelineSnapshot.__table__, Run.__table__]


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    yield eng
    await eng.dispose()


async def _set_drain(engine: AsyncEngine, *, value: Any) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(SystemConfig(key="deployment_drain", value=value))


async def _seed_snapshot(engine: AsyncEngine, graph: dict[str, Any] | None) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(
            PipelineSnapshot(
                id=snapshot_id,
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
            )
        )
    return snapshot_id


async def _seed_run(
    engine: AsyncEngine,
    *,
    snapshot_id: uuid.UUID,
    status: str = "pending",
    cancellation_requested: bool = False,
    admission_deferred_at: datetime | None = None,
    run_number: int = 1,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    now = datetime.now(UTC)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        session.add(
            Run(
                id=run_id,
                organisation_id=_ORG,
                pipeline_id=_PIPELINE,
                snapshot_id=snapshot_id,
                stored_trigger_type="webhook",
                status=status,
                run_number=run_number,
                input_hash="hash",
                langgraph_thread_id=f"{_ORG}:{run_id}",
                cancellation_requested=cancellation_requested,
                admission_deferred_at=admission_deferred_at,
                dispatched_at=now,
                dispatcher="saq",
                heartbeat_at=now,
            )
        )
    return run_id


async def _fetch_run(engine: AsyncEngine, run_id: uuid.UUID) -> Run:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        return (await session.execute(select(Run).where(Run.id == run_id))).scalar_one()


# ---------------------------------------------------------------------------
# Pure decision helpers
# ---------------------------------------------------------------------------


class TestDrainFlagClassification:
    def test_only_exact_active_true_counts(self) -> None:
        assert _drain_is_active({"active": True}) is True

    @pytest.mark.parametrize("value", [None, {}, {"active": False}, {"active": "true"}, {"active": 1}, "active", ["active"]])
    def test_anything_else_is_inactive(self, value: Any) -> None:
        assert _drain_is_active(value) is False


class TestDeferralDecision:
    def test_pending_uncancelled_sandbox_graph_defers(self) -> None:
        assert _deferral_required("pending", False, _SANDBOX_GRAPH) is True

    def test_non_pending_status_proceeds(self) -> None:
        assert _deferral_required("running", False, _SANDBOX_GRAPH) is False

    def test_cancellation_requested_proceeds(self) -> None:
        assert _deferral_required("pending", True, _SANDBOX_GRAPH) is False

    def test_non_sandbox_graph_proceeds(self) -> None:
        assert _deferral_required("pending", False, _AGENT_GRAPH) is False

    def test_malformed_graph_fails_open(self) -> None:
        assert _deferral_required("pending", False, None) is False


# ---------------------------------------------------------------------------
# DB path: cheap fast path and the fenced deferral write
# ---------------------------------------------------------------------------


async def test_inactive_drain_returns_false_without_any_run_row(engine: AsyncEngine) -> None:
    """Drain inactive is the cheap path: no run row is even needed."""
    await _set_drain(engine, value={"active": False})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(uuid.uuid4()), org_id=str(_ORG))

    assert deferred is False


async def test_absent_drain_flag_returns_false(engine: AsyncEngine) -> None:
    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(uuid.uuid4()), org_id=str(_ORG))

    assert deferred is False


async def test_active_drain_with_pending_sandbox_run_defers_and_parks_row(engine: AsyncEngine) -> None:
    snapshot_id = await _seed_snapshot(engine, _SANDBOX_GRAPH)
    run_id = await _seed_run(engine, snapshot_id=snapshot_id, status="pending")
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(run_id), org_id=str(_ORG))

    assert deferred is True
    run = await _fetch_run(engine, run_id)
    assert run.admission_deferred_at is not None
    assert run.status == "pending"
    assert run.dispatched_at is None
    assert run.dispatcher is None
    assert run.heartbeat_at is None


async def test_existing_deferral_timestamp_is_preserved_by_coalesce(engine: AsyncEngine) -> None:
    snapshot_id = await _seed_snapshot(engine, _SANDBOX_GRAPH)
    original = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    run_id = await _seed_run(engine, snapshot_id=snapshot_id, status="pending", admission_deferred_at=original)
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(run_id), org_id=str(_ORG))

    assert deferred is True
    run = await _fetch_run(engine, run_id)
    assert run.admission_deferred_at is not None
    assert run.admission_deferred_at.replace(tzinfo=None, microsecond=0) == original.replace(tzinfo=None)


async def test_active_drain_with_non_sandbox_graph_proceeds(engine: AsyncEngine) -> None:
    snapshot_id = await _seed_snapshot(engine, _AGENT_GRAPH)
    run_id = await _seed_run(engine, snapshot_id=snapshot_id, status="pending")
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(run_id), org_id=str(_ORG))

    assert deferred is False
    run = await _fetch_run(engine, run_id)
    assert run.admission_deferred_at is None
    assert run.dispatched_at is not None
    assert run.dispatcher == "saq"


async def test_active_drain_with_non_pending_run_proceeds(engine: AsyncEngine) -> None:
    snapshot_id = await _seed_snapshot(engine, _SANDBOX_GRAPH)
    run_id = await _seed_run(engine, snapshot_id=snapshot_id, status="running")
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(run_id), org_id=str(_ORG))

    assert deferred is False
    run = await _fetch_run(engine, run_id)
    assert run.admission_deferred_at is None


async def test_active_drain_with_cancellation_requested_proceeds(engine: AsyncEngine) -> None:
    snapshot_id = await _seed_snapshot(engine, _SANDBOX_GRAPH)
    run_id = await _seed_run(engine, snapshot_id=snapshot_id, status="pending", cancellation_requested=True)
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(run_id), org_id=str(_ORG))

    assert deferred is False
    run = await _fetch_run(engine, run_id)
    assert run.admission_deferred_at is None


async def test_active_drain_with_missing_run_proceeds(engine: AsyncEngine) -> None:
    await _set_drain(engine, value={"active": True})

    deferred = await defer_sandbox_run_by_deploy_drain(engine, run_id=str(uuid.uuid4()), org_id=str(_ORG))

    assert deferred is False


async def test_flag_read_error_propagates_fail_hard() -> None:
    """An unreadable drain flag must PROPAGATE, never silently admit a run."""
    bare_engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    try:
        with pytest.raises(SQLAlchemyError):
            await defer_sandbox_run_by_deploy_drain(bare_engine, run_id=str(uuid.uuid4()), org_id=str(_ORG))
    finally:
        await bare_engine.dispose()


async def test_fenced_write_that_matches_no_row_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A concurrent claim/cancel between the read and the fenced write proceeds.

    The read sees a deferrable pending sandbox run, but the fenced UPDATE
    (status = 'pending' AND cancellation_requested = false) matches no row
    because another worker claimed it or a cancel landed in between. The gate
    must return False and let the existing claim path own the run.
    """
    import farna.core.deploy_drain_gate as gate

    class _Result:
        def __init__(self, *, scalar: Any = None, row: Any = None, fetched: Any = None) -> None:
            self._scalar = scalar
            self._row = row
            self._fetched = fetched

        def scalar_one_or_none(self) -> Any:
            return self._scalar

        def one_or_none(self) -> Any:
            return self._row

        def fetchone(self) -> Any:
            return self._fetched

    class _Session:
        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, stmt: Any, params: Any = None) -> _Result:
            self._calls += 1
            if self._calls == 1:
                return _Result(scalar={"active": True})
            if self._calls == 2:
                return _Result(row=("pending", False, _SANDBOX_GRAPH))
            return _Result(fetched=None)

    @asynccontextmanager
    async def _fake_background_session(_org_id: Any, *, engine: Any = None) -> AsyncGenerator[Any, None]:
        yield _Session()

    monkeypatch.setattr(gate, "background_session", _fake_background_session)

    deferred = await gate.defer_sandbox_run_by_deploy_drain(None, run_id=str(uuid.uuid4()), org_id=str(_ORG))  # type: ignore[arg-type]

    assert deferred is False


# ---------------------------------------------------------------------------
# execute_run wiring
# ---------------------------------------------------------------------------


async def test_execute_run_returns_deferred_without_claiming(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the gate defers, execute_run returns the deferred outcome and never claims."""
    from unittest.mock import AsyncMock, MagicMock

    import farna.core.deploy_drain_gate as gate
    import farna.core.pipeline_execution as pipeline_execution
    import farna.core.saq_worker as sw

    monkeypatch.setattr(sw, "_get_async_engine", lambda: MagicMock())
    gate_spy = AsyncMock(return_value=True)
    monkeypatch.setattr(gate, "defer_sandbox_run_by_deploy_drain", gate_spy)
    claim_spy = AsyncMock(return_value="tok")
    monkeypatch.setattr(pipeline_execution, "claim_run_async", claim_spy)

    result = await sw.execute_run({}, run_id=str(uuid.uuid4()), org_id=str(_ORG))

    assert result == {"status": "deferred_deploy_drain"}
    gate_spy.assert_awaited_once()
    claim_spy.assert_not_awaited()


async def test_execute_run_proceeds_to_claim_when_gate_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A False gate verdict leaves the ordinary claim path in charge."""
    from unittest.mock import AsyncMock, MagicMock

    import farna.core.deploy_drain_gate as gate
    import farna.core.pipeline_execution as pipeline_execution
    import farna.core.saq_worker as sw

    monkeypatch.setattr(sw, "_get_async_engine", lambda: MagicMock())
    gate_spy = AsyncMock(return_value=False)
    monkeypatch.setattr(gate, "defer_sandbox_run_by_deploy_drain", gate_spy)
    claim_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(pipeline_execution, "claim_run_async", claim_spy)

    result = await sw.execute_run({}, run_id=str(uuid.uuid4()), org_id=str(_ORG))

    assert result == {"status": "not_claimed"}
    gate_spy.assert_awaited_once()
    claim_spy.assert_awaited_once()
