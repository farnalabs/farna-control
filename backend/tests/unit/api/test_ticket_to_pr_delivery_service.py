"""Unit tests for production connector resolution of the governed ticket-to-PR loop."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar, Self

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.services import ticket_to_pr_delivery
from farna.api.services.ticket_to_pr_delivery import (
    TicketToPrBindingError,
    execute_ticket_to_pr_trigger_delivery,
)
from farna.core.ticket_to_pr.service import TicketToPrInputError
from farna.db.models.base import Base
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import Run

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_RUN = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000c1")


class _FakeHub:
    last: _FakeHub | None = None
    skipped: ClassVar[dict[uuid.UUID, str]] = {}

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.rows: list[Any] = []
        self.skipped = dict(type(self).skipped)
        type(self).last = self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def initialise(self, rows: list[Any]) -> None:
        self.rows = list(rows)

    def get(self, connector_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(id=connector_id)


class _SyncRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return SimpleNamespace(kind="adapter", args=args, kwargs=kwargs)


class _AsyncRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return "sentinel-outcome"


@pytest.fixture
async def connector_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[ConnectorInstance.__table__, Pipeline.__table__, Run.__table__],
            ),
        )
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.fixture(autouse=True)
async def _seed_pipeline_run(connector_factory: async_sessionmaker[AsyncSession]) -> None:
    async with connector_factory() as session, session.begin():
        session.add(
            Pipeline(
                id=_PIPELINE,
                organisation_id=_ORG,
                name="ticket-to-pr-pipeline",
                account_id=_ACCOUNT,
                owner_team_id=None,
            ),
        )
        session.add(
            Run(
                id=_RUN,
                organisation_id=_ORG,
                pipeline_id=_PIPELINE,
                snapshot_id=uuid.uuid4(),
                trigger_type="webhook",
                run_number=1,
                input_hash="a" * 64,
                langgraph_thread_id="ticket-to-pr-thread",
            ),
        )


async def _seed_connector(
    factory: async_sessionmaker[AsyncSession],
    *,
    connector_type_id: str,
    connector_id: uuid.UUID | None = None,
    status: str = "active",
    allowed_operations: list[str] | None = None,
    visibility: str = "org",
    owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    row_id = connector_id if connector_id is not None else uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            ConnectorInstance(
                id=row_id,
                organisation_id=_ORG,
                name=f"connector-{row_id.hex[:6]}",
                connector_type_id=connector_type_id,
                account_id=_ACCOUNT,
                credentials_ciphertext=b"ciphertext",
                config_json={},
                allowed_operations=[] if allowed_operations is None else allowed_operations,
                status=status,
                visibility=visibility,
                owner_team_id=owner_team_id,
            ),
        )
    return row_id


def _config(tracker_id: uuid.UUID, source_id: uuid.UUID) -> dict[str, Any]:
    return {
        "repository": "acme/repo",
        "base_branch": "develop",
        "tracker_connector_instance_id": str(tracker_id),
        "source_host_connector_instance_id": str(source_id),
    }


def _patch_delivery_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_SyncRecorder, _SyncRecorder, _AsyncRecorder]:
    tracker_build = _SyncRecorder()
    source_build = _SyncRecorder()
    execute = _AsyncRecorder()

    @asynccontextmanager
    async def fake_background_session(*args: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
        del args
        session_factory = kwargs.get("session_factory")
        if session_factory is not None:
            async with session_factory() as session, session.begin():
                yield session
            return
        yield SimpleNamespace()

    monkeypatch.setattr(ticket_to_pr_delivery, "background_session", fake_background_session)
    monkeypatch.setattr(ticket_to_pr_delivery, "create_secrets_backend", lambda **kwargs: SimpleNamespace(kwargs=kwargs))
    monkeypatch.setattr(ticket_to_pr_delivery, "get_settings", lambda: SimpleNamespace(fernet_key="unused"))
    monkeypatch.setattr(ticket_to_pr_delivery, "ConnectorHub", _FakeHub)
    monkeypatch.setattr(ticket_to_pr_delivery, "build_tracker_adapter", tracker_build)
    monkeypatch.setattr(ticket_to_pr_delivery, "build_source_host_adapter", source_build)
    monkeypatch.setattr(ticket_to_pr_delivery, "execute_governed_ticket_to_pr", execute)
    return tracker_build, source_build, execute


async def test_execute_trigger_delivery_resolves_connectors_and_runs_governed_loop(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker_build, source_build, execute = _patch_delivery_dependencies(monkeypatch)
    tracker_id = await _seed_connector(connector_factory, connector_type_id="linear", allowed_operations=["read", "write"])
    source_id = await _seed_connector(connector_factory, connector_type_id="github")
    engine = connector_factory.kw.get("bind")
    assert engine is not None

    outcome = await execute_ticket_to_pr_trigger_delivery(
        engine=engine,
        organisation_id=_ORG,
        run_id=_RUN,
        raw_config=_config(tracker_id, source_id),
    )
    assert outcome == "sentinel-outcome"
    assert len(tracker_build.calls) == 1
    assert tracker_build.calls[0][1] == {
        "allowed_operations": ["read", "write"],
        "visibility": "org",
        "connector_type_id": "linear",
    }
    assert len(source_build.calls) == 1
    assert source_build.calls[0][1] == {
        "allowed_operations": [],
        "visibility": "org",
        "connector_type_id": "github",
    }
    assert len(execute.calls) == 1
    call_args, call_kwargs = execute.calls[0]
    assert len(call_args) == 1
    assert call_args[0].kw["bind"] is engine
    assert call_args[0].kw["autobegin"] is False
    assert call_kwargs["organisation_id"] == _ORG
    assert call_kwargs["run_id"] == _RUN
    assert call_kwargs["repository"] == "acme/repo"
    assert call_kwargs["base_branch"] == "develop"
    hub = _FakeHub.last
    assert hub is not None
    assert [row.id for row in hub.rows] == [tracker_id, source_id]


async def test_execute_trigger_delivery_rejects_missing_tracker_connector(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    source_id = await _seed_connector(connector_factory, connector_type_id="github")
    with pytest.raises(TicketToPrInputError) as excinfo:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(uuid.uuid4(), source_id),
        )
    assert excinfo.value.error_code == "ticket_to_pr.connector_unavailable"


async def test_execute_trigger_delivery_rejects_missing_source_host_connector(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    tracker_id = await _seed_connector(connector_factory, connector_type_id="linear")
    with pytest.raises(TicketToPrInputError) as excinfo:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(tracker_id, uuid.uuid4()),
        )
    assert excinfo.value.error_code == "ticket_to_pr.connector_unavailable"


async def test_execute_trigger_delivery_rejects_wrong_connector_types(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    wrong_tracker = await _seed_connector(connector_factory, connector_type_id="github")
    source = await _seed_connector(connector_factory, connector_type_id="github")
    with pytest.raises(TicketToPrBindingError):
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(wrong_tracker, source),
        )

    tracker = await _seed_connector(connector_factory, connector_type_id="linear")
    wrong_source = await _seed_connector(connector_factory, connector_type_id="linear")
    with pytest.raises(TicketToPrBindingError):
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(tracker, wrong_source),
        )


async def test_execute_trigger_delivery_fails_closed_when_a_connector_is_skipped(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    tracker_id = await _seed_connector(connector_factory, connector_type_id="linear")
    source_id = await _seed_connector(connector_factory, connector_type_id="github")
    monkeypatch.setattr(_FakeHub, "skipped", {tracker_id: "decrypt failed"})
    with pytest.raises(TicketToPrBindingError) as excinfo:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(tracker_id, source_id),
        )
    assert str(tracker_id) in str(excinfo.value)


async def test_execute_trigger_delivery_rejects_malformed_config_before_database_access(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    with pytest.raises(TicketToPrInputError) as excinfo:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config={"repository": "acme/repo"},
        )
    assert excinfo.value.error_code == "ticket_to_pr.trigger_config_invalid"


async def test_execute_trigger_delivery_refuses_a_team_private_connector_outside_the_pipeline_team(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_delivery_dependencies(monkeypatch)
    _FakeHub.last = None
    tracker_id = await _seed_connector(
        connector_factory,
        connector_type_id="linear",
        visibility="team",
        owner_team_id=uuid.uuid4(),
    )
    source_id = await _seed_connector(connector_factory, connector_type_id="github")
    with pytest.raises(TicketToPrBindingError) as excinfo:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(tracker_id, source_id),
        )
    assert "team-private" in str(excinfo.value)
    assert _FakeHub.last is None
