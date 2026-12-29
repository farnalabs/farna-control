"""Display-surface proofs for run binding capability deltas (TRK-04)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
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
from farna.composition_root import build_tracker_adapter
from farna.db.models.base import Base
from farna.db.models.run import Run
from farna.db.models.run_binding_snapshot import RunBindingSnapshot
from farna.ports.tracker import CAPABILITY_WORK_ITEM_LIST

_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


class _FakeTrackerConnector:
    async def resolve(self, issue_ref: str) -> dict[str, Any]:
        return {"id": issue_ref}

    async def update_status(self, issue_ref: str, status: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "status": status}

    async def comment(self, issue_ref: str, body: str) -> dict[str, Any]:
        return {"issue_id": issue_ref, "body": body}

    async def get_comments(self, issue_ref: str) -> list[dict[str, Any]]:
        del issue_ref
        return []


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[RunBindingSnapshot.__table__]))
    yield eng
    await eng.dispose()


async def _seed_snapshot_rows(engine: AsyncEngine, *, run_id: uuid.UUID, tracker_binding: Any | None = None) -> None:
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
    snapshots = build_slot_snapshots(
        environment_profile=profile,
        tracker_binding=tracker_binding if tracker_binding is not None else build_tracker_adapter(_FakeTrackerConnector()),
    )
    async with maker() as session:
        for slot in snapshots:
            if slot.slot == "tracker":
                session.add(RunBindingSnapshot(run_id=run_id, **slot.to_record()))
        await session.commit()


async def test_capability_deltas_helper_surfaces_fault_injected_optional_delta_on_run_record(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.adapters.tracker import TrackerAdapter

    adapter = TrackerAdapter(_FakeTrackerConnector(), optional_capabilities=(CAPABILITY_WORK_ITEM_LIST,))
    await _seed_snapshot_rows(engine, run_id=_RUN_ID, tracker_binding=adapter)
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    rows = await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4(), org_role="admin", via_api_key=False, key_scope=None, team_id=None), _RUN_ID)
    assert rows is not None
    delta = next(row for row in rows if row["capability"] == CAPABILITY_WORK_ITEM_LIST)
    assert delta["port"] == "tracker"
    assert delta["adapter_identifier"] == "linear"
    assert delta["adapter_version"] == "1"
    assert delta["requirement"] == "optional"
    assert delta["reason"].strip()
    assert delta["effect"].strip()
    assert delta["reference"] == "binding_snapshot.tracker:linear"


async def test_capability_deltas_helper_reads_snapshot_rows_for_display(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_snapshot_rows(engine, run_id=_RUN_ID)
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    rows = await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4(), org_role="admin", via_api_key=False, key_scope=None, team_id=None), _RUN_ID)
    assert rows is not None
    assert len(rows) == 1
    delta = rows[0]
    assert delta["port"] == "tracker"
    assert delta["adapter_identifier"] == "linear"
    assert delta["adapter_version"] == "1"
    assert delta["capability"] == "work_item.list"
    assert delta["requirement"] == "optional"
    assert delta["reason"] == "The tracker binding is bound by issue reference and does not list work items."
    assert delta["effect"] == "Ticket read, link and write remain available; work-item listing is reported as an optional capability delta."
    assert delta["reference"] == "binding_snapshot.tracker:linear"


async def test_capability_deltas_helper_returns_none_when_no_snapshot_rows(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    assert await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4(), org_role="admin", via_api_key=False, key_scope=None, team_id=None), uuid.uuid4()) is None


async def test_capability_deltas_helper_logs_and_returns_none_on_failure(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock(side_effect=RuntimeError("database unavailable")))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    assert await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4(), org_role="admin", via_api_key=False, key_scope=None, team_id=None), _RUN_ID) is None


async def test_capability_deltas_helper_reraises_cancellation(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    monkeypatch.setattr("farna.api.routes.runs.set_rls_org", AsyncMock(side_effect=asyncio.CancelledError()))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    with pytest.raises(asyncio.CancelledError):
        await _do_get_capability_deltas(maker, SimpleNamespace(organisation_id=uuid.uuid4(), account_id=uuid.uuid4(), org_role="admin", via_api_key=False, key_scope=None, team_id=None), _RUN_ID)


def test_capability_delta_display_rows_ignores_missing_deltas() -> None:
    row = SimpleNamespace(slot="tracker", capability_deltas=None)
    assert not _capability_delta_display_rows([row])  # type: ignore[list-item] - lightweight stub lacks snapshot fields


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
