"""Unit tests for /api/v1/onboarding endpoints."""

import uuid
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.api.routes.onboarding import _record_dismissal
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.db.models.onboarding_dismissal import OnboardingDismissal
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_VALID_32 = "a" * 32
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


def _make_mock_session() -> AsyncMock:
    session = AsyncMock()
    configure_mock_session(session)
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.flush = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def mock_session() -> AsyncMock:
    return _make_mock_session()


@pytest.fixture
def client(mock_session: AsyncMock) -> Generator[TestClient, None, None]:
    async def override_session() -> AsyncGenerator[AsyncMock, None]:
        yield mock_session

    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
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


@pytest.fixture
def unauth_client() -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_settings] = _make_settings
    mock_plan = MagicMock()
    mock_plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: mock_plan
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# POST /api/v1/onboarding/dismiss
# ---------------------------------------------------------------------------


def test_dismiss_onboarding(client: TestClient, mock_session: AsyncMock) -> None:
    with patch("farna.api.routes.onboarding._record_dismissal", new=AsyncMock()) as mock_record:
        resp = client.post("/api/v1/onboarding/dismiss")

    assert resp.status_code == 200
    data = resp.json()
    assert data["dismissed"] is True
    mock_record.assert_awaited_once_with(mock_session, _ORG_ID, _USER_ID)


def test_dismiss_requires_auth(unauth_client: TestClient) -> None:
    resp = unauth_client.post("/api/v1/onboarding/dismiss")

    assert resp.status_code in (401, 403)


async def test_record_dismissal_inserts_the_caller_row(mock_session: AsyncMock) -> None:
    await _record_dismissal(mock_session, _ORG_ID, _USER_ID)

    mock_session.add.assert_called_once()
    inserted = mock_session.add.call_args.args[0]
    assert isinstance(inserted, OnboardingDismissal)
    assert inserted.organisation_id == _ORG_ID
    assert inserted.account_id == _USER_ID
    mock_session.flush.assert_awaited_once()


async def test_record_dismissal_recovers_from_a_concurrent_unique_violation(mock_session: AsyncMock) -> None:
    mock_session.flush = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("duplicate key")))

    with patch("farna.api.routes.onboarding.read_onboarding_dismissed", new=AsyncMock(return_value=True)):
        await _record_dismissal(mock_session, _ORG_ID, _USER_ID)

    mock_session.add.assert_called_once()


async def test_record_dismissal_reraises_a_non_duplicate_integrity_error(mock_session: AsyncMock) -> None:
    mock_session.flush = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("foreign key")))

    with (
        patch("farna.api.routes.onboarding.read_onboarding_dismissed", new=AsyncMock(return_value=False)),
        pytest.raises(IntegrityError),
    ):
        await _record_dismissal(mock_session, _ORG_ID, _USER_ID)


# ---------------------------------------------------------------------------
# POST /api/v1/onboarding/seed-examples
# ---------------------------------------------------------------------------


def test_seed_examples(client: TestClient, mock_session: AsyncMock) -> None:
    mock_schema = MagicMock()
    mock_schema.id = uuid.uuid4()

    mock_agent = MagicMock()
    mock_agent.id = uuid.uuid4()

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()

    mock_model_backend = MagicMock()
    mock_model_backend.id = uuid.uuid4()

    with (
        patch("farna.api.routes.onboarding.create_schema", return_value=mock_schema),
        patch("farna.api.routes.onboarding.create_schema_version") as mock_create_sv,
        patch("farna.api.routes.onboarding.create_agent", return_value=mock_agent),
        patch("farna.api.routes.onboarding.create_pipeline", return_value=mock_pipeline) as mock_create_pipeline,
        patch("farna.api.routes.onboarding.replace_pipeline_graph"),
    ):
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_model_backend
        mock_session.execute = AsyncMock(return_value=mock_result)

        resp = client.post("/api/v1/onboarding/seed-examples")

    assert resp.status_code == 201
    data = resp.json()
    assert data["agent_id"] == str(mock_agent.id)
    assert data["schema_id"] == str(mock_schema.id)
    # FAR-3746 / ADR 077 §10: the route resolves and passes an explicit workspace.
    assert isinstance(mock_create_pipeline.await_args.kwargs["workspace_id"], uuid.UUID)
    assert data["pipeline_id"] == str(mock_pipeline.id)
    assert mock_create_sv.call_count == 2


def test_seed_examples_no_model_backend(client: TestClient, mock_session: AsyncMock) -> None:
    with (
        patch("farna.api.routes.onboarding.create_schema") as mock_create_schema,
        patch("farna.api.routes.onboarding.create_pipeline") as mock_create_pipeline,
    ):
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        resp = client.post("/api/v1/onboarding/seed-examples")

    assert resp.status_code == 409
    assert "model backend" in resp.json()["detail"]
    mock_create_schema.assert_not_called()
    mock_create_pipeline.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/v1/onboarding/starter-pipeline
# ---------------------------------------------------------------------------


def test_create_starter_pipeline(client: TestClient, mock_session: AsyncMock) -> None:
    mock_schema = MagicMock()
    mock_schema.id = uuid.uuid4()

    mock_pipeline = MagicMock()
    mock_pipeline.id = uuid.uuid4()
    mock_pipeline.name = "SDLC Starter Pipeline"

    with (
        patch("farna.api.routes.onboarding.create_schema", return_value=mock_schema),
        patch("farna.api.routes.onboarding.create_pipeline", return_value=mock_pipeline) as mock_create_pipeline,
        patch("farna.api.routes.onboarding.replace_pipeline_graph"),
    ):
        resp = client.post("/api/v1/onboarding/starter-pipeline")

    assert resp.status_code == 201
    data = resp.json()
    assert data["pipeline_id"] == str(mock_pipeline.id)
    assert data["name"] == "SDLC Starter Pipeline"
    assert isinstance(mock_create_pipeline.await_args.kwargs["workspace_id"], uuid.UUID)
