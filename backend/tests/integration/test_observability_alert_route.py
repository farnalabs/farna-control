from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.auth.jwt import create_access_token
from farna.settings import get_settings
from tests.helpers.run_binding import insert_local_profile

pytestmark = pytest.mark.integration

_VALID_JWT_SECRET = "a" * 32
_SENTRY_API_TOKEN = "sentry-rest-auth-token"
_SENTRY_WEBHOOK_SECRET = "sentry-integration-webhook-secret"
_DATADOG_API_KEY = "datadog-rest-api-key"
_DATADOG_APP_KEY = "datadog-rest-application-key"
_DATADOG_WEBHOOK_SECRET = "datadog-integration-webhook-secret"

_MINIMAL_GRAPH_NODES = [
    {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "node_type": "manual",
        "position": {"x": 0, "y": 0},
    }
]


def _encrypt_credentials(credentials: dict[str, Any]) -> bytes:
    key = get_settings().fernet_key.encode()
    return Fernet(key).encrypt(json.dumps(credentials).encode("utf-8"))


def _token(org_id: uuid.UUID, user_id: uuid.UUID, role: str = "admin") -> str:
    return create_access_token(
        subject=f"user-{user_id.hex[:8]}",
        secret_key=_VALID_JWT_SECRET,
        organisation_id=str(org_id),
        account_id=str(user_id),
        org_role=role,
        client_kind="browser",
    )


async def _seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Obs-{org_id.hex[:8]}", "slug": f"obs-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_user(db_engine: AsyncEngine, org_id: uuid.UUID) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": f"obs-{account_id.hex[:8]}@test.local", "name": "Obs Admin"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return account_id


async def _seed_pipeline(db_engine: AsyncEngine, org_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=user_id)
        await conn.execute(
            text(
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                    "profile_id, workspace_id) VALUES (:id, :oid, :name, :uid, 10, 30, 300, '{}'::json, (:graph)::json, 'manual_app"
                    "roval', 'org', :profile, test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": f"Obs-Pipeline-{pipeline_id.hex[:8]}",
                "uid": str(user_id),
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "profile": str(profile_id),
            },
        )
    return pipeline_id


async def _seed_connector(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    provider: str,
) -> uuid.UUID:
    connector_id = uuid.uuid4()
    if provider == "sentry":
        credentials: dict[str, Any] = {
            "token": _SENTRY_API_TOKEN,
            "webhook_signing_secret": _SENTRY_WEBHOOK_SECRET,
        }
        config: dict[str, Any] = {"organization": "acme", "base_url": "https://sentry.io"}
    elif provider == "datadog":
        credentials = {
            "api_key": _DATADOG_API_KEY,
            "application_key": _DATADOG_APP_KEY,
            "webhook_signing_secret": _DATADOG_WEBHOOK_SECRET,
        }
        config = {"site": "us"}
    else:
        credentials = {"token": "github-token"}
        config = {}
    ciphertext = _encrypt_credentials(credentials)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, visibility, workspace_id) VALUES (:id, :oid, :name, :ctype, :aid, :cred, (:config)::json, '[]'::json, 'active', 'org', test_default_workspace(:oid))",  # noqa: E501
            ),
            {
                "id": str(connector_id),
                "oid": str(org_id),
                "name": f"obs-{provider}-{connector_id.hex[:8]}",
                "ctype": provider,
                "aid": str(user_id),
                "cred": ciphertext,
                "config": json.dumps(config),
            },
        )
    return connector_id


async def _post_create_trigger(
    client: AsyncClient,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    connector_instance_id: uuid.UUID | str,
    name: str,
) -> Response:
    return await client.post(
        f"/api/v1/pipelines/{pipeline_id}/triggers",
        json={
            "name": name,
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": str(connector_instance_id)},
        },
        headers={"Authorization": f"Bearer {_token(org_id, user_id)}"},
    )


async def _fetch_trigger_row(db_engine: AsyncEngine, trigger_id: uuid.UUID) -> dict[str, Any]:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT trigger_type, alert_provider, config_json FROM triggers WHERE id = :id"),
            {"id": str(trigger_id)},
        )
        stored_type, alert_provider, config_json = row.one()
    config = json.loads(config_json) if isinstance(config_json, str) else dict(config_json)
    return {"trigger_type": stored_type, "alert_provider": alert_provider, "config_json": config}


async def _count_triggers(db_engine: AsyncEngine, org_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        row = await conn.execute(text("SELECT count(*) FROM triggers WHERE organisation_id = :oid"), {"oid": str(org_id)})
        return int(row.scalar_one())


async def _count_runs(db_engine: AsyncEngine, org_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        row = await conn.execute(text("SELECT count(*) FROM runs WHERE organisation_id = :oid"), {"oid": str(org_id)})
        return int(row.scalar_one())


async def _count_events(db_engine: AsyncEngine, org_id: uuid.UUID, result: str) -> int:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT count(*) FROM trigger_events WHERE organisation_id = :oid AND validation_result = :result"),
            {"oid": str(org_id), "result": result},
        )
        return int(row.scalar_one())


async def _fetch_run_provenance(db_engine: AsyncEngine, run_id: uuid.UUID) -> tuple[str, str | None]:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT trigger_type, alert_provider FROM runs WHERE id = :id"),
            {"id": str(run_id)},
        )
        stored_type, alert_provider = row.one()
    return str(stored_type), alert_provider


async def _fetch_event_provenance(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    result: str,
) -> tuple[str, str | None]:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT trigger_type, alert_provider FROM trigger_events WHERE organisation_id = :oid AND validation_result = :result"),
            {"oid": str(org_id), "result": result},
        )
        stored_type, alert_provider = row.one()
    return str(stored_type), alert_provider


async def _fetch_run_input(db_engine: AsyncEngine, run_id: uuid.UUID) -> dict[str, Any]:
    async with db_engine.connect() as conn:
        row = await conn.execute(text("SELECT input_payload FROM runs WHERE id = :id"), {"id": str(run_id)})
        payload = row.scalar_one()
    if isinstance(payload, str):
        return json.loads(payload)
    return dict(payload)


def _sentry_body() -> bytes:
    return json.dumps(
        {
            "action": "triggered",
            "data": {
                "event": {
                    "event_id": "evt-alert-1",
                    "issue_id": "issue-group-9",
                    "level": "error",
                    "title": "TypeError: boom",
                    "web_url": "https://sentry.example/issues/9",
                }
            },
        }
    ).encode()


def _datadog_body() -> bytes:
    return json.dumps(
        {
            "alert_id": "monitor-42",
            "alert_title": "High error rate",
            "alert_type": "error",
            "alert_transition": "Triggered",
            "event_url": "https://app.datadoghq.com/monitors/42",
            "stack_trace": "trace-ref-42",
        }
    ).encode()


def _sentry_signature(body: bytes, secret: str = _SENTRY_WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _datadog_signature(body: bytes, secret: str = _DATADOG_WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _post_sentry(client: AsyncClient, trigger_id: uuid.UUID, body: bytes, signature: str) -> Response:
    return await client.post(
        f"/api/v1/triggers/{trigger_id}/webhook",
        content=body,
        headers={"Content-Type": "application/json", "Sentry-Hook-Signature": signature},
    )


async def _post_datadog(client: AsyncClient, trigger_id: uuid.UUID, body: bytes, signature: str) -> Response:
    return await client.post(
        f"/api/v1/triggers/{trigger_id}/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Datadog-Webhook-Signature": signature},
    )


async def _seed_created_trigger(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    *,
    provider: str,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)
    connector_id = await _seed_connector(db_engine, org_id, user_id, provider=provider)
    resp = await _post_create_trigger(
        integration_client,
        org_id=org_id,
        user_id=user_id,
        pipeline_id=pipeline_id,
        connector_instance_id=connector_id,
        name=f"obs-{provider}-{uuid.uuid4().hex[:8]}",
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["trigger_type"] == "observability_alert"
    trigger_id = uuid.UUID(body["id"])
    return org_id, user_id, pipeline_id, trigger_id


@pytest_asyncio.fixture
async def seeded_sentry(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    return await _seed_created_trigger(db_engine, integration_client, provider="sentry")


@pytest_asyncio.fixture
async def seeded_datadog(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    return await _seed_created_trigger(db_engine, integration_client, provider="datadog")


@pytest.fixture(autouse=True)
def _no_dispatch() -> Generator[None, None, None]:
    with patch("farna.api.routes.webhooks._dispatch_webhook_run", lambda *a, **k: None):
        yield


async def test_create_trigger_stores_observability_alert_provider(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    _org_id, _user_id, _pipeline_id, trigger_id = seeded_sentry

    row = await _fetch_trigger_row(db_engine, trigger_id)

    assert row["trigger_type"] == "webhook"
    assert row["alert_provider"] == "sentry"
    assert uuid.UUID(row["config_json"]["connector_instance_id"])


async def test_valid_sentry_webhook_starts_run_with_mapped_fields(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded_sentry
    body = _sentry_body()

    resp = await _post_sentry(integration_client, trigger_id, body, _sentry_signature(body))

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "accepted"
    run_id = uuid.UUID(data["run_id"])
    assert await _count_runs(db_engine, org_id) == 1
    assert await _count_events(db_engine, org_id, "accepted") == 1
    payload = await _fetch_run_input(db_engine, run_id)
    assert payload["provider"] == "sentry"
    assert await _fetch_run_provenance(db_engine, run_id) == ("webhook", "sentry")
    assert await _fetch_event_provenance(db_engine, org_id, "accepted") == ("webhook", "sentry")
    assert payload["error_group"] == "issue-group-9"
    assert payload["severity"] == "error"
    assert payload["stack_trace_ref"] == "evt-alert-1"


async def test_invalid_sentry_signature_rejected_with_no_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded_sentry
    body = _sentry_body()

    resp = await _post_sentry(integration_client, trigger_id, body, "0" * 64)

    assert resp.status_code == 401
    assert await _count_runs(db_engine, org_id) == 0
    assert await _count_events(db_engine, org_id, "hmac_failed") == 1
    assert await _fetch_event_provenance(db_engine, org_id, "hmac_failed") == ("webhook", "sentry")


async def test_sentry_rest_token_cannot_sign_webhook(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    """The Sentry REST auth token is not the integration Client Secret."""
    org_id, _user_id, _pipeline_id, trigger_id = seeded_sentry
    body = _sentry_body()

    resp = await _post_sentry(integration_client, trigger_id, body, _sentry_signature(body, _SENTRY_API_TOKEN))

    assert resp.status_code == 401
    assert await _count_runs(db_engine, org_id) == 0
    assert await _count_events(db_engine, org_id, "hmac_failed") == 1


async def test_valid_datadog_webhook_starts_run_with_mapped_fields(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_datadog: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded_datadog
    body = _datadog_body()

    resp = await _post_datadog(integration_client, trigger_id, body, _datadog_signature(body))

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "accepted"
    run_id = uuid.UUID(data["run_id"])
    assert await _count_runs(db_engine, org_id) == 1
    payload = await _fetch_run_input(db_engine, run_id)
    assert payload["provider"] == "datadog"
    assert await _fetch_run_provenance(db_engine, run_id) == ("webhook", "datadog")
    assert await _fetch_event_provenance(db_engine, org_id, "accepted") == ("webhook", "datadog")
    assert payload["error_group"] == "monitor-42"
    assert payload["severity"] == "error"
    assert payload["stack_trace_ref"] == "trace-ref-42"


async def test_native_datadog_custom_header_starts_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_datadog: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded_datadog
    body = _datadog_body()

    resp = await _post_datadog(integration_client, trigger_id, body, _DATADOG_WEBHOOK_SECRET)

    assert resp.status_code == 202
    assert resp.json()["status"] == "accepted"
    assert await _count_runs(db_engine, org_id) == 1


async def test_datadog_rest_api_key_cannot_sign_webhook(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_datadog: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    """DD-API-KEY is the REST credential, not the webhook signing key."""
    org_id, _user_id, _pipeline_id, trigger_id = seeded_datadog
    body = _datadog_body()

    resp = await _post_datadog(integration_client, trigger_id, body, _datadog_signature(body, _DATADOG_API_KEY))

    assert resp.status_code == 401
    assert await _count_runs(db_engine, org_id) == 0
    assert await _count_events(db_engine, org_id, "hmac_failed") == 1


async def test_create_trigger_refuses_missing_connector(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)

    resp = await _post_create_trigger(
        integration_client,
        org_id=org_id,
        user_id=user_id,
        pipeline_id=pipeline_id,
        connector_instance_id=uuid.uuid4(),
        name="obs-missing-connector",
    )

    assert resp.status_code == 409
    assert "connector_team_mismatch" in resp.json()["detail"]
    assert await _count_triggers(db_engine, org_id) == 0


async def test_create_trigger_refuses_non_observability_connector(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
) -> None:
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)
    github_connector_id = await _seed_connector(db_engine, org_id, user_id, provider="github")

    resp = await _post_create_trigger(
        integration_client,
        org_id=org_id,
        user_id=user_id,
        pipeline_id=pipeline_id,
        connector_instance_id=github_connector_id,
        name="obs-wrong-connector",
    )

    assert resp.status_code == 422
    assert "not a supported observability alert provider" in resp.json()["detail"]
    assert await _count_triggers(db_engine, org_id) == 0
