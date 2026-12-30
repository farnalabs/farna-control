"""Rejected SCIM writes are recorded, shown to admins and only an admin clears them (FAR-3656).

Real SCIM routes, real admin routes and a real SQLite session: the record has
to survive the request transaction it is reporting on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.types import Message, Receive, Scope, Send

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.api.middleware.rate_limiter import ScimRateLimitMiddleware
from farna.api.scim import rejected_writes
from farna.api.scim.rejected_writes import ScimRejectedWriteMiddleware, build_rejected_write
from farna.auth.dependencies import get_current_tenant_user, get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.auth.scim_auth import get_scim_plan_context
from farna.core.audit_coverage import audit_session
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.crud import scim_rejected_write as crud
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.notification import Dismissal, Notification
from farna.db.models.org_membership import OrgMembership
from farna.db.models.organisation import Organisation
from farna.db.models.scim_rejected_write import ScimRejectedWrite
from farna.db.models.team import Team
from farna.db.models.team_membership import TeamMembership
from farna.settings import get_settings
from tests.unit.scim.helpers import AUTH_HEADERS, ORG_ID, SCIM_TOKEN, make_settings

_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_MEMBER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a3")
_OTHER_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
_ADMIN_URL = "/api/v1/admin/scim/rejected-writes"
_GROUP_URL = f"/scim/v2/Groups/{_TEAM_ID}"

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    OrgMembership.__table__,
    Team.__table__,
    TeamMembership.__table__,
    Notification.__table__,
    Dismissal.__table__,
    ScimRejectedWrite.__table__,
]


def _settings(**overrides: object) -> Any:
    values: dict[str, object] = {"scim_enabled": True, "scim_default_org_id": str(ORG_ID)}
    values.update(overrides)
    return make_settings(**values)


async def _seed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
    async with async_sessionmaker(engine)() as session, session.begin():
        session.add(Organisation(id=ORG_ID, name="Org", slug="org"))
        session.add(Organisation(id=_OTHER_ORG_ID, name="Other", slug="other"))
        for account_id, email in ((_ADMIN_ID, "admin@example.com"), (_MEMBER_ID, "member@example.com")):
            session.add(Account(id=account_id, email=email, display_name=email, kind="human", auth_provider="local", preferences={}))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_ADMIN_ID, role="admin"))
        session.add(OrgMembership(organisation_id=ORG_ID, account_id=_MEMBER_ID, role="runner"))
        session.add(Team(id=_TEAM_ID, organisation_id=ORG_ID, name="Platform", account_id=_ADMIN_ID))


class _Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.maker() as session:
            yield session

    def run(self, work: Callable[[AsyncSession], Coroutine[Any, Any, Any]]) -> Any:
        async def _go() -> Any:
            async with self.maker() as session, session.begin():
                return await work(session)

        return asyncio.run(_go())

    def rows(self) -> list[ScimRejectedWrite]:
        async def _read(session: AsyncSession) -> list[ScimRejectedWrite]:
            result = await session.execute(select(ScimRejectedWrite).order_by(ScimRejectedWrite.resource_key, ScimRejectedWrite.method))
            return list(result.scalars().all())

        return self.run(_read)

    def notifications(self) -> list[Notification]:
        async def _read(session: AsyncSession) -> list[Notification]:
            return list((await session.execute(select(Notification))).scalars().all())

        return self.run(_read)

    def team_name(self) -> str:
        async def _read(session: AsyncSession) -> str:
            return str(await session.scalar(select(Team.name).where(Team.id == _TEAM_ID)))

        return self.run(_read)

    def record(self, write: crud.RejectedWrite, org_id: uuid.UUID = ORG_ID) -> None:
        self.run(lambda session: crud.record_rejected_write(session, org_id, write))

    def dismiss(self, dismiss_scope: str) -> None:
        """Dismiss every notification, as the administrator."""

        async def _dismiss(session: AsyncSession) -> None:
            for notification in (await session.execute(select(Notification))).scalars().all():
                session.add(Dismissal(organisation_id=ORG_ID, notification_id=notification.id, dismissed_by_user_id=_ADMIN_ID, dismiss_scope=dismiss_scope))

        self.run(_dismiss)


@pytest.fixture(autouse=True)
def _fresh_throttle_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rejected_writes, "_surface_written", {})
    monkeypatch.setattr(rejected_writes, "_surface_in_flight", set())


@pytest.fixture
def database() -> Generator[_Database, None, None]:
    # In-memory via StaticPool: no file fsync or cross-connection SQLite lock
    # can stall a write past the middleware's 5s best-effort record budget.
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    asyncio.run(_seed(engine))
    yield _Database(engine)
    asyncio.run(engine.dispose())


@pytest.fixture
def client(database: _Database) -> Generator[TestClient, None, None]:
    principal = TenantPrincipal(username="admin@example.com", organisation_id=ORG_ID, account_id=_ADMIN_ID, org_role="admin")
    overrides: dict[Any, Any] = {
        get_settings: lambda: _settings(),
        get_db_session: database.session,
        audit_session: database.session,
        _get_engine: lambda: None,
        get_scim_plan_context: lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team")),
        get_current_tenant_user: lambda: principal,
        get_current_tenant_user_or_api_key: lambda: principal,
    }
    previous = {key: app.dependency_overrides.get(key) for key in overrides}
    app.dependency_overrides.update(overrides)
    try:
        # Only the SCIM routes' own audit append is stubbed: there is no audit table here.
        with (
            patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()),
            patch("farna.auth.scim_auth.override_or", new=lambda _name, value: value),
        ):
            yield TestClient(app)
    finally:
        for key, value in previous.items():
            if value is None:
                app.dependency_overrides.pop(key, None)
            else:
                app.dependency_overrides[key] = value


def _patch_body(*operations: dict[str, object]) -> dict[str, object]:
    return {"schemas": [_PATCH_SCHEMA], "Operations": list(operations)}


def _remove_unknown_member() -> dict[str, object]:
    """A rename plus an add of a member the org does not know: the whole PATCH is refused."""
    return _patch_body(
        {"op": "replace", "path": "displayName", "value": "Renamed"},
        {"op": "add", "path": "members", "value": [{"value": str(uuid.uuid4())}]},
    )


def test_a_rejected_group_patch_is_recorded_after_its_transaction_rolls_back(client: TestClient, database: _Database) -> None:
    response = client.patch(_GROUP_URL, json=_remove_unknown_member(), headers=AUTH_HEADERS)

    assert response.status_code == 400, response.text
    assert response.json()["scimType"] == "invalidValue"
    assert database.team_name() == "Platform"
    (row,) = database.rows()
    assert (row.resource_type, row.resource_id, row.method, row.status_code) == ("Group", _TEAM_ID, "PATCH", 400)
    assert row.scim_type == "invalidValue"
    assert row.detail.startswith("Invalid member value")
    (notification,) = database.notifications()
    assert (notification.scope, notification.level, notification.category) == ("admin", "warning", "scim.write_rejected")
    assert notification.action_url == "/admin/users#scim-sync"


def test_retries_coalesce_and_notify_once(client: TestClient, database: _Database) -> None:
    for _ in range(3):
        client.patch(_GROUP_URL, json=_remove_unknown_member(), headers=AUTH_HEADERS)

    (row,) = database.rows()
    assert (row.failure_count, row.revision) == (3, 3)
    assert len(database.notifications()) == 1


def _fail_a_delete(client: TestClient) -> None:
    client.delete(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS)


def test_many_failing_targets_notify_once_while_the_notification_is_undismissed(client: TestClient, database: _Database) -> None:
    for _ in range(3):
        _fail_a_delete(client)

    assert len(database.notifications()) == 1


@pytest.mark.parametrize("dismiss_scope", ["self", "scope"])
def test_a_dismissed_notification_does_not_silence_later_failures(client: TestClient, database: _Database, dismiss_scope: str) -> None:
    _fail_a_delete(client)
    database.dismiss(dismiss_scope)

    _fail_a_delete(client)
    _fail_a_delete(client)

    assert len(database.rows()) == 3
    assert len(database.notifications()) == 2


def test_an_expired_notification_does_not_silence_later_failures(client: TestClient, database: _Database) -> None:
    _fail_a_delete(client)
    database.run(lambda session: session.execute(update(Notification).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))))

    _fail_a_delete(client)

    assert len(database.notifications()) == 2


def test_a_failed_first_notification_is_sent_with_the_next_failure(client: TestClient, database: _Database) -> None:
    with patch.object(rejected_writes, "create_notification", new=AsyncMock(side_effect=RuntimeError("no notifications"))):
        _fail_a_delete(client)

    _fail_a_delete(client)

    assert len(database.notifications()) == 1


class _ExhaustedRegistry:
    """A shared bucket with nothing left, as during a large first sync."""

    async def check(self, _key: str, _max_requests: int, _window_s: int) -> bool:
        return False


def test_requests_throttled_by_the_real_rate_limiter_raise_one_organisation_warning(client: TestClient, database: _Database) -> None:
    limiter = ScimRateLimitMiddleware(app, settings=_settings(scim_token=SCIM_TOKEN), registry=_ExhaustedRegistry())
    stack = ScimRejectedWriteMiddleware(limiter)

    async def with_app(scope: Scope, receive: Receive, send: Send) -> None:
        scope["app"] = app
        await stack(scope, receive, send)

    persisted = AsyncMock(wraps=rejected_writes._persist)
    with patch.object(rejected_writes, "_persist", persisted):
        throttled_client = TestClient(with_app)
        responses = [throttled_client.delete(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS) for _ in range(20)]

    assert [response.status_code for response in responses] == [429] * 20
    assert persisted.await_count == 1
    assert [(row.resource_type, row.resource_key, row.method, row.status_code) for row in database.rows()] == [("Directory", "throttled", "ANY", 429)]
    assert len(database.notifications()) == 1


@pytest.fixture
def recorded_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [1000.0]
    monkeypatch.setattr(rejected_writes.time, "monotonic", lambda: clock[0])
    return clock


def _unlicensed_delete(client: TestClient) -> int:
    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="community"))
    return client.delete(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS).status_code


def test_the_organisation_warning_is_written_again_only_after_the_interval(client: TestClient, database: _Database, recorded_clock: list[float]) -> None:
    counts = []
    for wait in (0.0, rejected_writes.SURFACE_WRITE_INTERVAL_SECONDS - 1, 2.0):
        recorded_clock[0] += wait
        _unlicensed_delete(client)
        counts.append(database.rows()[0].failure_count)

    assert counts == [1, 1, 2]


def test_a_failed_warning_write_does_not_suppress_the_next_one(client: TestClient, database: _Database) -> None:
    with patch.object(rejected_writes, "record_rejected_write", new=AsyncMock(side_effect=RuntimeError("database down"))):
        _unlicensed_delete(client)
    assert not database.rows()

    _unlicensed_delete(client)

    assert [row.resource_key for row in database.rows()] == ["refused"]


def test_a_refusal_arriving_while_the_warning_is_being_written_starts_no_second_write() -> None:
    slot = (ORG_ID, "throttled")
    rejected_writes._surface_in_flight.add(slot)

    assert rejected_writes._surface_write_due(slot) is False


def test_suppressed_refusals_are_still_logged(client: TestClient, database: _Database, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=rejected_writes.__name__):
        for _ in range(3):
            _unlicensed_delete(client)

    assert [record.getMessage() for record in caplog.records if record.name == rejected_writes.__name__] == ["scim.write_rejected"] * 3


def test_a_server_error_on_one_resource_keeps_its_id(client: TestClient, database: _Database) -> None:
    failure = AsyncMock(side_effect=SQLAlchemyError("lock timeout"))

    with patch("farna.api.routes.scim.append_machine_audit_event", new=failure):
        response = client.patch(_GROUP_URL, json=_patch_body({"op": "replace", "path": "displayName", "value": "Locked"}), headers=AUTH_HEADERS)

    assert response.status_code == 503, response.text
    (row,) = database.rows()
    assert (row.resource_type, row.resource_id, row.method, row.status_code) == ("Group", _TEAM_ID, "PATCH", 503)


@pytest.mark.parametrize("status_code", [501, 503])
def test_unavailable_statuses_are_recorded_against_the_resource(status_code: int) -> None:
    write = build_rejected_write("DELETE", f"/scim/v2/Users/{_MEMBER_ID}", b"", status_code, b"")

    assert write is not None
    assert (write.resource_type, write.resource_id, write.status_code) == ("User", _MEMBER_ID, status_code)


def test_the_recorder_wraps_the_scim_rate_limiter() -> None:
    """Starlette lists the outermost middleware first; inside the limiter a 429 would go unrecorded."""
    order = [middleware.cls for middleware in app.user_middleware]

    assert order.index(ScimRejectedWriteMiddleware) < order.index(ScimRateLimitMiddleware)


def test_an_unlicensed_plan_raises_one_organisation_warning(client: TestClient, database: _Database) -> None:
    app.dependency_overrides[get_scim_plan_context] = lambda: DbPlanContext(FeatureFlagRegistry(current_tier="community"))

    responses = [client.delete(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS) for _ in range(3)]

    assert {response.status_code for response in responses} == {402}
    (row,) = database.rows()
    assert (row.resource_type, row.resource_key, row.failure_count) == ("Directory", "refused", 1)


def test_a_notification_failure_does_not_lose_the_warning(client: TestClient, database: _Database, caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(rejected_writes, "create_notification", new=AsyncMock(side_effect=RuntimeError("no notifications"))):
        client.delete(_GROUP_URL.replace(str(_TEAM_ID), str(uuid.uuid4())), headers=AUTH_HEADERS)

    assert len(database.rows()) == 1
    assert any(record.getMessage().startswith("scim.rejected_write.notify_failed") for record in caplog.records)


def test_logs_carry_no_identifiers_from_the_body_and_no_database_error_text(client: TestClient, database: _Database, caplog: pytest.LogCaptureFixture) -> None:
    failure = RuntimeError("INSERT parameters: private@example.com")
    with patch.object(rejected_writes, "record_rejected_write", new=AsyncMock(side_effect=failure)), caplog.at_level(logging.DEBUG, logger=rejected_writes.__name__):
        client.post("/scim/v2/Users", json={"userName": "private@example.com"}, headers=AUTH_HEADERS)

    own = [record for record in caplog.records if record.name == rejected_writes.__name__]
    assert own
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in own)
    assert "private@example.com" not in logged
    assert all(record.exc_info is None for record in own)


def test_the_row_cap_does_not_swallow_the_organisation_warning(database: _Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crud, "MAX_ROWS_PER_ORG", 1)
    database.record(_write("a"))

    database.record(crud.RejectedWrite("Directory", "throttled", None, None, None, None, "ANY", 429, None, "throttled"))

    assert sorted(row.resource_key for row in database.rows()) == ["a", "throttled"]


def test_bulk_acknowledgement_clears_only_the_revisions_shown(client: TestClient, database: _Database) -> None:
    database.record(_write("a"))
    database.record(_write("b"))
    shown = [{"id": str(row.id), "revision": row.revision} for row in database.rows()]
    database.record(_write("b"))

    response = client.post(f"{_ADMIN_URL}/acknowledge", json={"items": shown})

    assert response.status_code == 200, response.text
    assert response.json() == {"acknowledged": 1, "skipped": 1}
    listed = client.get(_ADMIN_URL).json()
    assert (listed["open_count"], listed["acknowledged_count"]) == (1, 1)


def test_bulk_acknowledgement_audits_which_warnings_it_cleared(client: TestClient, database: _Database) -> None:
    database.record(_write("a"))
    database.record(_write("b"))
    first, second = database.rows()
    items = [{"id": str(first.id), "revision": 1}, {"id": str(second.id), "revision": 9}]

    with patch("farna.core.audit_coverage.append_audit_event", new=AsyncMock()) as audit:
        response = client.post(f"{_ADMIN_URL}/acknowledge", json={"items": items})

    assert response.status_code == 200, response.text
    payload = audit.await_args.kwargs["payload_json"]
    assert (payload["acknowledged_ids"], payload["skipped"], payload["outcome"]) == ([str(first.id)], 1, "success")


def test_listing_purges_expired_checked_warnings(client: TestClient, database: _Database) -> None:
    database.record(_write("old"))
    _acknowledge_all(database, at=datetime.now(UTC) - crud.ACKNOWLEDGED_RETENTION - timedelta(days=1))

    listed = client.get(_ADMIN_URL, params={"include_acknowledged": True}).json()

    assert (listed["total"], listed["acknowledged_count"]) == (0, 0)
    assert not database.rows()


def test_a_later_successful_request_does_not_clear_the_warning(client: TestClient, database: _Database) -> None:
    client.patch(_GROUP_URL, json=_remove_unknown_member(), headers=AUTH_HEADERS)

    with patch("farna.api.routes.scim.append_machine_audit_event", new=AsyncMock()):
        response = client.patch(_GROUP_URL, json=_patch_body({"op": "replace", "path": "displayName", "value": "Echo"}), headers=AUTH_HEADERS)

    assert response.status_code == 200, response.text
    (row,) = database.rows()
    assert row.acknowledged_at is None
    assert row.failure_count == 1


def test_a_failed_create_is_identified_without_storing_the_body_or_token(client: TestClient, database: _Database) -> None:
    body = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": "member@example.com",
        "externalId": "ext-9",
        "displayName": "A Member",
        "password": "hunter2-not-stored",
        "active": True,
    }

    response = client.post("/scim/v2/Users", json=body, headers=AUTH_HEADERS)

    assert response.status_code >= 400, response.text
    (row,) = database.rows()
    assert (row.resource_type, row.method, row.resource_id) == ("User", "POST", None)
    assert (row.user_name, row.external_id, row.display_name) == ("member@example.com", "ext-9", "A Member")
    assert row.resource_key == "userName:member@example.com"
    stored = repr({column.name: getattr(row, column.name) for column in ScimRejectedWrite.__table__.columns})
    stored += repr([notification.body for notification in database.notifications()])
    assert "hunter2-not-stored" not in stored
    assert SCIM_TOKEN not in stored


def test_a_malformed_body_is_still_recorded(client: TestClient, database: _Database) -> None:
    response = client.put(f"/scim/v2/Users/{_MEMBER_ID}", content=b"{not json", headers={**AUTH_HEADERS, "content-type": "application/scim+json"})

    assert response.status_code == 400, response.text
    (row,) = database.rows()
    assert (row.resource_type, row.resource_id, row.scim_type) == ("User", _MEMBER_ID, "invalidSyntax")


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}, {"Authorization": f"Basic {SCIM_TOKEN}"}])
def test_unauthenticated_requests_are_not_recorded(client: TestClient, database: _Database, headers: dict[str, str]) -> None:
    response = client.delete(_GROUP_URL, headers=headers)

    assert response.status_code == 401, response.text
    assert not database.rows()


def test_reads_and_successful_writes_are_not_recorded(client: TestClient, database: _Database) -> None:
    missing = client.get(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS)
    with patch("farna.api.routes.scim.append_machine_audit_event", new=AsyncMock()):
        renamed = client.patch(_GROUP_URL, json=_patch_body({"op": "replace", "path": "displayName", "value": "Fine"}), headers=AUTH_HEADERS)

    assert missing.status_code == 404
    assert renamed.status_code == 200, renamed.text
    assert not database.rows()


def test_nothing_is_recorded_while_the_scim_surface_is_off(client: TestClient, database: _Database) -> None:
    app.dependency_overrides[get_settings] = lambda: _settings(scim_enabled=False)

    client.delete(f"/scim/v2/Groups/{uuid.uuid4()}", headers=AUTH_HEADERS)

    assert not database.rows()


def test_a_recording_failure_keeps_the_provider_response_and_logs_the_target(client: TestClient, database: _Database, caplog: pytest.LogCaptureFixture) -> None:
    group_id = uuid.uuid4()
    with patch.object(rejected_writes, "record_rejected_write", new=AsyncMock(side_effect=RuntimeError("database down"))), caplog.at_level(logging.WARNING):
        response = client.delete(f"/scim/v2/Groups/{group_id}", headers=AUTH_HEADERS)

    assert response.status_code == 404, response.text
    assert response.json()["status"] == "404"
    failures = [record.getMessage() for record in caplog.records if record.getMessage().startswith("scim.rejected_write.record_failed")]
    assert len(failures) == 1
    assert str(group_id) in failures[0]


# ── Middleware mechanics ─────────────────────────────────────────────


class _Recorder:
    """A tiny inner ASGI app plus the messages the middleware lets through."""

    def __init__(self, behaviour: Callable[[Receive, Send], Coroutine[Any, Any, None]]) -> None:
        self.behaviour = behaviour
        self.sent: list[Message] = []

    async def app(self, _scope: Scope, receive: Receive, send: Send) -> None:
        await self.behaviour(receive, send)

    def call(self, chunks: list[bytes], *, path: str = "/scim/v2/Users", method: str = "POST") -> None:
        pending = [{"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1} for index, chunk in enumerate(chunks)]
        scope = {"type": "http", "method": method, "path": path, "headers": [], "app": app}

        async def receive() -> Message:
            return pending.pop(0) if pending else {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            self.sent.append(message)

        asyncio.run(ScimRejectedWriteMiddleware(self.app)(scope, receive, send))


async def _drain(receive: Receive) -> bytes:
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body", False):
            return body


@pytest.fixture
def recorded() -> Generator[AsyncMock, None, None]:
    """Authenticate every request and capture what would be recorded."""
    with patch.object(rejected_writes, "_authenticated_org", return_value=ORG_ID), patch.object(rejected_writes, "_record", new=AsyncMock()) as record:
        yield record


def test_a_streamed_error_is_recorded_and_forwarded_intact(recorded: AsyncMock) -> None:
    async def throttled(receive: Receive, send: Send) -> None:
        await _drain(receive)
        await send({"type": "http.response.start", "status": 429, "headers": []})
        await send({"type": "http.response.body", "body": b'{"detail": ', "more_body": True})
        await send({"type": "http.response.body", "body": b'"slow down"}'})

    inner = _Recorder(throttled)
    inner.call([b'{"userName": ', b'"a@example.com"}'])

    assert [message.get("status") or message["body"] for message in inner.sent] == [429, b'{"detail": ', b'"slow down"}']
    assert recorded.await_count == 1
    assert recorded.await_args.args[2:] == (b'{"userName": "a@example.com"}', 429, b'{"detail": "slow down"}', None)


def test_an_unhandled_crash_is_recorded_as_500_and_still_raised(recorded: AsyncMock) -> None:
    async def crash(_receive: Receive, _send: Send) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _Recorder(crash).call([b"{}"])

    assert recorded.await_args.args[3] == 500


def test_a_crash_after_the_response_started_is_not_recorded_twice(recorded: AsyncMock) -> None:
    async def late_crash(_receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("late")

    with pytest.raises(RuntimeError, match="late"):
        _Recorder(late_crash).call([b"{}"])

    assert recorded.await_count == 0


def test_an_oversized_body_reaches_the_app_whole_but_is_not_inspected(recorded: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rejected_writes, "MAX_INSPECTED_BYTES", 16)
    chunks = [b"x" * 16, b"y" * 10, b"z"]
    seen: list[bytes] = []

    async def refuse(receive: Receive, send: Send) -> None:
        seen.append(await _drain(receive))
        await send({"type": "http.response.start", "status": 413, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    _Recorder(refuse).call(chunks)

    assert seen == [b"".join(chunks)]
    assert recorded.await_args.args[2] is None
    assert recorded.await_args.args[5] == b"x" * 16


def test_retries_of_an_oversized_create_share_one_row(client: TestClient, database: _Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rejected_writes, "MAX_INSPECTED_BYTES", 16)
    body = {"displayName": "Too large to inspect"}

    for payload in (body, body, {"displayName": "A different, longer body"}):
        client.post("/scim/v2/Groups", json=payload, headers=AUTH_HEADERS)

    assert sorted(row.failure_count for row in database.rows()) == [1, 2]


def test_a_large_group_body_is_still_identified(client: TestClient, database: _Database) -> None:
    body = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "members": [{"value": str(uuid.uuid4())} for _ in range(3000)],
        "externalId": "big-1",
        "displayName": "Everyone",
    }
    assert len(json.dumps(body)) > 64 * 1024

    response = client.post("/scim/v2/Groups", json=body, headers=AUTH_HEADERS)

    assert response.status_code >= 400, response.text
    (row,) = database.rows()
    assert (row.display_name, row.external_id, row.resource_key) == ("Everyone", "big-1", "externalId:big-1")


def test_different_unidentified_creates_are_never_merged() -> None:
    def key(body: bytes | None) -> str:
        write = build_rejected_write("POST", "/scim/v2/Users", body, 400, b"{}")
        assert write is not None
        return write.resource_key

    first, second = key(b"{broken-1"), key(b"{broken-2")
    retry = key(b"{broken-1")
    assert first != second
    assert retry == first
    # Nothing to compare (too large, or empty): every attempt stays its own row.
    assert len({key(None) for _ in range(3)}) == 3
    assert len({key(b"") for _ in range(3)}) == 3
    assert crud.kind_of(key(None)) == "unidentified"


def test_paths_outside_users_and_groups_pass_straight_through(recorded: AsyncMock) -> None:
    async def not_found(_receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    for method, path in (
        ("POST", "/scim/v2/Bulk"),
        ("POST", "/api/v1/users"),
        ("POST", "/scim/v2/.search"),
        ("POST", "/scim/v2/Users/.search"),
        ("DELETE", "/scim/v2/Users/.search"),
        ("DELETE", "/scim/v2/Users"),
        ("PATCH", "/scim/v2/Groups/abc/members"),
    ):
        _Recorder(not_found).call([b"{}"], path=path, method=method)

    assert recorded.await_count == 0


@pytest.mark.parametrize(
    ("body", "key"),
    [
        (b'{"externalId": "E-1", "displayName": "Ops"}', "externalId:E-1"),
        (b'{"displayName": "Ops"}', "displayName:ops"),
    ],
)
def test_group_create_keys_fall_back_through_the_identifiers(body: bytes, key: str) -> None:
    write = build_rejected_write("POST", "/scim/v2/Groups/", body, 500, b'{"detail": "internal table name"}')

    assert write is not None
    assert write.resource_key == key
    assert write.detail == "Farna Control failed to process the request"


def test_a_non_uuid_id_and_an_empty_error_body_are_stored_safely() -> None:
    write = build_rejected_write("DELETE", "/scim/v2/Users/Not-A-UUID", b"", 404, b"")

    assert write is not None
    assert (write.resource_id, write.resource_key) == (None, "id:not-a-uuid")
    assert write.detail == "The request was rejected"
    assert build_rejected_write("POST", "/scim/v2/Bulk", b"", 404, b"") is None


# ── Bounds ───────────────────────────────────────────────────────────


def _write(key: str) -> crud.RejectedWrite:
    return crud.RejectedWrite("User", key, None, key, None, None, "POST", 409, "uniqueness", "exists")


def _acknowledge_all(database: _Database, *, at: datetime) -> None:
    database.run(lambda session: session.execute(update(ScimRejectedWrite).values(acknowledged_at=at)))


def test_new_targets_beyond_the_cap_fold_into_one_overflow_row(database: _Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crud, "MAX_ROWS_PER_ORG", 2)

    for name in ("a", "b", "c", "d", "a"):
        database.record(_write(name))

    rows = {row.resource_key: row for row in database.rows()}
    assert sorted(rows) == ["a", "b", "overflow"]
    assert (rows["overflow"].failure_count, rows["overflow"].user_name) == (2, None)


def test_the_cap_evicts_an_acknowledged_row_before_overflowing(database: _Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crud, "MAX_ROWS_PER_ORG", 1)
    database.record(_write("a"))
    _acknowledge_all(database, at=datetime.now(UTC))

    database.record(_write("b"))

    assert [row.resource_key for row in database.rows()] == ["b"]


def test_old_acknowledged_rows_are_purged(database: _Database) -> None:
    database.record(_write("old"))
    _acknowledge_all(database, at=datetime.now(UTC) - crud.ACKNOWLEDGED_RETENTION - timedelta(days=1))

    database.record(_write("new"))

    assert [row.resource_key for row in database.rows()] == ["new"]


def test_a_new_failure_reopens_an_acknowledged_warning(database: _Database) -> None:
    database.record(_write("a"))
    database.record(_write("a"))
    _acknowledge_all(database, at=datetime.now(UTC))

    database.record(_write("a"))

    (row,) = database.rows()
    assert (row.acknowledged_at, row.failure_count, row.revision) == (None, 1, 3)


@pytest.mark.parametrize(
    ("key", "kind"),
    [("id:abc", "resource"), ("overflow", "overflow"), ("throttled", "throttled"), ("refused", "refused"), ("unidentified:ab", "unidentified")],
)
def test_each_row_key_says_what_the_row_stands_for(key: str, kind: str) -> None:
    assert crud.kind_of(key) == kind


def test_a_json_body_that_is_not_an_object_names_nothing() -> None:
    write = build_rejected_write("POST", "/scim/v2/Users", b'["not", "an", "object"]', 400, b"{}")

    assert write is not None
    assert crud.kind_of(write.resource_key) == "unidentified"


def test_a_request_that_is_not_a_resource_write_is_never_persisted() -> None:
    with patch.object(rejected_writes, "_persist", new=AsyncMock()) as persist:
        asyncio.run(rejected_writes._record({"method": "POST", "path": "/scim/v2/Bulk"}, ORG_ID, b"{}", 400, b"{}", None))

    assert persist.await_count == 0


def test_writers_are_serialised_per_organisation_on_postgres() -> None:
    class _StopError(Exception):
        """Raised by the first statement, which is the only one of interest."""

    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    session.execute = AsyncMock(side_effect=_StopError)

    with pytest.raises(_StopError):
        asyncio.run(crud.record_rejected_write(session, ORG_ID, _write("a")))

    statement, parameters = session.execute.await_args.args
    assert "pg_advisory_xact_lock" in str(statement)
    assert parameters == {"key": f"scim_rejected_writes:{ORG_ID}"}


def test_acknowledging_takes_the_same_organisation_lock_on_postgres() -> None:
    class _StopError(Exception):
        """Raised by the first statement, which is the only one of interest."""

    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    session.execute = AsyncMock(side_effect=_StopError)

    with pytest.raises(_StopError):
        asyncio.run(crud.acknowledge_rejected_write(session, ORG_ID, uuid.uuid4(), revision=1, account_id=_ADMIN_ID))

    assert session.execute.await_args.args[1] == {"key": f"scim_rejected_writes:{ORG_ID}"}


# ── Admin API ────────────────────────────────────────────────────────


def _group_write(resource_id: uuid.UUID) -> crud.RejectedWrite:
    return crud.RejectedWrite("Group", f"id:{resource_id}", resource_id, None, None, None, "PATCH", 400, "invalidValue", "Invalid member value")


def _user_write() -> crud.RejectedWrite:
    return crud.RejectedWrite("User", f"id:{_MEMBER_ID}", _MEMBER_ID, None, None, None, "DELETE", 409, None, "No active admin")


def test_admin_list_names_the_affected_user_and_group_for_this_org_only(client: TestClient, database: _Database) -> None:
    database.record(_group_write(_TEAM_ID))
    database.record(_user_write())
    database.record(_group_write(uuid.uuid4()), org_id=_OTHER_ORG_ID)

    response = client.get(_ADMIN_URL)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert (payload["total"], payload["open_count"]) == (2, 2)
    assert {item["resource_name"] for item in payload["items"]} == {"Platform", "member@example.com"}


def test_admin_acknowledgement_clears_only_what_was_seen(client: TestClient, database: _Database) -> None:
    database.record(_group_write(_TEAM_ID))
    (row,) = database.rows()
    database.record(_group_write(_TEAM_ID))

    stale = client.post(f"{_ADMIN_URL}/{row.id}/acknowledge", json={"revision": 1})
    fresh = client.post(f"{_ADMIN_URL}/{row.id}/acknowledge", json={"revision": 2})
    repeat = client.post(f"{_ADMIN_URL}/{row.id}/acknowledge", json={"revision": 2})

    assert [stale.status_code, fresh.status_code, repeat.status_code] == [409, 200, 409], fresh.text
    assert fresh.json()["resource_name"] == "Platform"
    assert database.rows()[0].acknowledged_by == _ADMIN_ID
    assert client.get(_ADMIN_URL).json()["open_count"] == 0
    history = client.get(_ADMIN_URL, params={"include_acknowledged": True}).json()
    assert history["total"] == 1


def test_another_orgs_warning_cannot_be_acknowledged(client: TestClient, database: _Database) -> None:
    database.record(_group_write(uuid.uuid4()), org_id=_OTHER_ORG_ID)
    (row,) = database.rows()

    response = client.post(f"{_ADMIN_URL}/{row.id}/acknowledge", json={"revision": 1})

    assert response.status_code == 404, response.text
    assert database.rows()[0].acknowledged_at is None


@pytest.mark.parametrize("role", ["viewer", "runner", "operator"])
def test_non_admins_can_neither_list_nor_acknowledge(client: TestClient, database: _Database, role: str) -> None:
    database.record(_group_write(_TEAM_ID))
    (row,) = database.rows()
    principal = TenantPrincipal(username="member@example.com", organisation_id=ORG_ID, account_id=_MEMBER_ID, org_role=role)
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal

    listed = client.get(_ADMIN_URL)
    acknowledged = client.post(f"{_ADMIN_URL}/{row.id}/acknowledge", json={"revision": 1})

    bulk = client.post(f"{_ADMIN_URL}/acknowledge", json={"items": [{"id": str(row.id), "revision": 1}]})

    assert [listed.status_code, acknowledged.status_code, bulk.status_code] == [403, 403, 403]
    assert database.rows()[0].acknowledged_at is None


def test_stored_values_are_bounded_json_safe_strings() -> None:
    body = json.dumps({"userName": "\u0000" + "a" * 1000, "externalId": 7}).encode()

    write = build_rejected_write("POST", "/scim/v2/Users", body, 400, b"{}")

    assert write is not None
    assert write.user_name == "a" * 320
    assert write.external_id is None
    assert len(write.resource_key) == 300
