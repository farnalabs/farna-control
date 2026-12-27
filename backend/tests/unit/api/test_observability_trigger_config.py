from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from farna.api.dependencies import get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.trigger_engine.observability_alert import ObservabilityAlertConfigError
from farna.db.models.trigger import Trigger
from farna.settings import Settings, get_settings
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_PIPELINE_ID = uuid.uuid4()
_TRIGGER_ID = uuid.uuid4()


def _make_mock_session() -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    begin_cm = AsyncMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    result = MagicMock()
    result.first.return_value = None
    result.scalar_one_or_none.return_value = None
    result.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))
    session.execute = AsyncMock(return_value=result)
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


def _make_trigger(**overrides: Any) -> MagicMock:
    t = MagicMock()
    t.id = _TRIGGER_ID
    t.pipeline_id = _PIPELINE_ID
    t.name = "obs-alerts"
    t.organisation_id = _ORG_ID
    t.trigger_type = overrides.get("trigger_type", "observability_alert")
    t.alert_provider = overrides.get("alert_provider", "sentry")
    t.active = True
    t.max_concurrent_runs = 1
    t.daily_spend_limit = None
    t.cron_expression = None
    t.cron_timezone = "UTC"
    t.last_fired_at = None
    t.next_fire_at = None
    t.config_json = overrides.get("config_json", {"connector_instance_id": str(uuid.uuid4())})
    t.account_id = _USER_ID
    return t


@pytest.fixture(autouse=True)
def _stub_save_gates() -> Generator[None, None, None]:
    with (
        patch("farna.api.routes.triggers._require_team_gate_in_txn", new=AsyncMock(return_value=MagicMock(owner_team_id=None))),
        patch("farna.api.routes.triggers._validate_connector_instance_team_scope", new=AsyncMock()),
    ):
        yield


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    def override_settings() -> Settings:
        return Settings(
            database_url="postgresql+asyncpg://localhost/test",
            secret_key="a" * 32,
            fernet_key="a" * 32,
            admin_password="testpass",
        )

    app.dependency_overrides[get_settings] = override_settings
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


def _override_session(client: TestClient, session: AsyncMock) -> None:
    async def override() -> AsyncGenerator[AsyncMock, None]:
        yield session

    app.dependency_overrides[get_db_session] = override


def test_create_observability_alert_trigger_resolves_provider(client: TestClient) -> None:
    session = _make_mock_session()
    _override_session(client, session)
    connector_id = uuid.uuid4()

    with (
        patch("farna.api.routes.triggers.set_rls_org", new=AsyncMock()),
        patch(
            "farna.api.routes.triggers.resolve_alert_provider_from_config",
            new=AsyncMock(return_value="sentry"),
        ) as resolve,
    ):
        resp = client.post(
            f"/api/v1/pipelines/{_PIPELINE_ID}/triggers",
            json={
                "name": "obs-alerts",
                "trigger_type": "observability_alert",
                "config_json": {"connector_instance_id": str(connector_id)},
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["trigger_type"] == "observability_alert"
    resolve.assert_awaited_once()
    added = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
    assert len(added) == 1
    assert added[0].stored_trigger_type == "webhook"
    assert added[0].alert_provider == "sentry"


def test_create_observability_alert_trigger_requires_valid_connector(client: TestClient) -> None:
    session = _make_mock_session()
    _override_session(client, session)

    with (
        patch("farna.api.routes.triggers.set_rls_org", new=AsyncMock()),
        patch(
            "farna.api.routes.triggers.resolve_alert_provider_from_config",
            new=AsyncMock(side_effect=ObservabilityAlertConfigError("configured connector_instance_id was not found")),
        ),
    ):
        resp = client.post(
            f"/api/v1/pipelines/{_PIPELINE_ID}/triggers",
            json={
                "name": "obs-alerts",
                "trigger_type": "observability_alert",
                "config_json": {"connector_instance_id": str(uuid.uuid4())},
            },
        )

    assert resp.status_code == 422
    assert "connector_instance_id" in resp.json()["detail"]


def test_update_observability_alert_trigger_refreshes_provider(client: TestClient) -> None:
    trigger = _make_trigger()
    session = _make_mock_session()
    _override_session(client, session)
    new_connector = uuid.uuid4()

    with (
        patch("farna.api.routes.triggers.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.triggers._load_trigger_for_update", new=AsyncMock(return_value=trigger)),
        patch(
            "farna.api.routes.triggers.resolve_alert_provider_from_config",
            new=AsyncMock(return_value="datadog"),
        ),
    ):
        resp = client.put(
            f"/api/v1/triggers/{_TRIGGER_ID}",
            json={"config_json": {"connector_instance_id": str(new_connector)}},
        )

    assert resp.status_code == 200
    assert trigger.alert_provider == "datadog"
    assert trigger.config_json["connector_instance_id"] == str(new_connector)


def test_update_observability_alert_trigger_rejects_unresolvable_connector(client: TestClient) -> None:
    trigger = _make_trigger()
    session = _make_mock_session()
    _override_session(client, session)

    with (
        patch("farna.api.routes.triggers.set_rls_org", new=AsyncMock()),
        patch("farna.api.routes.triggers._load_trigger_for_update", new=AsyncMock(return_value=trigger)),
        patch(
            "farna.api.routes.triggers.resolve_alert_provider_from_config",
            new=AsyncMock(side_effect=ObservabilityAlertConfigError("connector type 'github' is not a supported observability alert provider")),
        ),
    ):
        resp = client.put(
            f"/api/v1/triggers/{_TRIGGER_ID}",
            json={"config_json": {"connector_instance_id": str(uuid.uuid4())}},
        )

    assert resp.status_code == 422
    assert "not a supported observability alert provider" in resp.json()["detail"]


def test_test_trigger_preserves_observability_alert_provenance(client: TestClient) -> None:
    from farna.db.models.trigger_event import TriggerEvent

    trigger = _make_trigger()
    trigger.stored_trigger_type = "webhook"
    session = _make_mock_session()
    result = MagicMock()
    result.scalar_one_or_none.return_value = trigger
    session.execute = AsyncMock(return_value=result)
    _override_session(client, session)

    with patch("farna.api.routes.triggers.set_rls_org", new=AsyncMock()):
        resp = client.post(f"/api/v1/triggers/{_TRIGGER_ID}/test", json={"payload": {"test": True}})

    assert resp.status_code == 200
    events = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], TriggerEvent)]
    assert len(events) == 1
    assert events[0].trigger_type == "observability_alert"
    assert events[0].stored_trigger_type == "webhook"
    assert events[0].alert_provider == "sentry"
