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
from farna.db.models.run_binding_snapshot import RunBindingSnapshot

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
                tables=[ConnectorInstance.__table__, Pipeline.__table__, Run.__table__, RunBindingSnapshot.__table__],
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
                workspace_id=uuid.uuid4(),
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


async def _seed_snapshot(
    factory: async_sessionmaker[AsyncSession],
    *,
    slot: str,
    adapter_identifier: str,
) -> None:
    async with factory() as session, session.begin():
        session.add(
            RunBindingSnapshot(
                id=uuid.uuid4(),
                run_id=_RUN,
                slot=slot,
                contract_version="1.0",
                adapter_identifier=adapter_identifier,
                adapter_version="1",
                adapter_digest="sha256:" + "a" * 64,
                manifest_digest="sha256:" + "b" * 64,
                resolved_capabilities=[],
                capability_deltas=[],
                model_requested_classes=[],
                model_requested_identities=[],
                model_served_identities=[],
                model_identity_origins=[],
                model_identity_provenance={},
                binding_config={"binding": adapter_identifier},
            ),
        )


def _patch_delivery_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_SyncRecorder, _SyncRecorder, _AsyncRecorder, _SyncRecorder, _SyncRecorder]:
    tracker_build = _SyncRecorder()
    source_build = _SyncRecorder()
    execute = _AsyncRecorder()
    jira_build = _SyncRecorder()
    gitlab_build = _SyncRecorder()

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
    monkeypatch.setattr(ticket_to_pr_delivery, "build_jira_tracker_adapter", jira_build)
    monkeypatch.setattr(ticket_to_pr_delivery, "build_gitlab_source_host_adapter", gitlab_build)
    monkeypatch.setattr(ticket_to_pr_delivery, "execute_governed_ticket_to_pr", execute)
    return tracker_build, source_build, execute, jira_build, gitlab_build


async def test_execute_trigger_delivery_resolves_connectors_and_runs_governed_loop(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker_build, source_build, execute, jira_build, gitlab_build = _patch_delivery_dependencies(monkeypatch)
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
    assert not jira_build.calls
    assert not gitlab_build.calls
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


async def test_execute_trigger_delivery_selects_jira_and_gitlab_named_builders(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker_build, source_build, execute, jira_build, gitlab_build = _patch_delivery_dependencies(monkeypatch)
    tracker_id = await _seed_connector(
        connector_factory,
        connector_type_id="jira",
        allowed_operations=["read", "write"],
    )
    source_id = await _seed_connector(connector_factory, connector_type_id="gitlab", allowed_operations=["read", "write"])
    engine = connector_factory.kw["bind"]
    assert engine is not None

    outcome = await execute_ticket_to_pr_trigger_delivery(
        engine=engine,
        organisation_id=_ORG,
        run_id=_RUN,
        raw_config=_config(tracker_id, source_id),
    )
    assert outcome == "sentinel-outcome"
    assert not tracker_build.calls
    assert not source_build.calls
    assert len(jira_build.calls) == 1
    assert jira_build.calls[0][1] == {
        "allowed_operations": ["read", "write"],
        "visibility": "org",
        "connector_type_id": "jira",
    }
    assert len(gitlab_build.calls) == 1
    assert gitlab_build.calls[0][1] == {
        "allowed_operations": ["read", "write"],
        "visibility": "org",
        "connector_type_id": "gitlab",
    }
    assert len(execute.calls) == 1


async def test_execute_trigger_delivery_honours_mint_snapshot_bindings(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker_build, source_build, execute, jira_build, gitlab_build = _patch_delivery_dependencies(monkeypatch)
    await _seed_snapshot(connector_factory, slot="tracker", adapter_identifier="jira")
    await _seed_snapshot(connector_factory, slot="source_host", adapter_identifier="gitlab")
    tracker_id = await _seed_connector(connector_factory, connector_type_id=" JIRA ")
    source_id = await _seed_connector(connector_factory, connector_type_id="GitLab")
    outcome = await execute_ticket_to_pr_trigger_delivery(
        engine=connector_factory.kw["bind"],
        organisation_id=_ORG,
        run_id=_RUN,
        raw_config=_config(tracker_id, source_id),
    )
    assert outcome == "sentinel-outcome"
    assert len(jira_build.calls) == 1
    assert jira_build.calls[0][1]["connector_type_id"] == " JIRA "
    assert len(gitlab_build.calls) == 1
    assert gitlab_build.calls[0][1]["connector_type_id"] == "GitLab"
    assert not tracker_build.calls
    assert not source_build.calls
    assert len(execute.calls) == 1


async def test_execute_trigger_delivery_accepts_unbound_mint_snapshot_and_rejects_conflicts(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker_build, source_build, execute, jira_build, gitlab_build = _patch_delivery_dependencies(monkeypatch)
    await _seed_snapshot(connector_factory, slot="tracker", adapter_identifier="unbound:tracker")
    await _seed_snapshot(connector_factory, slot="source_host", adapter_identifier="unbound:source_host")
    tracker_id = await _seed_connector(connector_factory, connector_type_id="jira")
    source_id = await _seed_connector(connector_factory, connector_type_id="gitlab")
    outcome = await execute_ticket_to_pr_trigger_delivery(
        engine=connector_factory.kw["bind"],
        organisation_id=_ORG,
        run_id=_RUN,
        raw_config=_config(tracker_id, source_id),
    )
    assert outcome == "sentinel-outcome"
    assert len(jira_build.calls) == 1
    assert len(gitlab_build.calls) == 1
    assert len(execute.calls) == 1

    async with connector_factory() as session, session.begin():
        rows = (await session.execute(RunBindingSnapshot.__table__.select())).all()
        for row in rows:
            await session.execute(RunBindingSnapshot.__table__.delete().where(RunBindingSnapshot.id == row.id))
    await _seed_snapshot(connector_factory, slot="tracker", adapter_identifier="jira")
    linear_id = await _seed_connector(connector_factory, connector_type_id="linear")
    with pytest.raises(TicketToPrBindingError) as tracker_conflict:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(linear_id, source_id),
        )
    assert "mint snapshot bound the tracker slot to 'jira'" in str(tracker_conflict.value)

    async with connector_factory() as session, session.begin():
        rows = (await session.execute(RunBindingSnapshot.__table__.select())).all()
        for row in rows:
            await session.execute(RunBindingSnapshot.__table__.delete().where(RunBindingSnapshot.id == row.id))
    await _seed_snapshot(connector_factory, slot="source_host", adapter_identifier="gitlab")
    github_id = await _seed_connector(connector_factory, connector_type_id="github")
    jira_id = await _seed_connector(connector_factory, connector_type_id="jira")
    with pytest.raises(TicketToPrBindingError) as source_conflict:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(jira_id, github_id),
        )
    assert "mint snapshot bound the source-host slot to 'gitlab'" in str(source_conflict.value)

    async with connector_factory() as session, session.begin():
        rows = (await session.execute(RunBindingSnapshot.__table__.select())).all()
        for row in rows:
            await session.execute(RunBindingSnapshot.__table__.delete().where(RunBindingSnapshot.id == row.id))
    await _seed_snapshot(connector_factory, slot="tracker", adapter_identifier="bitbucket")
    with pytest.raises(TicketToPrBindingError) as unsupported_snapshot:
        await execute_ticket_to_pr_trigger_delivery(
            engine=connector_factory.kw["bind"],
            organisation_id=_ORG,
            run_id=_RUN,
            raw_config=_config(jira_id, source_id),
        )
    assert "unsupported binding 'bitbucket'" in str(unsupported_snapshot.value)
    assert not tracker_build.calls
    assert not source_build.calls


async def test_execute_trigger_delivery_builds_real_named_jira_and_gitlab_adapters(
    connector_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.adapters.source_host import GitLabSourceHostAdapter
    from farna.adapters.tracker import JiraTrackerAdapter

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
    monkeypatch.setattr(ticket_to_pr_delivery, "execute_governed_ticket_to_pr", execute)
    tracker_id = await _seed_connector(
        connector_factory,
        connector_type_id="jira",
        allowed_operations=["read", "write"],
    )
    source_id = await _seed_connector(
        connector_factory,
        connector_type_id="gitlab",
        allowed_operations=["read", "write"],
    )
    outcome = await execute_ticket_to_pr_trigger_delivery(
        engine=connector_factory.kw["bind"],
        organisation_id=_ORG,
        run_id=_RUN,
        raw_config=_config(tracker_id, source_id),
    )
    assert outcome == "sentinel-outcome"
    assert len(execute.calls) == 1
    call_kwargs = execute.calls[0][1]
    tracker_adapter = call_kwargs["tracker"]
    source_host_adapter = call_kwargs["source_host"]
    assert isinstance(tracker_adapter, JiraTrackerAdapter)
    assert isinstance(source_host_adapter, GitLabSourceHostAdapter)
    assert tracker_adapter.adapter_identity == "jira"
    assert source_host_adapter.adapter_identity == "gitlab"
    assert tracker_adapter._acl.allowed_operations == frozenset({"read", "write"})
    assert source_host_adapter._acl.allowed_operations == frozenset({"read", "write"})
