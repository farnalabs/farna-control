"""FAR-3009: an oversized ``offset`` on the error read routes is a 422, not a 503.

The authenticated RC fuzz recorded exactly one 5xx on ``v0.3.335-rc1``::

    503  GET /api/v1/errors/{error_id}/events  (credential presented) x1
         ?offset=334604957049053642752

``offset`` is caller-controlled and is bound straight into the SQL ``OFFSET``.
Reproduced against a real Postgres 16: asyncpg rejects a value above the int64
range with SQLSTATE ``22000`` ("invalid input for query argument ... value out of
int64 range"), which SQLAlchemy raises as ``DBAPIError``. ``DBAPIError`` is a
``SQLAlchemyError``, so the route-local ``except SQLAlchemyError`` arm in
``list_error_events`` caught it and answered 503 "Error tracking is temporarily
unavailable" - an outage-shaped reply to a request that can never succeed.

The fix bounds ``offset`` at the request boundary (``le=MAX_PAGE``, the ceiling
the FAR-2860 pagination guard already uses) on every error-list route, and the
same boundary is extended to the other list surfaces the next fuzz leg reached:
the error-notification-rule list, admin global search, the analytics export and
the admin run-retention candidate list. An out-of-range value is now a typed 422
produced before the endpoint runs, so the database is never reached. These tests
pin the fuzz's exact value on every route and assert the DB layer is not called.
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from farna.api.dependencies import get_db_session, get_plan_context
from farna.api.pagination_params import MAX_PAGE
from farna.api.routes.admin import router as admin_router
from farna.api.routes.admin_run_retention import router as run_retention_router
from farna.api.routes.analytics import router as analytics_router
from farna.api.routes.error_notification_rules import router as rules_router
from farna.api.routes.errors import router as errors_router
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.settings import get_settings
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.api.plan_stubs import all_features
from tests.unit.error_tracking._factories import make_group

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_GROUP_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")

#: The exact value the authenticated RC fuzz sent. It is above int64 max, so
#: asyncpg rejects the OFFSET bind (SQLSTATE 22000) before Postgres sees it.
_FUZZ_HUGE_OFFSET = 334604957049053642752


class _DriverError(Exception):
    """Minimal asyncpg-shaped driver error carrying a SQLSTATE.

    ``sqlalchemy.exc.DBAPIError`` extracts ``sqlstate`` / ``pgcode`` from its
    ``orig``; ``farna.db.sqlstates.sqlstate_of`` reads them back. This mirrors
    the real ``asyncpg`` error without importing the driver's exception tree.
    """

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.pgcode = sqlstate


def _int64_overflow_error() -> DBAPIError:
    """The real exception shape observed from Postgres 16 for an oversized OFFSET."""
    return DBAPIError(
        "SELECT error_events ... OFFSET $1",
        {"param_1": _FUZZ_HUGE_OFFSET},
        _DriverError(
            f"invalid input for query argument $1: {_FUZZ_HUGE_OFFSET} (value out of int64 range)",
            "22000",
        ),
    )


def _mock_session() -> Any:
    session = MagicMock()
    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None
    session.begin.return_value = cm
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = None
    exec_result.scalar.return_value = 0
    exec_result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=exec_result)
    return session


def _make_app(*, is_system_admin: bool = False) -> FastAPI:
    app = FastAPI()
    app.include_router(errors_router)

    async def _override_user() -> AuthenticatedPrincipal:
        return AuthenticatedPrincipal(
            username="far-3009",
            organisation_id=_ORG_ID,
            account_id=uuid.uuid4(),
            org_role="admin",
            is_system_admin=is_system_admin,
        )

    from farna.api.dependencies import get_db_session, get_plan_context
    from farna.auth.dependencies import get_current_user

    async def _override_db() -> Any:
        return _mock_session()

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_plan_context] = lambda: all_features()
    return app


@pytest.fixture
def tenant_client() -> Generator[TestClient, None, None]:
    with TestClient(_make_app()) as client:
        yield client


@pytest.fixture
def system_client() -> Generator[TestClient, None, None]:
    with TestClient(_make_app(is_system_admin=True)) as client:
        yield client


# ── the observed finding: the DB exception must be refused at the boundary ──


def test_error_events_huge_offset_is_422_not_503(tenant_client: TestClient) -> None:
    """The fuzz's exact value is refused before the endpoint body runs.

    ``get_error_events_by_group`` is wired to raise the real Postgres
    int64-overflow exception. Before the fix the endpoint ran and this raised
    through the route-local ``SQLAlchemyError`` arm as a 503; with the boundary
    bound FastAPI answers 422 and the CRUD function is never awaited.
    """
    events = AsyncMock(side_effect=_int64_overflow_error())
    with (
        patch("farna.api.routes.errors.set_rls_org", AsyncMock()),
        patch("farna.api.routes.errors.get_error_group", AsyncMock(return_value=make_group())),
        patch("farna.api.routes.errors.get_error_events_by_group", events),
        patch("farna.api.routes.errors.count_error_events_by_group", AsyncMock(return_value=0)),
    ):
        resp = tenant_client.get(f"/api/v1/errors/{_GROUP_ID}/events?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert events.await_count == 0, "an out-of-range offset must be refused before any query runs"


def test_error_events_offset_at_the_bound_is_accepted(tenant_client: TestClient) -> None:
    """The bound is inclusive: MAX_PAGE is still a valid request."""
    with (
        patch("farna.api.routes.errors.set_rls_org", AsyncMock()),
        patch("farna.api.routes.errors.get_error_group", AsyncMock(return_value=make_group())),
        patch("farna.api.routes.errors.get_error_events_by_group", AsyncMock(return_value=[])),
        patch("farna.api.routes.errors.count_error_events_by_group", AsyncMock(return_value=0)),
    ):
        resp = tenant_client.get(f"/api/v1/errors/{_GROUP_ID}/events?offset={MAX_PAGE}")

    assert resp.status_code == 200, resp.text


# ── every error-list route carries the same bound ──────────────────────────


def test_error_list_huge_offset_is_422(tenant_client: TestClient) -> None:
    groups = AsyncMock(return_value=[])
    with (
        patch("farna.api.routes.errors.set_rls_org", AsyncMock()),
        patch("farna.api.routes.errors.get_error_groups", groups),
        patch("farna.api.routes.errors.count_error_groups", AsyncMock(return_value=0)),
    ):
        resp = tenant_client.get(f"/api/v1/errors?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert groups.await_count == 0, "an out-of-range offset must be refused before any query runs"


def test_instance_error_list_huge_offset_is_422(system_client: TestClient) -> None:
    groups = AsyncMock(return_value=[])
    with (
        patch("farna.api.routes.errors.set_rls_org", AsyncMock()),
        patch("farna.api.routes.errors.get_error_groups", groups),
        patch("farna.api.routes.errors.count_error_groups", AsyncMock(return_value=0)),
    ):
        resp = system_client.get(f"/api/v1/errors/instance?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert groups.await_count == 0, "an out-of-range offset must be refused before any query runs"


def test_instance_error_events_huge_offset_is_422(system_client: TestClient) -> None:
    events = AsyncMock(side_effect=_int64_overflow_error())
    with (
        patch("farna.api.routes.errors.set_rls_org", AsyncMock()),
        patch("farna.api.routes.errors.get_error_group", AsyncMock(return_value=make_group())),
        patch("farna.api.routes.errors.get_error_events_by_group", events),
        patch("farna.api.routes.errors.count_error_events_by_group", AsyncMock(return_value=0)),
    ):
        resp = system_client.get(f"/api/v1/errors/instance/{_GROUP_ID}/events?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert events.await_count == 0, "an out-of-range offset must be refused before any query runs"


# ── the sweep: every remaining caller-controlled ``offset`` in a list route ──
#
# The same unbounded-offset shape reached four more list surfaces. These tests
# pin the boundary on each: an offset above int64 is refused as a typed 422
# before the route body (and therefore before any SQL OFFSET bind), and the
# inclusive MAX_PAGE value is still accepted. This closes the sweep - every
# caller-controlled ``offset`` bound into a SQL ``OFFSET`` is now declared with
# ``Query(ge=0, le=MAX_PAGE)``.

_TENANT_PRINCIPAL = TenantPrincipal(
    username="far-3009",
    organisation_id=_ORG_ID,
    account_id=uuid.uuid4(),
    org_role="admin",
)


def _permissive_session() -> Any:
    """A contract-correct session double where every read returns an empty row."""
    return configure_mock_session(AsyncMock(), allow_empty_execute=True)


def _make_sweep_app(session: Any) -> FastAPI:
    """One app carrying the error, notification-rule, admin and analytics routers."""
    app = FastAPI()
    # Mirror ``farna.api.main``: the static notification-rule prefix is
    # registered before the errors router's ``/{error_id}`` routes.
    app.include_router(rules_router)
    app.include_router(errors_router)
    app.include_router(admin_router)
    app.include_router(analytics_router)

    async def _override_user() -> AuthenticatedPrincipal:
        return AuthenticatedPrincipal(
            username="far-3009",
            organisation_id=_ORG_ID,
            account_id=_TENANT_PRINCIPAL.account_id,
            org_role="admin",
        )

    async def _override_tenant() -> TenantPrincipal:
        return _TENANT_PRINCIPAL

    async def _override_db() -> Any:
        return session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_current_tenant_user] = _override_tenant
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_plan_context] = lambda: all_features()
    app.dependency_overrides[get_settings] = lambda: MagicMock()
    return app


def test_notification_rules_huge_offset_is_422() -> None:
    """``GET /errors/notification-rules`` refuses an int64-overflowing offset.

    The session's query raises the real Postgres int64-overflow shape, so
    without the boundary the route-local ``SQLAlchemyError`` arm would answer
    503 (exactly the sweep finding); with it, FastAPI answers 422 before the
    route body runs.
    """
    session = _permissive_session()
    session.execute = AsyncMock(side_effect=_int64_overflow_error())
    set_rls = AsyncMock()
    with (
        TestClient(_make_sweep_app(session)) as client,
        patch("farna.api.routes.error_notification_rules.set_rls_org", set_rls),
    ):
        resp = client.get(f"/api/v1/errors/notification-rules?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert set_rls.await_count == 0, "an out-of-range offset must be refused before the route body runs"


def test_notification_rules_offset_at_the_bound_is_accepted() -> None:
    """The notification-rule list still accepts the inclusive MAX_PAGE bound."""
    session = _permissive_session()
    with TestClient(_make_sweep_app(session)) as client:
        resp = client.get(f"/api/v1/errors/notification-rules?offset={MAX_PAGE}")

    assert resp.status_code == 200, resp.text


def test_global_search_huge_offset_is_422() -> None:
    """``GET /admin/search`` refuses an int64-overflowing offset.

    The search helper raises the real driver overflow shape, so without the
    boundary the handler's SQL ``OFFSET`` bind fails (the 500 in the sweep
    finding); with it, FastAPI answers 422 before the helper is awaited.
    """
    session = _permissive_session()
    search = AsyncMock(side_effect=_int64_overflow_error())
    with (
        TestClient(_make_sweep_app(session), raise_server_exceptions=False) as client,
        patch("farna.api.routes.admin._search_pipelines", search),
    ):
        resp = client.get(f"/api/v1/admin/search?q=far3009&type=pipeline&offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert search.await_count == 0, "an out-of-range offset must be refused before the route body runs"


def test_global_search_offset_at_the_bound_is_accepted() -> None:
    """Global search still accepts the inclusive MAX_PAGE bound."""
    session = _permissive_session()
    search = AsyncMock(return_value=([], 0))
    with (
        TestClient(_make_sweep_app(session)) as client,
        patch("farna.api.routes.admin._search_pipelines", search),
    ):
        resp = client.get(f"/api/v1/admin/search?q=far3009&type=pipeline&offset={MAX_PAGE}")

    assert resp.status_code == 200, resp.text
    assert search.await_count == 1


def test_analytics_export_huge_offset_is_422() -> None:
    """``GET /analytics/export`` refuses an int64-overflowing offset.

    The export seam raises the real driver overflow shape, so without the
    boundary the SQL ``OFFSET`` bind fails and the route's error mapping turns
    it into a 5xx; with it, FastAPI answers 422 before the export runs.
    """
    session = _permissive_session()
    export_facts = AsyncMock(side_effect=_int64_overflow_error())
    with (
        TestClient(_make_sweep_app(session), raise_server_exceptions=False) as client,
        patch("farna.api.routes.analytics.export_facts", export_facts),
        patch("farna.api.routes.analytics._analytics_session_factory", MagicMock()),
    ):
        resp = client.get(f"/api/v1/analytics/export?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert export_facts.await_count == 0, "an out-of-range offset must be refused before the route body runs"


def test_analytics_export_offset_at_the_bound_is_accepted() -> None:
    """Analytics export still accepts the inclusive MAX_PAGE bound."""
    session = _permissive_session()
    export_facts = AsyncMock(return_value={"items": [], "total": 0, "offset": MAX_PAGE, "limit": 500})
    with (
        TestClient(_make_sweep_app(session)) as client,
        patch("farna.api.routes.analytics.export_facts", export_facts),
        patch("farna.api.routes.analytics._analytics_session_factory", MagicMock()),
    ):
        resp = client.get(f"/api/v1/analytics/export?offset={MAX_PAGE}")

    assert resp.status_code == 200, resp.text
    assert export_facts.await_count == 1


def _make_run_retention_app(session: Any) -> FastAPI:
    """An app carrying only the admin run-retention router.

    ``GET /admin/run-retention/candidates`` is the last list route that bound a
    caller-controlled ``offset`` into SQL ``OFFSET``; it sits behind the
    ``audit_evidence`` entitlement plus an org/system admin role, so both are
    satisfied here (the entitlement by the permissive plan stub).
    """
    app = FastAPI()
    app.include_router(run_retention_router)

    async def _override_tenant() -> TenantPrincipal:
        return _TENANT_PRINCIPAL

    async def _override_db() -> Any:
        return session

    app.dependency_overrides[get_current_tenant_user] = _override_tenant
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_plan_context] = lambda: all_features()
    return app


def test_run_retention_candidates_huge_offset_is_422() -> None:
    """``GET /admin/run-retention/candidates`` refuses an int64-overflowing offset.

    The candidates handler binds ``offset`` into the SQL ``OFFSET`` under a
    route-local ``except SQLAlchemyError`` arm, so without the boundary an
    above-int64 value reaches the database and surfaces as a 503; with it,
    FastAPI answers 422 before the route body (and ``list_retention_candidates``)
    runs.
    """
    session = _permissive_session()
    list_candidates = AsyncMock(side_effect=_int64_overflow_error())
    set_rls = AsyncMock()
    with (
        TestClient(_make_run_retention_app(session)) as client,
        patch("farna.api.routes.admin_run_retention.set_rls_org", set_rls),
        patch("farna.api.routes.admin_run_retention.list_retention_candidates", list_candidates),
    ):
        resp = client.get(f"/api/v1/admin/run-retention/candidates?offset={_FUZZ_HUGE_OFFSET}")

    assert resp.status_code == 422, resp.text
    assert "offset" in resp.text
    assert list_candidates.await_count == 0, "an out-of-range offset must be refused before any query runs"
    assert set_rls.await_count == 0, "the route body must not run for an out-of-range offset"


def test_run_retention_candidates_offset_at_the_bound_is_accepted() -> None:
    """The candidate list still accepts the inclusive MAX_PAGE bound."""
    session = _permissive_session()
    list_candidates = AsyncMock(
        return_value={
            "runs": [],
            "total_count": 0,
            "total_estimated_bytes": 0,
            "terminal_total": 0,
            "terminal_estimated_bytes": 0,
        }
    )
    with (
        TestClient(_make_run_retention_app(session)) as client,
        patch("farna.api.routes.admin_run_retention.set_rls_org", AsyncMock()),
        patch("farna.api.routes.admin_run_retention.list_retention_candidates", list_candidates),
    ):
        resp = client.get(f"/api/v1/admin/run-retention/candidates?offset={MAX_PAGE}")

    assert resp.status_code == 200, resp.text
    assert list_candidates.await_count == 1
