"""Caller-controlled pagination input is a typed 422, never a 5xx (FAR-2860).

Found by the RC fuzz leg: ``GET /api/v1/pipelines?cursor=notacursor`` and
``GET /api/v1/connectors?cursor=notacursor`` answered 500 (the keyset
paginator's ``ValueError`` escaping to the generic backstop), and a huge
``page`` on ``GET /api/v1/model-backends`` answered 503 (an offset that
overflows the database's integer column surfacing as a database outage).

Each case is a request error and must be answered as one: a 422 whose RFC 9457
``code`` extension member names the fault (``invalid_cursor`` /
``page_out_of_range``) and whose ``detail`` names the field — and, for the page
bound, states it.

422 rather than 400 is a recorded decision, not an accident, and the two
duplicate worker branches disagreed on it:

* the RC fuzz policy allows an authenticated 422 and records any other 4xx as
  a finding, so a 400 would turn a fixed defect back into a finding; and
* 422 is FastAPI's convention for a request that parsed but whose value failed
  validation — which is exactly an out-of-range page or an undecodable cursor.

400 is defensible for an undecodable cursor, which is why the choice is pinned
by a test that would fail if someone "fixed" it back to 400.

The admin dashboard alias defect from the same fuzz run lives with the dashboard
route's other behaviour tests (``tests/unit/api/test_dashboard.py``).
"""

import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.pagination_params import INVALID_CURSOR_CODE, MAX_PAGE, PAGE_OUT_OF_RANGE_CODE
from farna.auth.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.db.crud.base import PageResult
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")

#: The exact value the authenticated fuzz sent, which overflowed asyncpg's int64
#: binding and surfaced as a 503.
_FUZZ_HUGE_PAGE = "99999999999999999999999999"


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    return session


def _principal(role: str = "admin") -> TenantPrincipal:
    return TenantPrincipal(
        username="far-2860",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role=role,
    )


@pytest.fixture
def plan() -> MagicMock:
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = False
    return mock_plan


@pytest.fixture
def client(plan: MagicMock) -> Generator[TestClient, None, None]:
    async def override_session() -> Generator[AsyncMock, None, None]:
        yield _mock_session()

    principal = _principal()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal
    app.dependency_overrides[get_plan_context] = lambda: plan
    yield TestClient(app)
    app.dependency_overrides.clear()


def _empty_page(page_size: int = 20) -> PageResult[object]:
    return PageResult(items=[], total=0, page=1, page_size=page_size, next_cursor=None, has_more=False)


def _patch_list(monkeypatch: pytest.MonkeyPatch, module: str, name: str, **kwargs: Any) -> AsyncMock:
    """Patch one list CRUD function on its route module and return the double."""
    double = AsyncMock(**kwargs)
    monkeypatch.setattr(f"farna.api.routes.{module}.{name}", double)
    return double


# ── malformed cursor ────────────────────────────────────────────────────────


def test_pipelines_malformed_cursor_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cursor the keyset paginator cannot decode is a client error (FAR-2860)."""
    crud = _patch_list(monkeypatch, "pipelines", "list_pipelines", side_effect=ValueError("Invalid cursor value"))

    response = client.get("/api/v1/pipelines?cursor=notacursor")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == INVALID_CURSOR_CODE
    assert "cursor" in body["detail"]
    assert crud.await_count == 1


def test_connectors_malformed_cursor_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connectors list shares the one cursor mapping (FAR-2860)."""
    crud = _patch_list(monkeypatch, "connectors", "list_connector_instances", side_effect=ValueError("Invalid cursor value"))

    response = client.get("/api/v1/connectors?cursor=notacursor")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == INVALID_CURSOR_CODE
    assert "cursor" in body["detail"]
    assert crud.await_count == 1


def test_library_malformed_cursor_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The library list pages through the same paginator, so it maps it too."""
    crud = _patch_list(monkeypatch, "library", "list_primitives", side_effect=ValueError("Invalid cursor value"))

    response = client.get("/api/v1/libraries?cursor=notacursor")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == INVALID_CURSOR_CODE
    assert "cursor" in body["detail"]
    assert crud.await_count == 1


def test_an_unrelated_value_error_stays_a_server_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a paginator cursor refusal is a client error — never a plain ValueError."""
    _patch_list(monkeypatch, "pipelines", "list_pipelines", side_effect=ValueError("a different bug"))

    response = client.get("/api/v1/pipelines?cursor=notacursor")

    assert response.status_code == 500


# ── out-of-range page ──────────────────────────────────────────────────────


def test_model_backends_out_of_range_page_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """One above the bound is refused before any query runs (FAR-2860)."""
    crud = _patch_list(monkeypatch, "model_backends", "list_model_backends", return_value=_empty_page())

    response = client.get(f"/api/v1/model-backends?page={MAX_PAGE + 1}")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == PAGE_OUT_OF_RANGE_CODE
    assert "page" in body["detail"]
    assert str(MAX_PAGE) in body["detail"]
    assert crud.await_count == 0, "an out-of-range page must be refused before any query runs"


def test_model_backends_fuzz_huge_page_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fuzz's exact input (an int64 overflow) is a 422, not the old 503."""
    crud = _patch_list(monkeypatch, "model_backends", "list_model_backends", return_value=_empty_page())

    response = client.get(f"/api/v1/model-backends?page={_FUZZ_HUGE_PAGE}")

    assert response.status_code == 422
    assert response.json()["code"] == PAGE_OUT_OF_RANGE_CODE
    assert crud.await_count == 0


def test_model_backends_page_at_the_bound_is_accepted(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound is inclusive: MAX_PAGE is still a valid request."""
    _patch_list(monkeypatch, "model_backends", "list_model_backends", return_value=_empty_page())

    response = client.get(f"/api/v1/model-backends?page={MAX_PAGE}")

    assert response.status_code == 200


def test_pipelines_out_of_range_page_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    crud = _patch_list(monkeypatch, "pipelines", "list_pipelines", return_value=_empty_page())

    response = client.get(f"/api/v1/pipelines?page={MAX_PAGE + 1}")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == PAGE_OUT_OF_RANGE_CODE
    assert str(MAX_PAGE) in body["detail"]
    assert crud.await_count == 0


def test_connectors_out_of_range_page_is_a_typed_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    crud = _patch_list(monkeypatch, "connectors", "list_connector_instances", return_value=_empty_page())

    response = client.get(f"/api/v1/connectors?page={MAX_PAGE + 1}")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == PAGE_OUT_OF_RANGE_CODE
    assert str(MAX_PAGE) in body["detail"]
    assert crud.await_count == 0
