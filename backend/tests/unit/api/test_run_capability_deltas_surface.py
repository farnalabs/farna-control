"""Display-surface proofs for run binding capability deltas (TRK-04)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.api.routes.runs import (
    _build_run_response,
    _capability_delta_display_rows,
    _do_get_capability_deltas,
    _RunDisplayContext,
)
from farna.binding_snapshot import build_slot_snapshots
from farna.db.models.base import Base
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot

_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[RunBindingSnapshot.__table__]))
    yield eng
    await eng.dispose()


async def _seed_snapshot_rows(engine: AsyncEngine, *, run_id: uuid.UUID) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    profile = SimpleNamespace(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        provider_type="e2b",
        name="p",
        config_json={},
        capabilities_json=[],
        network_policy="outbound",
        persistence_policy="ephemeral",
        max_node_seconds=None,
        visibility="org",
        owner_team_id=None,
        status="active",
        image_ref=None,
        provider_hint=None,
    )
    snapshots = build_slot_snapshots(environment_profile=profile)
    async with maker() as session:
        for slot in snapshots:
            if slot.slot in {"tracker", "source_host"}:
                session.add(RunBindingSnapshot(run_id=run_id, **slot.to_record()))
        await session.commit()


async def test_capability_deltas_helper_reads_snapshot_rows_for_display(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_snapshot_rows(engine, run_id=_RUN_ID)
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    rows = await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4()), _RUN_ID)
    assert rows is not None
    assert len(rows) == 1
    delta = rows[0]
    assert delta["port"] == "tracker"
    assert delta["adapter_identifier"] == "linear"
    assert delta["adapter_version"] == "1"
    assert delta["capability"] == "work_item.list"
    assert delta["requirement"] == "optional"
    assert delta["reason"] == "not_declared"
    assert delta["effect"]
    assert delta["reference"] == "binding_snapshot.tracker:linear"


async def test_capability_deltas_helper_returns_none_when_no_snapshot_rows(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    assert await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4()), uuid.uuid4()) is None


async def test_capability_deltas_helper_logs_and_returns_none_on_failure(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock(side_effect=RuntimeError("database unavailable")))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    assert await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4()), _RUN_ID) is None


def test_capability_delta_display_rows_ignores_missing_deltas() -> None:
    row = SimpleNamespace(slot="tracker", capability_deltas=None)
    assert not _capability_delta_display_rows([row])  # type: ignore[list-item]


def test_build_run_response_carries_capability_deltas_display_rows() -> None:
    run = Run(
        id=_RUN_ID,
        pipeline_id=uuid.uuid4(),
        status="pending",
        trigger_type="manual",
        run_number=1,
        langgraph_thread_id="thread-cap-deltas",
    )
    rows = [
        {
            "port": "tracker",
            "contract_version": "1.0",
            "adapter_identifier": "linear",
            "adapter_version": "1",
            "capability": "work_item.list",
            "requirement": "optional",
            "reason": "not_declared",
            "effect": "run proceeds without work-item listing",
            "reference": "binding_snapshot.tracker:linear",
        },
    ]
    response = _build_run_response(run, _RunDisplayContext(capability_deltas=rows))
    assert response.capability_deltas == rows
