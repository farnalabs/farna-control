"""Unit tests for GET /api/v1/runs/{run_id}/events (FAR-98, FAR-3134).

The endpoint now reads the DURABLE run-event log. These tests pin the wire
contract: the same response shape as before, the store is asked for the right
window/filter, and an expired cursor is an explicit 410 rather than an empty
success.
"""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.api.dependencies import _get_engine, _get_session_factory, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.runs import RunNotFoundError
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key, get_current_user
from farna.auth.jwt import TenantPrincipal
from farna.core.pipeline_engine.event_store import ReplayPage, RunEvent, RunEventStore
from farna.db.models.base import Base
from farna.db.models.run import Run
from farna.db.models.run_event import RunEventRecord
from farna.settings import Settings, get_settings

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_RUN_ID = uuid.uuid4()


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        redis_url="redis://localhost:6379/0",
    )


def _make_mock_session() -> MagicMock:
    """Async session that supports `async with session.begin()` (auth dependency)."""
    session = MagicMock()
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=exec_result)
    return session


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    mock_session = _make_mock_session()

    async def override_session() -> AsyncGenerator[MagicMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: TenantPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
    )
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def _make_run() -> MagicMock:
    run = MagicMock()
    run.id = _RUN_ID
    run.status = "running"
    return run


def _event(seq: int, event_type: str, payload: dict[str, Any]) -> RunEvent:
    return RunEvent(seq=seq, event_type=event_type, run_id=_RUN_ID, payload=payload, timestamp=datetime.now(UTC))


class _FakeStore:
    """Stand-in for RunEventStore that records the requested read window."""

    def __init__(self, page: ReplayPage) -> None:
        self.page = page
        self.calls: list[dict[str, Any]] = []

    async def read_since(self, run_id: uuid.UUID, since_seq: int, *, event_types=None, node_id=None) -> ReplayPage:
        self.calls.append({"run_id": run_id, "since_seq": since_seq, "event_types": event_types, "node_id": node_id})
        return self.page


def _patch_store(monkeypatch: pytest.MonkeyPatch, store: _FakeStore) -> None:
    monkeypatch.setattr("farna.api.routes.runs.RunEventStore", lambda _factory: store)


def test_get_run_events_returns_durable_events_since_seq(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the caller's window is returned, in the existing wire shape."""
    store = _FakeStore(
        ReplayPage(
            events=[
                _event(2, "node.stdout_chunk", {"node_id": "n1", "chunk": "hello"}),
                _event(4, "node.stderr_chunk", {"node_id": "n1", "chunk": "warn"}),
            ],
            cursor_expired=False,
            oldest_seq=1,
            has_more=False,
        )
    )
    _patch_store(monkeypatch, store)

    monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(return_value=_make_run()))
    resp = client.get(f"/api/v1/runs/{_RUN_ID}/events?since_seq=1")

    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == str(_RUN_ID)
    assert [e["seq"] for e in body["events"]] == [2, 4]
    assert body["events"][0]["event_type"] == "node.stdout_chunk"
    assert body["events"][0]["payload"]["chunk"] == "hello"
    assert "ts" in body["events"][0]
    assert store.calls[0]["since_seq"] == 1
    assert store.calls[0]["event_types"] == (
        "node.stdout_chunk",
        "node.stderr_chunk",
        "node_started",
        "node_completed",
        "node_failed",
    )


def test_get_run_events_passes_node_filter_to_the_store(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FakeStore(
        ReplayPage(
            events=[_event(2, "node.stdout_chunk", {"node_id": "n2", "chunk": "b"})],
            cursor_expired=False,
            oldest_seq=1,
            has_more=False,
        )
    )
    _patch_store(monkeypatch, store)

    monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(return_value=_make_run()))
    resp = client.get(f"/api/v1/runs/{_RUN_ID}/events?node_id=n2")

    assert resp.status_code == 200
    assert store.calls[0]["node_id"] == "n2"
    assert [e["payload"]["node_id"] for e in resp.json()["events"]] == ["n2"]


def test_get_run_events_empty_when_nothing_retained_or_published(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_store(monkeypatch, _FakeStore(ReplayPage(events=[], cursor_expired=False, oldest_seq=None, has_more=False)))

    monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(return_value=_make_run()))
    resp = client.get(f"/api/v1/runs/{_RUN_ID}/events")

    assert resp.status_code == 200
    assert not resp.json()["events"]


def test_get_run_events_expired_cursor_is_410_not_empty_success(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_store(monkeypatch, _FakeStore(ReplayPage(events=[], cursor_expired=True, oldest_seq=12, has_more=False)))

    monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(return_value=_make_run()))
    resp = client.get(f"/api/v1/runs/{_RUN_ID}/events?since_seq=3")

    assert resp.status_code == 410
    body = resp.json()
    assert body["code"] == "cursor_expired"
    assert "oldest retained seq 12" in body["detail"]


def test_get_run_events_404_when_run_not_found(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(side_effect=RunNotFoundError(_RUN_ID)))
    resp = client.get(f"/api/v1/runs/{_RUN_ID}/events")

    assert resp.status_code == 404


async def _seed_route_event(engine: AsyncEngine, run_id: uuid.UUID) -> None:
    """Create the run_events table and persist one event through the store."""
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Run.__table__, RunEventRecord.__table__]))
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    await RunEventStore(maker).append_batch(
        [
            RunEvent(
                seq=1,
                event_type="node.stdout_chunk",
                run_id=run_id,
                payload={"node_id": "n1", "chunk": "hello"},
            )
        ]
    )


def test_get_run_events_returns_200_through_autobegin_false_factory(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression FAR-3445: the DI session factory is ``autobegin=False``."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'route_events.db'}",
        poolclass=NullPool,
    )
    try:
        asyncio.run(_seed_route_event(engine, _RUN_ID))
        factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        app.dependency_overrides[_get_session_factory] = lambda: factory
        monkeypatch.setattr("farna.api.routes.runs._do_get_run", AsyncMock(return_value=_make_run()))

        resp = client.get(f"/api/v1/runs/{_RUN_ID}/events")

        assert resp.status_code == 200
        assert [event["seq"] for event in resp.json()["events"]] == [1]
    finally:
        asyncio.run(engine.dispose())
