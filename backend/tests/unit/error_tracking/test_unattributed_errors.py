from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.api.middleware.catch_all import _ingest_unhandled_error
from farna.api.routes.errors import router as errors_router
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.error_tracking import metrics as metrics_mod
from farna.db.crud.error_tracking import (
    MAX_UNATTRIBUTED_ERROR_AGGREGATES,
    UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS,
    count_unattributed_errors,
    create_error_event,
    list_unattributed_errors,
    record_unattributed_error,
    unattributed_dedupe_key,
    unattributed_route_key,
    unattributed_window_start,
)
from farna.db.models.error_event import (
    ATTRIBUTION_ORGANISATION,
    ATTRIBUTION_UNATTRIBUTED,
    ErrorEvent,
    UnattributedErrorAggregate,
)
from tests.unit.api.plan_stubs import all_features

_ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _request(path: str = "/api/v1/auth/login", method: str = "POST", **state: Any) -> SimpleNamespace:
    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path),
        state=SimpleNamespace(**state),
    )


class _SqliteDb:
    def __init__(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite://")
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False, autobegin=False)

    async def create(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: ErrorEvent.__table__.metadata.create_all(
                    sync_conn,
                    tables=[ErrorEvent.__table__, UnattributedErrorAggregate.__table__],
                )
            )

    async def dispose(self) -> None:
        await self.engine.dispose()


@pytest.fixture(autouse=True)
def _system_database_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.api.routes.errors.system_engine_is_fallback", lambda: False)


@pytest.fixture
async def sqlite_db():
    db = _SqliteDb()
    await db.create()
    try:
        yield db
    finally:
        await db.dispose()


class TestPreAuthPersistence:
    async def test_preauth_500_persists_unattributed_record(self, sqlite_db: _SqliteDb) -> None:
        counter = MagicMock()
        with (
            patch.dict(metrics_mod.__dict__, {"_unattributed_error_total": counter}),
            patch(
                "farna.api.dependencies.get_or_create_system_session_factory",
                return_value=sqlite_db.factory,
            ),
        ):
            await _ingest_unhandled_error(
                _request("/api/v1/auth/login", user_id=None, request_id="req-preauth"),
                RuntimeError("rate limit redis unreachable"),
            )

        async with sqlite_db.factory() as session, session.begin():
            event = await session.scalar(select(ErrorEvent))
            aggregate = await session.scalar(select(UnattributedErrorAggregate))

        assert event is not None
        assert aggregate is not None
        assert event.organisation_id is None
        assert event.attribution == ATTRIBUTION_UNATTRIBUTED
        assert event.message == "Unhandled exception: POST /api/v1/auth/login"
        assert event.context_json is not None
        assert event.context_json["method"] == "POST"
        assert event.context_json["path"] == "/api/v1/auth/login"
        assert event.context_json["request_id"] == "req-preauth"
        assert aggregate.route == "/api/v1/auth/login"
        assert aggregate.status_code == 500
        assert aggregate.error_class == "RuntimeError"
        assert aggregate.occurrence_count == 1
        assert aggregate.event_id == event.id
        counter.add.assert_called_once_with(1, attributes={"outcome": "persisted"})

    async def test_authenticated_error_still_attributes_to_org(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            event = await create_error_event(
                session,
                org_id=_ORG_ID,
                fingerprint="fp-org",
                level="error",
                message="authenticated failure",
                source="backend",
            )
            await session.flush()
            stored = await session.scalar(select(ErrorEvent).where(ErrorEvent.id == event.id))

        assert stored is not None
        assert stored.organisation_id == _ORG_ID
        assert stored.attribution == ATTRIBUTION_ORGANISATION

    async def test_unattributed_event_is_not_on_system_sentinel_org(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom",
            )
        async with sqlite_db.factory() as session, session.begin():
            event = await session.scalar(select(ErrorEvent))
        assert event is not None
        assert event.organisation_id is None


class TestDedupe:
    async def test_same_key_within_window_collapses_with_rising_count(self, sqlite_db: _SqliteDb) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            first = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom",
                now=now,
            )
        async with sqlite_db.factory() as session, session.begin():
            second = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom again",
                now=now + timedelta(seconds=5),
            )
        async with sqlite_db.factory() as session, session.begin():
            third = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom third",
                now=now + timedelta(seconds=10),
            )

        assert second.id == first.id
        assert third.id == first.id
        assert third.occurrence_count == 3
        async with sqlite_db.factory() as session, session.begin():
            aggregate_count = await session.scalar(select(func.count(UnattributedErrorAggregate.id)))
            event_count = await session.scalar(select(func.count(ErrorEvent.id)))
        assert aggregate_count == 1
        assert event_count == 1

    async def test_different_routes_do_not_collapse_together(self, sqlite_db: _SqliteDb) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            login = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="login boom",
                now=now,
            )
        async with sqlite_db.factory() as session, session.begin():
            refresh = await record_unattributed_error(
                session,
                route="/api/v1/auth/refresh",
                status_code=500,
                error_class="RuntimeError",
                message="refresh boom",
                now=now,
            )

        assert refresh.id != login.id
        assert login.occurrence_count == 1
        assert refresh.occurrence_count == 1
        async with sqlite_db.factory() as session, session.begin():
            event_count = await session.scalar(select(func.count(ErrorEvent.id)))
        assert event_count == 2

    async def test_different_error_class_or_status_splits(self, sqlite_db: _SqliteDb) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            first = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom",
                now=now,
            )
        async with sqlite_db.factory() as session, session.begin():
            different_class = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="ValueError",
                message="boom",
                now=now,
            )
        async with sqlite_db.factory() as session, session.begin():
            different_status = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=403,
                error_class="RuntimeError",
                message="boom",
                now=now,
            )

        assert different_class.id != first.id
        assert different_status.id != first.id

    async def test_next_window_resets_count_on_the_same_record(self, sqlite_db: _SqliteDb) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        later = now + timedelta(seconds=UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS)
        async with sqlite_db.factory() as session, session.begin():
            first = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom",
                now=now,
            )
        async with sqlite_db.factory() as session, session.begin():
            second = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="boom",
                now=later,
            )

        assert second is not None
        assert second.id == first.id
        assert second.occurrence_count == 1
        assert second.first_seen == later
        assert second.last_seen == later
        assert unattributed_window_start(now) != unattributed_window_start(later)
        async with sqlite_db.factory() as session, session.begin():
            assert await session.scalar(select(func.count(ErrorEvent.id))) == 1

    def test_ceiling_is_db_enforced_by_unique_dedupe_key(self) -> None:
        unique = next(
            (c for c in UnattributedErrorAggregate.__table__.constraints if c.name == "uq_unattributed_error_aggregates_dedupe_key"),
            None,
        )
        assert unique is not None
        assert [column.name for column in unique.columns] == ["dedupe_key"]
        assert UNATTRIBUTED_ERROR_DEDUPE_WINDOW_SECONDS == 60

    def test_route_key_normalises_uuid_and_long_hex_segments(self) -> None:
        uuid_route = "/api/v1/webhooks/11111111-2222-3333-4444-555555555555/deliver"
        other_uuid_route = "/api/v1/webhooks/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/deliver"
        hex_route = "/api/v1/invites/0123456789abcdef0123456789abcdef"
        other_hex_route = "/api/v1/invites/fedcba9876543210fedcba9876543210"
        assert unattributed_route_key(uuid_route) == unattributed_route_key(other_uuid_route)
        assert unattributed_route_key(hex_route) == unattributed_route_key(other_hex_route)
        assert unattributed_route_key(uuid_route) == "/api/v1/webhooks/{id}/deliver"

    def test_dedupe_key_covers_route_status_and_error_class(self) -> None:
        base = unattributed_dedupe_key("/api/v1/auth/login", 500, "RuntimeError")
        assert base == unattributed_dedupe_key("/api/v1/auth/login", 500, "RuntimeError")
        assert base != unattributed_dedupe_key("/api/v1/auth/refresh", 500, "RuntimeError")
        assert base != unattributed_dedupe_key("/api/v1/auth/login", 503, "RuntimeError")
        assert base != unattributed_dedupe_key("/api/v1/auth/login", 500, "ValueError")
        assert len(base) == 64


class TestIsolation:
    async def test_org_scoped_reads_exclude_unattributed_and_vice_versa(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            await create_error_event(
                session,
                org_id=_ORG_ID,
                fingerprint="org-fp",
                level="error",
                message="tenant failure",
                source="backend",
            )
            await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="pre-auth failure",
            )

        async with sqlite_db.factory() as session, session.begin():
            org_events = (await session.scalars(select(ErrorEvent).where(ErrorEvent.organisation_id == _ORG_ID))).all()
            unattributed = await list_unattributed_errors(session)
            unattributed_count = await count_unattributed_errors(session)

        assert len(org_events) == 1
        assert org_events[0].message == "tenant failure"
        assert len(unattributed) == 1
        assert unattributed[0][1].message == "pre-auth failure"
        assert unattributed_count == 1

    async def test_unattributed_list_route_returns_attribution_and_details(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            aggregate = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="pre-auth failure",
                method="POST",
                context_json={"correlation_id": "corr-123"},
            )
            await session.flush()
            event = await session.scalar(select(ErrorEvent).where(ErrorEvent.id == aggregate.event_id))
            agg_id = aggregate.id
            event_id = event.id if event is not None else None

        assert event_id is not None

        async with sqlite_db.factory() as session, session.begin():
            rows = await list_unattributed_errors(session)
        assert len(rows) == 1
        agg, ev = rows[0]
        assert agg.id == agg_id
        assert ev.id == event_id
        assert ev.organisation_id is None
        assert ev.attribution == ATTRIBUTION_UNATTRIBUTED


def _make_route_app(
    *,
    is_system_admin: bool,
    with_principal: bool = True,
    organisation_id: uuid.UUID | None = _ORG_ID,
    org_role: str | None = "admin",
) -> FastAPI:
    app = FastAPI()
    app.include_router(errors_router)
    if with_principal:

        async def _override_user():
            return AuthenticatedPrincipal(
                username="admin",
                organisation_id=organisation_id,
                account_id=uuid.uuid4(),
                org_role=org_role,
                is_system_admin=is_system_admin,
            )

        from farna.auth.dependencies import get_current_user

        app.dependency_overrides[get_current_user] = _override_user

    async def _override_system_db():
        session = MagicMock()
        cm = AsyncMock()
        cm.__aenter__.return_value = session
        cm.__aexit__.return_value = None
        session.begin.return_value = cm
        yield session

    from farna.api.dependencies import get_db_session, get_plan_context, get_system_db_session

    app.dependency_overrides[get_db_session] = _override_system_db
    app.dependency_overrides[get_system_db_session] = _override_system_db
    app.dependency_overrides[get_plan_context] = lambda: all_features()
    return app


def _make_aggregate(**kw: Any) -> MagicMock:
    agg = MagicMock()
    agg.id = kw.get("id", uuid.UUID("00000000-0000-0000-0000-000000000010"))
    agg.route = kw.get("route", "/api/v1/auth/login")
    agg.status_code = kw.get("status_code", 500)
    agg.error_class = kw.get("error_class", "RuntimeError")
    agg.occurrence_count = kw.get("occurrence_count", 3)
    agg.first_seen = kw.get("first_seen", datetime.now(UTC))
    agg.last_seen = kw.get("last_seen", datetime.now(UTC))
    agg.created_at = kw.get("created_at", datetime.now(UTC))
    return agg


def _make_unattributed_event(**kw: Any) -> MagicMock:
    ev = MagicMock()
    ev.id = kw.get("id", uuid.UUID("00000000-0000-0000-0000-000000000020"))
    ev.attribution = kw.get("attribution", ATTRIBUTION_UNATTRIBUTED)
    ev.level = kw.get("level", "error")
    ev.message = kw.get("message", "Unhandled exception: POST /api/v1/auth/login")
    ev.stacktrace = kw.get("stacktrace", "Traceback...")
    ev.context_json = kw.get("context_json", {"correlation_id": "corr-1", "method": "POST"})
    ev.source = kw.get("source", "backend")
    ev.environment = kw.get("environment", "production")
    ev.version = kw.get("version", "1.0.0")
    ev.created_at = kw.get("created_at", datetime.now(UTC))
    return ev


class TestUnattributedRoutes:
    def test_default_instance_list_response_is_unchanged(self) -> None:
        expected = {
            "items": [
                {
                    "id": "group-1",
                    "fingerprint": "fp-1",
                    "status": "new",
                    "level_peak": "error",
                    "count": 2,
                    "first_seen": "2026-01-01T00:00:00+00:00",
                    "last_seen": "2026-01-02T00:00:00+00:00",
                    "sample_message": "boom",
                }
            ],
            "total": 1,
            "limit": 20,
            "offset": 0,
        }
        with (
            patch("farna.api.routes.errors._list_error_groups_body", AsyncMock(return_value=expected)) as body,
            TestClient(_make_route_app(is_system_admin=True)) as client,
        ):
            default_resp = client.get("/api/v1/errors/instance")
            explicit_resp = client.get("/api/v1/errors/instance?scope=organisation")
            invalid_resp = client.get("/api/v1/errors/instance?scope=unknown")

        assert default_resp.status_code == 200
        assert default_resp.json() == expected
        assert explicit_resp.status_code == 200
        assert explicit_resp.json() == expected
        assert invalid_resp.status_code == 422
        assert body.await_count == 2

    def test_tenant_principal_is_refused(self) -> None:
        with (
            patch("farna.api.routes.errors.list_unattributed_errors", AsyncMock()) as lm,
            patch("farna.api.routes.errors.count_unattributed_errors", AsyncMock()) as cm,
            patch("farna.api.routes.errors.get_unattributed_error", AsyncMock()) as gm,
            TestClient(_make_route_app(is_system_admin=False)) as client,
        ):
            list_resp = client.get("/api/v1/errors/instance?scope=unattributed")
            detail_resp = client.get("/api/v1/errors/instance/00000000-0000-0000-0000-000000000010?scope=unattributed")

        assert list_resp.status_code == 403
        assert detail_resp.status_code == 403
        assert "errors.resolve_instance" in list_resp.json()["detail"]
        lm.assert_not_awaited()
        cm.assert_not_awaited()
        gm.assert_not_awaited()

    def test_unauthenticated_caller_is_refused(self) -> None:
        with (
            patch("farna.api.routes.errors.list_unattributed_errors", AsyncMock()) as lm,
            TestClient(_make_route_app(is_system_admin=False, with_principal=False)) as client,
        ):
            resp = client.get("/api/v1/errors/instance?scope=unattributed")

        assert resp.status_code == 401
        lm.assert_not_awaited()

    def test_orgless_system_admin_jwt_is_admitted(self) -> None:
        agg = _make_aggregate()
        ev = _make_unattributed_event()
        with (
            patch("farna.api.routes.errors.list_unattributed_errors", AsyncMock(return_value=[(agg, ev)])),
            patch("farna.api.routes.errors.count_unattributed_errors", AsyncMock(return_value=1)),
            TestClient(
                _make_route_app(
                    is_system_admin=True,
                    organisation_id=None,
                    org_role=None,
                )
            ) as client,
        ):
            resp = client.get("/api/v1/errors/instance?scope=unattributed")

        assert resp.status_code == 200
        assert resp.json()["total"] == 1

    def test_api_key_cannot_read_unattributed_errors(self) -> None:
        with (
            patch("farna.api.routes.errors.list_unattributed_errors", AsyncMock()) as lm,
            TestClient(_make_route_app(is_system_admin=False, with_principal=False)) as client,
        ):
            resp = client.get(
                "/api/v1/errors/instance?scope=unattributed",
                headers={"Authorization": "Bearer mk_12345678_" + "x" * 32},
            )

        assert resp.status_code == 401
        lm.assert_not_awaited()

    def test_system_admin_reads_attribution_route_status_and_correlation(self) -> None:
        agg = _make_aggregate()
        ev = _make_unattributed_event()
        with (
            patch("farna.api.routes.errors.list_unattributed_errors", AsyncMock(return_value=[(agg, ev)])),
            patch("farna.api.routes.errors.count_unattributed_errors", AsyncMock(return_value=1)),
            TestClient(_make_route_app(is_system_admin=True)) as client,
        ):
            resp = client.get("/api/v1/errors/instance?scope=unattributed")

        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["attribution"] == "unattributed"
        assert item["route"] == "/api/v1/auth/login"
        assert item["status_code"] == 500
        assert item["error_class"] == "RuntimeError"
        assert item["correlation_id"] == "corr-1"
        assert item["method"] == "POST"
        assert item["occurrence_count"] == 3

    def test_system_admin_reads_refuse_when_system_database_is_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("farna.api.routes.errors.system_engine_is_fallback", lambda: True)
        with TestClient(_make_route_app(is_system_admin=True)) as client:
            list_resp = client.get("/api/v1/errors/instance?scope=unattributed")
            detail_resp = client.get("/api/v1/errors/instance/00000000-0000-0000-0000-000000000010?scope=unattributed")

        assert list_resp.status_code == 503
        assert detail_resp.status_code == 503

    def test_system_admin_detail_reads_and_missing_is_404(self) -> None:
        agg = _make_aggregate()
        ev = _make_unattributed_event()
        with (
            patch("farna.api.routes.errors.get_unattributed_error", AsyncMock(return_value=(agg, ev))),
            TestClient(_make_route_app(is_system_admin=True)) as client,
        ):
            resp = client.get(f"/api/v1/errors/instance/{agg.id}?scope=unattributed")
        assert resp.status_code == 200
        assert resp.json()["attribution"] == "unattributed"

        with (
            patch("farna.api.routes.errors.get_unattributed_error", AsyncMock(return_value=None)),
            TestClient(_make_route_app(is_system_admin=True)) as client,
        ):
            missing = client.get("/api/v1/errors/instance/00000000-0000-0000-0000-000000000099?scope=unattributed")
        assert missing.status_code == 404


class TestUnattributedMetric:
    def test_outcome_vocabulary_is_closed(self) -> None:
        with pytest.raises(ValueError, match="Unknown unattributed error outcome"):
            metrics_mod.record_unattributed_error_outcome("maybe")


class TestUnattributedReads:
    async def test_list_and_count_apply_route_and_error_class_filters(self, sqlite_db: _SqliteDb) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="login",
                now=now,
            )
            await record_unattributed_error(
                session,
                route="/api/v1/auth/refresh",
                status_code=500,
                error_class="ValueError",
                message="refresh",
                now=now,
            )

        async with sqlite_db.factory() as session, session.begin():
            by_route = await list_unattributed_errors(session, route="/api/v1/auth/login")
            by_class = await list_unattributed_errors(session, error_class="ValueError")
            count_by_route = await count_unattributed_errors(session, route="/api/v1/auth/login")
            count_by_class = await count_unattributed_errors(session, error_class="ValueError")

        assert [event.message for _aggregate, event in by_route] == ["login"]
        assert [event.message for _aggregate, event in by_class] == ["refresh"]
        assert count_by_route == 1
        assert count_by_class == 1

    async def test_dynamic_route_is_stored_normalised_and_filtered(self, sqlite_db: _SqliteDb) -> None:
        raw_route = "/api/v1/pipelines/123e4567-e89b-12d3-a456-426614174000"
        async with sqlite_db.factory() as session, session.begin():
            await record_unattributed_error(
                session,
                route=raw_route,
                status_code=404,
                error_class="HTTPException",
                message="missing pipeline",
            )

        async with sqlite_db.factory() as session, session.begin():
            rows = await list_unattributed_errors(session, route=raw_route)
            count = await count_unattributed_errors(session, route=raw_route)

        assert len(rows) == 1
        assert rows[0][0].route == "/api/v1/pipelines/{id}"
        assert count == 1

    async def test_get_unattributed_error_returns_row_and_none(self, sqlite_db: _SqliteDb) -> None:
        from farna.db.crud.error_tracking import get_unattributed_error

        async with sqlite_db.factory() as session, session.begin():
            aggregate = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="login",
            )
            aggregate_id = aggregate.id

        async with sqlite_db.factory() as session, session.begin():
            found = await get_unattributed_error(session, aggregate_id=aggregate_id)
            missing = await get_unattributed_error(session, aggregate_id=uuid.uuid4())

        assert found is not None
        assert found[0].id == aggregate_id
        assert missing is None

    async def test_record_raises_when_claim_vanishes_before_reload(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            with patch.object(session, "scalar", AsyncMock(return_value=None)), pytest.raises(RuntimeError, match="aggregate row missing after upsert"):
                await record_unattributed_error(
                    session,
                    route="/api/v1/auth/login",
                    status_code=500,
                    error_class="RuntimeError",
                    message="login",
                )


class TestUnattributedHelpers:
    def test_format_exception_handles_none(self) -> None:
        from farna.api.middleware.catch_all import _format_exception

        assert _format_exception(None) is None

    def test_serialize_unattributed_error_defaults_when_event_is_missing(self) -> None:
        from farna.api.routes.errors import _serialize_unattributed_error

        aggregate = _make_aggregate()
        payload = _serialize_unattributed_error(aggregate, None)

        assert payload["event_id"] is None
        assert payload["attribution"] == "unattributed"
        assert payload["level"] == "error"
        assert not payload["message"]
        assert payload["created_at"] == aggregate.created_at.isoformat()

    def test_iso_formats_none_datetime_and_plain_value(self) -> None:
        from farna.api.routes.errors import _iso

        moment = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        assert not _iso(None)
        assert _iso(moment) == moment.isoformat()
        assert _iso("already-text") == "already-text"

    def test_metric_helpers_cover_initialised_missing_meter_and_failure(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        handle = MagicMock()
        with patch.dict(metrics_mod.__dict__, {"_unattributed_error_total": handle}):
            metrics_mod._init_unattributed_error_counter()
            metrics_mod.record_unattributed_error_outcome("persisted")
        handle.add.assert_called_once_with(1, attributes={"outcome": "persisted"})

        with (
            patch.dict(metrics_mod.__dict__, {"_unattributed_error_total": None}),
            patch.object(metrics_mod, "_get_meter", return_value=None),
        ):
            metrics_mod.record_unattributed_error_outcome("discarded")

        broken_meter = MagicMock()
        broken_meter.create_counter.side_effect = RuntimeError("meter down")
        with (
            patch.dict(metrics_mod.__dict__, {"_unattributed_error_total": None}),
            patch.object(metrics_mod, "_get_meter", return_value=broken_meter),
            caplog.at_level("WARNING", logger="farna.core.error_tracking.metrics"),
        ):
            metrics_mod.record_unattributed_error_outcome("discarded")
        assert any("unattributed_error_counter_failed" in record.getMessage() for record in caplog.records)


class TestBoundedCapacity:
    async def test_aggregate_cap_evicts_oldest_when_over_cap(
        self,
        sqlite_db: _SqliteDb,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from farna.db.crud import error_tracking as crud_mod

        monkeypatch.setattr(crud_mod, "MAX_UNATTRIBUTED_ERROR_AGGREGATES", 2)
        base = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            first = await record_unattributed_error(session, route="/a", status_code=500, error_class="RuntimeError", message="a", now=base)
            second = await record_unattributed_error(session, route="/b", status_code=500, error_class="RuntimeError", message="b", now=base + timedelta(seconds=1))
            third = await record_unattributed_error(session, route="/c", status_code=500, error_class="RuntimeError", message="c", now=base + timedelta(seconds=2))

        assert first is not None
        assert second is not None
        assert third is not None
        async with sqlite_db.factory() as session, session.begin():
            aggregate_count = await session.scalar(select(func.count(UnattributedErrorAggregate.id)))
            first_row = await session.get(UnattributedErrorAggregate, first.id)
            second_row = await session.get(UnattributedErrorAggregate, second.id)
            third_row = await session.get(UnattributedErrorAggregate, third.id)
        assert aggregate_count == 2
        assert first_row is None
        assert second_row is not None
        assert third_row is not None
        assert MAX_UNATTRIBUTED_ERROR_AGGREGATES > 0

    async def test_aggregate_cap_boundary_one_under_and_exactly_at_cap(
        self,
        sqlite_db: _SqliteDb,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from farna.db.crud import error_tracking as crud_mod

        monkeypatch.setattr(crud_mod, "MAX_UNATTRIBUTED_ERROR_AGGREGATES", 2)
        base = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            first = await record_unattributed_error(session, route="/a", status_code=500, error_class="RuntimeError", message="a", now=base)
        assert first is not None
        async with sqlite_db.factory() as session, session.begin():
            assert await session.scalar(select(func.count(UnattributedErrorAggregate.id))) == 1
            second = await record_unattributed_error(session, route="/b", status_code=500, error_class="RuntimeError", message="b", now=base + timedelta(seconds=1))
        assert second is not None
        async with sqlite_db.factory() as session, session.begin():
            assert await session.scalar(select(func.count(UnattributedErrorAggregate.id))) == 2

    async def test_aggregate_cap_evicts_orphan_before_live_row(
        self,
        sqlite_db: _SqliteDb,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from farna.db.crud import error_tracking as crud_mod

        monkeypatch.setattr(crud_mod, "MAX_UNATTRIBUTED_ERROR_AGGREGATES", 2)
        base = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            live = await record_unattributed_error(session, route="/live", status_code=500, error_class="RuntimeError", message="live", now=base)
            orphan = UnattributedErrorAggregate(
                id=uuid.uuid4(),
                dedupe_key="orphan-key",
                route="/orphan",
                status_code=500,
                error_class="RuntimeError",
                window_start=base,
                occurrence_count=1,
                first_seen=base,
                last_seen=base,
                updated_at=base + timedelta(seconds=10),
                created_at=base,
            )
            session.add(orphan)
            await session.flush()
            orphan_id = orphan.id
            live_id = live.id
            third = await record_unattributed_error(session, route="/third", status_code=500, error_class="RuntimeError", message="third", now=base + timedelta(seconds=1))
        assert third is not None
        async with sqlite_db.factory() as session, session.begin():
            assert await session.get(UnattributedErrorAggregate, orphan_id) is None
            assert await session.get(UnattributedErrorAggregate, live_id) is not None
            assert await session.get(UnattributedErrorAggregate, third.id) is not None

    def test_dialect_insert_selects_postgres_and_sqlite_paths(self) -> None:
        from farna.db.crud.error_tracking import _dialect_insert

        postgres_session = MagicMock()
        postgres_session.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        sqlite_session = MagicMock()
        sqlite_session.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        postgres_statement = _dialect_insert(postgres_session, UnattributedErrorAggregate)
        sqlite_statement = _dialect_insert(sqlite_session, UnattributedErrorAggregate)

        assert type(postgres_statement).__module__ == "sqlalchemy.dialects.postgresql.dml"
        assert type(sqlite_statement).__module__ == "sqlalchemy.dialects.sqlite.dml"

    async def test_unattributed_timestamps_convert_to_utc_and_stay_monotonic(self, sqlite_db: _SqliteDb) -> None:
        from farna.db.crud.error_tracking import _as_utc

        offset_value = datetime(2026, 12, 30, 14, 0, 30, tzinfo=timezone(timedelta(hours=2)))
        assert _as_utc(offset_value) == datetime(2026, 12, 30, 12, 0, 30, tzinfo=UTC)

        first = datetime(2026, 12, 30, 12, 0, 30, tzinfo=UTC)
        earlier = datetime(2026, 12, 30, 12, 0, 10, tzinfo=UTC)
        previous_window = datetime(2026, 12, 30, 11, 59, 50, tzinfo=UTC)
        async with sqlite_db.factory() as session, session.begin():
            aggregate = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="first",
                now=first,
            )
            assert aggregate is not None
            aggregate_id = aggregate.id
            await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="second",
                now=earlier,
            )
            await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="third",
                now=previous_window,
            )

        async with sqlite_db.factory() as session, session.begin():
            stored = await session.get(UnattributedErrorAggregate, aggregate_id)
        assert stored is not None
        assert stored.occurrence_count == 3
        assert _as_utc(stored.window_start) == datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        assert _as_utc(stored.first_seen) == first
        assert _as_utc(stored.last_seen) == first

    async def test_conflict_without_existing_row_fails_closed(self) -> None:
        session = MagicMock()
        session.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
        claim_result = MagicMock()
        claim_result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=claim_result)
        session.scalar = AsyncMock(return_value=None)
        with pytest.raises(RuntimeError, match="aggregate row missing after upsert"):
            await record_unattributed_error(
                session,
                route="/a",
                status_code=500,
                error_class="RuntimeError",
                message="a",
            )

    async def test_postgres_writes_take_advisory_transaction_lock(self) -> None:
        from farna.db.crud import error_tracking as crud_mod

        first_key = unattributed_dedupe_key("/api/v1/auth/login", 500, "RuntimeError")
        second_key = unattributed_dedupe_key("/api/v1/auth/refresh", 500, "RuntimeError")
        assert crud_mod.unattributed_write_lock_key(first_key) != crud_mod.unattributed_write_lock_key(second_key)

        session = MagicMock()
        session.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        session.execute = AsyncMock()
        await crud_mod._lock_unattributed_writes(session, first_key)
        session.execute.assert_awaited_once()
        assert "pg_advisory_xact_lock" in str(session.execute.await_args.args[0])
        assert session.execute.await_args.args[1]["key"] == crud_mod.unattributed_write_lock_key(first_key)

    def test_suppression_map_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import logging_config as logging_mod

        monkeypatch.setattr(logging_mod, "MAX_UNATTRIBUTED_SUPPRESSION_ENTRIES", 2)
        logging_mod._unattributed_last_persisted.clear()
        assert not logging_mod._suppress_unattributed("a")
        assert not logging_mod._suppress_unattributed("b")
        assert not logging_mod._suppress_unattributed("c")
        assert len(logging_mod._unattributed_last_persisted) == 2

    async def test_identical_failure_burst_is_suppressed_before_database_write(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core import logging_config as logging_mod

        factory_cm = MagicMock()
        session = MagicMock()
        begin_cm = MagicMock()
        begin_cm.__aenter__ = AsyncMock(return_value=None)
        begin_cm.__aexit__ = AsyncMock(return_value=False)
        session.begin = MagicMock(return_value=begin_cm)
        factory_cm.__aenter__ = AsyncMock(return_value=session)
        factory_cm.__aexit__ = AsyncMock(return_value=False)
        factory = MagicMock(return_value=factory_cm)
        record = AsyncMock(return_value=object())
        outcomes: list[str] = []
        monkeypatch.setattr("farna.api.dependencies.get_or_create_system_session_factory", MagicMock(return_value=factory))
        monkeypatch.setattr("farna.db.crud.error_tracking.record_unattributed_error", record)
        monkeypatch.setattr("farna.core.error_tracking.metrics.record_unattributed_error_outcome", outcomes.append)

        for _ in range(25):
            await logging_mod.persist_unattributed_error(
                logger=logging.getLogger("test.unattributed.burst"),
                metric_event="test.metric",
                failure_event="test.failure",
                outer_failure_event="test.outer",
                capacity_event="test.capacity",
                route="/api/v1/auth/login",
                status_code=500,
                error_class="RuntimeError",
                message="login failed",
            )

        assert record.await_count == 1
        assert outcomes.count("persisted") == 1
        assert outcomes.count("suppressed") == 24


class TestRealRouteRoundTrip:
    async def test_list_and_detail_read_real_sqlite_rows_through_routes(self, sqlite_db: _SqliteDb) -> None:
        async with sqlite_db.factory() as session, session.begin():
            aggregate = await record_unattributed_error(
                session,
                route="/api/v1/auth/login",
                status_code=503,
                error_class="RuntimeError",
                message="pre-auth failure",
                method="POST",
                context_json={"correlation_id": "corr-real"},
            )
            assert aggregate is not None
            aggregate_id = aggregate.id

        app = FastAPI()
        app.include_router(errors_router)

        async def _override_user():
            return AuthenticatedPrincipal(
                username="admin",
                organisation_id=_ORG_ID,
                account_id=uuid.uuid4(),
                org_role="admin",
                is_system_admin=True,
            )

        async def _override_system_db():
            async with sqlite_db.factory() as session:
                yield session

        from farna.api.dependencies import get_db_session, get_plan_context, get_system_db_session
        from farna.auth.dependencies import get_current_user

        app.dependency_overrides[get_current_user] = _override_user
        app.dependency_overrides[get_db_session] = _override_system_db
        app.dependency_overrides[get_system_db_session] = _override_system_db
        app.dependency_overrides[get_plan_context] = lambda: all_features()

        with TestClient(app) as client:
            list_resp = client.get("/api/v1/errors/instance?scope=unattributed")
            detail_resp = client.get(f"/api/v1/errors/instance/{aggregate_id}?scope=unattributed")

        assert list_resp.status_code == 200
        data = list_resp.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["attribution"] == "unattributed"
        assert item["route"] == "/api/v1/auth/login"
        assert item["status_code"] == 503
        assert item["error_class"] == "RuntimeError"
        assert item["correlation_id"] == "corr-real"
        assert detail_resp.status_code == 200
        assert detail_resp.json()["id"] == str(aggregate_id)


class TestSanitization:
    async def test_unattributed_ingest_sanitizes_long_message_and_control_chars(self, sqlite_db: _SqliteDb) -> None:
        with (
            patch(
                "farna.api.dependencies.get_or_create_system_session_factory",
                return_value=sqlite_db.factory,
            ),
            patch.object(metrics_mod, "record_unattributed_error_outcome", return_value=None),
        ):
            await _ingest_unhandled_error(_request("/api/v1/auth/login"), RuntimeError("bad\x00" + "y" * 6000))

        async with sqlite_db.factory() as session, session.begin():
            event = await session.scalar(select(ErrorEvent))
        assert event is not None
        assert "\x00" not in event.message
        assert event.stacktrace is not None
        assert "\x00" not in event.stacktrace
        assert len(event.message) <= 5000
        assert len(event.stacktrace) <= 5000


@pytest.fixture(autouse=True)
def _reset_unattributed_suppression() -> None:
    from farna.core import logging_config

    logging_config._unattributed_last_persisted.clear()
