"""FAR-3381: a refused MCP trigger_pipeline leaves no committed snapshot rows.

The mint gate refuses a manual run inside ``create_run`` (an unbound execution
environment slot or an ineligible binding). The enclosing ``_session(org_id)``
from ``mcp_server`` commits on a normal exit, so the refusal must escape the
session body and be caught at the tool level — exactly like
``PipelineNotRunnableError`` — otherwise the ``PipelineSnapshot`` and its
``SnapshotSchemaPin`` rows created moments earlier are committed even though
the run was refused, leaving an orphan snapshot and advancing the snapshot
version.

These tests drive the REAL ``trigger_pipeline`` tool against a real (SQLite)
session factory and a real ``_session`` transaction boundary. The snapshot
writer emits REAL ``PipelineSnapshot`` and ``SnapshotSchemaPin`` rows, so the
assertions observe committed database state — not an error dict over a mocked
session. A companion success test proves the harness would see the rows if the
transaction committed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import farna.api.mcp_server as ms
from farna.api.mcp_tools.runs import trigger_pipeline
from farna.composition_root.selection import EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT
from farna.db.models.base import Base
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.snapshot_schema_pin import SnapshotSchemaPin
from farna.ports import BindingDecision, BindingRefusedError, UnboundSlotError
from tests.unit.mcp.helpers import ORG_ID

_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")


class _Ctx:
    """Set/teardown the MCP ContextVars used by the tool and the real _session."""

    def setup_method(self) -> None:
        ms._ctx_org_id.set(ORG_ID)
        ms._ctx_role.set("operator")
        ms._ctx_user_id.set(_USER_ID)
        ms._ctx_key_id.set(_USER_ID)
        ms._ctx_auth_token.set("mk_testprefix_testsecretkey1234567890abc")
        ms._ctx_auth_type.set("api_key")
        ms._ctx_team_id.set(None)
        ms._ctx_node_allowed_tools.set(None)

    def teardown_method(self) -> None:
        for var in (
            ms._ctx_org_id,
            ms._ctx_role,
            ms._ctx_user_id,
            ms._ctx_key_id,
            ms._ctx_auth_token,
            ms._ctx_auth_type,
            ms._ctx_team_id,
        ):
            var.set(None)
        ms._ctx_node_allowed_tools.set(None)


@pytest.fixture
async def sqlite_factory(tmp_path: Path) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'trigger-refusal.db'}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[PipelineSnapshot.__table__, SnapshotSchemaPin.__table__],
            )
        )
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _snapshot_writer(nodes: list[dict[str, Any]] | None = None) -> Any:
    """A stand-in for create_snapshot_from_live_graph that emits REAL rows.

    Writes one ``PipelineSnapshot`` and one ``SnapshotSchemaPin`` row into the
    passed session and flushes them, so the enclosing transaction's
    commit/rollback decision is observable as database state.
    """
    graph_nodes = [{"id": str(uuid.uuid4())}] if nodes is None else nodes

    async def _write(session: AsyncSession, *, pipeline_id: uuid.UUID, account_id: uuid.UUID | None = None, **_kwargs: Any) -> PipelineSnapshot:
        snapshot_id = uuid.uuid4()
        snapshot = PipelineSnapshot(
            id=snapshot_id,
            organisation_id=ORG_ID,
            pipeline_id=pipeline_id,
            snapshot_version=1,
            account_id=account_id,
            graph_json={"nodes": graph_nodes},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
        )
        session.add(snapshot)
        pin = SnapshotSchemaPin(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            snapshot_id=snapshot_id,
            node_id=uuid.uuid4(),
            direction="input",
            schema_id=uuid.uuid4(),
            schema_version="1",
        )
        session.add(pin)
        await session.flush()
        return snapshot

    return _write


def _patches(
    factory: async_sessionmaker[AsyncSession],
    create_run: AsyncMock,
    *,
    snapshot_writer: Any = None,
) -> tuple[Any, ...]:
    return (
        patch.object(ms, "_get_session_factory", MagicMock(return_value=factory)),
        patch.object(ms, "validate_current_auth", new=AsyncMock(return_value=True)),
        patch.object(ms, "check_tool_scope", MagicMock()),
        patch.object(ms, "_trigger_pipeline_rate_allowed", new=AsyncMock(return_value=True)),
        patch.object(ms, "get_pipeline", new=AsyncMock(return_value=MagicMock(owner_team_id=None))),
        patch.object(ms, "_pipeline_team_gate", new=AsyncMock(return_value=(None, None))),
        patch.object(ms, "dispatch_run", new=AsyncMock()),
        patch(
            "farna.db.crud.pipeline_snapshot.create_snapshot_from_live_graph",
            new=_snapshot_writer() if snapshot_writer is None else snapshot_writer,
        ),
        patch("farna.db.crud.run.create_run", new=create_run),
    )


async def _committed_row_counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with factory() as session:
        snapshots = (await session.execute(text("SELECT COUNT(*) FROM pipeline_snapshots"))).scalar_one()
        pins = (await session.execute(text("SELECT COUNT(*) FROM snapshot_schema_pins"))).scalar_one()
    return int(snapshots), int(pins)


class TestTriggerRefusalRollsBackSnapshot(_Ctx):
    @pytest.mark.parametrize(
        ("error_factory", "expected_error"),
        [
            (
                lambda: UnboundSlotError(EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT, cause="no provider"),
                "binding_unbound",
            ),
            (
                lambda: BindingRefusedError(
                    BindingDecision(
                        port="execution_environment",
                        eligible=False,
                        refusal_code="missing_required_capability",
                        missing_required=("workspace.exec",),
                        capability_deltas=(),
                        available_capabilities=frozenset(),
                    ),
                    adapter_identity="adapter",
                ),
                "binding_refused",
            ),
        ],
    )
    async def test_refused_trigger_commits_no_snapshot_or_pin_rows(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
        error_factory: Any,
        expected_error: str,
    ) -> None:
        pipeline_id = uuid.uuid4()
        create_run = AsyncMock(side_effect=error_factory())
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(pipeline_id))
        assert result["error"] == expected_error
        if expected_error == "binding_refused":
            assert "execution_environment" in result["detail"]
            assert "adapter" in result["detail"]
            assert "workspace.exec" in result["detail"]

        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0

    async def test_empty_graph_refusal_commits_no_snapshot_or_pin_rows(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """FAR-3381 fresh-eyes follow-up: an empty graph is refused after the
        snapshot is created; that refusal must also unwind the transaction."""
        create_run = AsyncMock()
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run, snapshot_writer=_snapshot_writer(nodes=[])):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))
        assert result["error"] == "validation_failed"
        assert "no nodes" in result["detail"]
        create_run.assert_not_called()

        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0

    async def test_successful_trigger_commits_the_snapshot_and_pin_rows(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Control: the same harness observes committed rows when the run is
        created, proving the refusal assertions discriminate."""
        run = MagicMock()
        run.id = uuid.uuid4()
        run.langgraph_thread_id = str(uuid.uuid4())
        create_run = AsyncMock(return_value=run)
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))
        assert result["run_id"] == str(run.id)

        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 1
        assert pins == 1

    async def test_model_class_not_served_refusal_returns_named_code_without_committing(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """A mint-time unserved model-class refusal surfaces the named code to
        the MCP caller and unwinds the transaction with no committed snapshot."""
        from farna.core.model_class_registry import ModelClassNotServedError
        from farna.model_class_resolution import MODEL_CLASS_NOT_SERVED_ERROR_CODE

        refusal = ModelClassNotServedError("sandbox_agent node 'n1': model endpoint gateway 'registry' does not serve model class 'builder' and the class declares no 'fallback' — run refused pre-dispatch with no substitution (model_endpoint.model_class_not_served)")
        snapshot_writer = AsyncMock(side_effect=refusal)
        create_run = AsyncMock()
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run, snapshot_writer=snapshot_writer):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))

        assert result["error"] == "validation_failed"
        assert result["code"] == MODEL_CLASS_NOT_SERVED_ERROR_CODE
        assert "builder" in result["detail"]
        create_run.assert_not_called()
        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0

    async def test_work_item_refs_cap_exceeded_returns_structured_error_without_committing(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from farna.db.crud.run import WorkItemRefsCapExceededError

        create_run = AsyncMock(side_effect=WorkItemRefsCapExceededError(limit=2, submitted=3))
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))

        assert result["error"] == "work_item_refs_cap_exceeded"
        assert result["limit"] == 2
        assert result["submitted"] == 3
        assert "supplied 3" in result["detail"]
        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0

    async def test_absent_floor_component_returns_named_code_without_committing(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from farna.floor_components import (
            FLOOR_COMPONENT_ABSENT_SENTENCES,
            FLOOR_COMPONENT_FAILURE_CODES,
            FloorComponent,
            FloorComponentAbsentError,
        )

        refusal = FloorComponentAbsentError(FloorComponent.POLICY_DECISION_POINT)
        create_run = AsyncMock(side_effect=refusal)
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))

        assert result["error"] == "floor_component_absent"
        assert result["error_code"] == FLOOR_COMPONENT_FAILURE_CODES[FloorComponent.POLICY_DECISION_POINT]
        assert result["detail"] == FLOOR_COMPONENT_ABSENT_SENTENCES[FloorComponent.POLICY_DECISION_POINT]
        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0


async def test_mcp_session_warns_and_still_yields_when_user_context_is_invalid(
    sqlite_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A missing MCP user context is logged and never masks the yielded session."""
    monkeypatch.setattr(ms, "_get_session_factory", MagicMock(return_value=sqlite_factory))
    caplog.set_level(logging.WARNING, logger="farna.api.mcp_server")
    token = ms._ctx_user_id.set(None)
    try:
        async with ms._session(ORG_ID) as session:
            assert session is not None
    finally:
        ms._ctx_user_id.reset(token)
    assert "mcp.session_user_context_failed" in caplog.text


class TestTriggerBudgetReservationRefusal(_Ctx):
    async def test_budget_refusal_returns_structured_error_and_rolls_back_snapshot(
        self,
        sqlite_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from datetime import date
        from decimal import Decimal

        from farna.db.crud.daily_run_count import BudgetReservationExceededError

        exc = BudgetReservationExceededError(
            scope="organisation",
            limit_usd=Decimal("2.000000"),
            spent_usd=Decimal("1.000000"),
            reserved_usd=Decimal("1.000000"),
            estimate_usd=Decimal("1.000000"),
            tolerance_usd=Decimal("0.000000"),
            day=date(2026, 12, 28),
        )
        create_run = AsyncMock(side_effect=exc)
        with ExitStack() as stack:
            for patcher in _patches(sqlite_factory, create_run):
                stack.enter_context(patcher)
            result = await trigger_pipeline(pipeline_id=str(uuid.uuid4()))

        assert result["error"] == "budget.reservation_exceeded"
        assert result["scope"] == "organisation"
        assert result["limit_usd"] == "2.000000"
        assert result["reserved_usd"] == "1.000000"
        assert result["day"] == "2026-12-28"
        snapshots, pins = await _committed_row_counts(sqlite_factory)
        assert snapshots == 0
        assert pins == 0
