"""Live ASGI + Postgres tests for observability alert webhook delivery (FAR-59).

Posts signed Sentry and Datadog alert deliveries through the REAL webhook route
against the migrated testcontainers Postgres, with a seeded pipeline, connector
instance and observability-alert trigger. Proves the acceptance contract:

* a valid Sentry alert webhook starts a run whose input carries the mapped
  alert fields (``error_group``, ``severity``, ``stack_trace_ref``);
* a valid Datadog alert webhook starts a run with its mapped alert fields;
* an invalid signature is rejected with 401, no run is created, and the
  ``hmac_failed`` TriggerEvent is committed.
"""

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

from farna.settings import get_settings
from tests.helpers.run_binding import insert_local_profile

pytestmark = pytest.mark.integration

_SENTRY_WEBHOOK_SECRET = "sentry-integration-webhook-secret"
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
                "INSERT INTO pipelines (id, organisation_id, name, account_id, "
                "max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, "
                "run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_profile_id) "
                "VALUES (:id, :oid, :name, :uid, 10, 30, 300, "
                "'{}'::json, (:graph)::json, 'manual_approval', 'org', :profile)",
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
    webhook_secret: str,
) -> uuid.UUID:
    connector_id = uuid.uuid4()
    credentials = {"webhook_secret": webhook_secret}
    config: dict[str, Any] = {}
    if provider == "sentry":
        credentials["token"] = "sentry-api-token"
        config = {"organization": "acme", "base_url": "https://sentry.io"}
    else:
        credentials["api_key"] = "datadog-api-key"
        credentials["application_key"] = "datadog-application-key"
        config = {"site": "us"}
    ciphertext = _encrypt_credentials(credentials)
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, visibility) VALUES (:id, :oid, :name, :ctype, :aid, :cred, (:config)::json, '[]'::json, 'active', 'org')",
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


async def _seed_observability_trigger(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    provider: str,
    connector_id: uuid.UUID,
) -> uuid.UUID:
    trigger_id = uuid.uuid4()
    config = {"connector_instance_id": str(connector_id)}
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO triggers (name, id, organisation_id, pipeline_id, trigger_type, alert_provider, active, max_concurrent_runs, config_json, account_id) VALUES (gen_random_uuid()::text, :id, :oid, :pid, 'webhook', :provider, true, 5, (:config)::json, :uid)",
            ),
            {
                "id": str(trigger_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "provider": provider,
                "config": json.dumps(config),
                "uid": str(user_id),
            },
        )
    return trigger_id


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


@pytest_asyncio.fixture
async def seeded_sentry(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)
    connector_id = await _seed_connector(db_engine, org_id, user_id, provider="sentry", webhook_secret=_SENTRY_WEBHOOK_SECRET)
    trigger_id = await _seed_observability_trigger(db_engine, org_id, pipeline_id, user_id, provider="sentry", connector_id=connector_id)
    return org_id, trigger_id


@pytest_asyncio.fixture
async def seeded_datadog(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)
    connector_id = await _seed_connector(db_engine, org_id, user_id, provider="datadog", webhook_secret=_DATADOG_WEBHOOK_SECRET)
    trigger_id = await _seed_observability_trigger(db_engine, org_id, pipeline_id, user_id, provider="datadog", connector_id=connector_id)
    return org_id, trigger_id


@pytest.fixture(autouse=True)
def _no_dispatch() -> Generator[None, None, None]:
    with patch("farna.api.routes.webhooks._dispatch_webhook_run", lambda *a, **k: None):
        yield


async def test_valid_sentry_webhook_starts_run_with_mapped_fields(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID],
) -> None:
    org_id, trigger_id = seeded_sentry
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
    assert payload["error_group"] == "issue-group-9"
    assert payload["severity"] == "error"
    assert payload["stack_trace_ref"] == "evt-alert-1"


async def test_invalid_sentry_signature_rejected_with_no_run(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_sentry: tuple[uuid.UUID, uuid.UUID],
) -> None:
    org_id, trigger_id = seeded_sentry
    body = _sentry_body()

    resp = await _post_sentry(integration_client, trigger_id, body, "0" * 64)

    assert resp.status_code == 401
    assert await _count_runs(db_engine, org_id) == 0
    assert await _count_events(db_engine, org_id, "hmac_failed") == 1


async def test_valid_datadog_webhook_starts_run_with_mapped_fields(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded_datadog: tuple[uuid.UUID, uuid.UUID],
) -> None:
    org_id, trigger_id = seeded_datadog
    body = _datadog_body()

    resp = await _post_datadog(integration_client, trigger_id, body, _datadog_signature(body))

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "accepted"
    run_id = uuid.UUID(data["run_id"])
    assert await _count_runs(db_engine, org_id) == 1
    payload = await _fetch_run_input(db_engine, run_id)
    assert payload["provider"] == "datadog"
    assert payload["error_group"] == "monitor-42"
    assert payload["severity"] == "error"
    assert payload["stack_trace_ref"] == "trace-ref-42"
