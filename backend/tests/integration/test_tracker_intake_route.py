"""Live ASGI + Postgres tests for the tracker event intake route (FAR-2960).

Posts signed tracker deliveries through the REAL FastAPI route against the
migrated testcontainers Postgres with a seeded pipeline + tracker trigger. This
proves the status/transaction contract that mocked unit tests cannot (FAR-2960
review finding 5): the pipeline snapshot is created only AFTER the delivery
authenticates and deduplicates, so a refused or replayed delivery never performs
or commits durable snapshot work.

Contracts covered:

* an authenticated delivery answers ``accepted`` and creates exactly one run and
  one snapshot;
* an unauthenticated delivery answers ``401`` with a committed ``hmac_failed``
  event, NO run and NO snapshot (the snapshot happens after authentication);
* a replayed delivery (same provider delivery id) answers ``duplicate`` with no
  second run and no second snapshot; and
* an unparseable body answers ``400`` with a committed ``parse_failed`` event.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Generator
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.db.lifecycle_refs import canonical_work_item_id

pytestmark = pytest.mark.integration

_PROVIDER = "github"
_SECRET = "tracker-integration-secret-1234567890"

# A single flat ``manual`` node (no agent_id) is enough for
# ``create_snapshot_from_live_graph`` to produce a runnable snapshot. Mirrors
# ``test_org_trigger_pause``.
_MINIMAL_GRAPH_NODES = [
    {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "node_type": "manual",
        "position": {"x": 0, "y": 0},
    }
]

_COUNT_SQL = {
    "runs": "SELECT count(*) FROM runs WHERE organisation_id = :oid",
    "pipeline_snapshots": "SELECT count(*) FROM pipeline_snapshots WHERE organisation_id = :oid",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _github_sign(body: bytes, secret: str = _SECRET) -> str:
    """GitHub Issues scheme: ``sha256=<hex hmac over the raw body>``."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _issue_body(*, number: int = 42, action: str = "opened", state: str = "open") -> bytes:
    return json.dumps(
        {
            "action": action,
            "issue": {
                "number": number,
                "title": "Ship it",
                "html_url": f"https://github.com/acme/repo/issues/{number}",
                "state": state,
            },
            "repository": {"full_name": "acme/repo"},
        }
    ).encode()


async def _seed_org(db_engine: AsyncEngine) -> uuid.UUID:
    org_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": f"Tracker-{org_id.hex[:8]}", "slug": f"tracker-{org_id.hex[:8]}"},
        )
    return org_id


async def _seed_user(db_engine: AsyncEngine, org_id: uuid.UUID) -> uuid.UUID:
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')",
            ),
            {"id": str(account_id), "email": f"tracker-{account_id.hex[:8]}@test.local", "name": "Tracker Admin"},
        )
        await conn.execute(
            text(
                "INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')",
            ),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
    return account_id


async def _seed_pipeline(db_engine: AsyncEngine, org_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    from tests.helpers.run_binding import insert_local_profile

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
                "name": f"Tracker-Pipeline-{pipeline_id.hex[:8]}",
                "uid": str(user_id),
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "profile": str(profile_id),
            },
        )
    return pipeline_id


async def _seed_tracker_trigger(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    user_id: uuid.UUID,
) -> uuid.UUID:
    trigger_id = uuid.uuid4()
    config = {"tracker_provider": _PROVIDER, "hmac_secret": _SECRET}
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO triggers (name, id, organisation_id, pipeline_id, trigger_type, active, max_concurrent_runs, config_json, account_id) VALUES (gen_random_uuid()::text, :id, :oid, :pid, 'webhook', true, 5, (:config)::json, :uid)",
            ),
            {
                "id": str(trigger_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "config": json.dumps(config),
                "uid": str(user_id),
            },
        )
    return trigger_id


async def _count(db_engine: AsyncEngine, table: str, org_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        row = await conn.execute(text(_COUNT_SQL[table]), {"oid": str(org_id)})
        return int(row.scalar_one())


async def _count_events_by_result(db_engine: AsyncEngine, org_id: uuid.UUID, result: str) -> int:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT count(*) FROM trigger_events WHERE organisation_id = :oid AND validation_result = :result"),
            {"oid": str(org_id), "result": result},
        )
        return int(row.scalar_one())


async def _fetch_run(db_engine: AsyncEngine, run_id: uuid.UUID) -> dict:
    async with db_engine.connect() as conn:
        row = await conn.execute(
            text("SELECT work_item_refs, work_item_id, input_payload FROM runs WHERE id = :id"),
            {"id": str(run_id)},
        )
        data = dict(row.mappings().one())
    # asyncpg returns a raw JSONB column from a ``text()`` query as a string.
    for key in ("work_item_refs", "input_payload"):
        if isinstance(data[key], str):
            data[key] = json.loads(data[key])
    return data


def _post_tracker(
    client: AsyncClient,
    trigger_id: uuid.UUID,
    body: bytes,
    *,
    delivery_id: str | None = None,
    signature: str | None = None,
    event: str = "issues",
) -> Response:
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": signature if signature is not None else _github_sign(body),
    }
    if delivery_id is not None:
        headers["X-GitHub-Delivery"] = delivery_id
    return client.post(f"/api/v1/triggers/{trigger_id}/tracker/{_PROVIDER}", content=body, headers=headers)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def seeded(db_engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """A fresh org with a user, a minimal pipeline and a GitHub tracker trigger."""
    org_id = await _seed_org(db_engine)
    user_id = await _seed_user(db_engine, org_id)
    pipeline_id = await _seed_pipeline(db_engine, org_id, user_id)
    trigger_id = await _seed_tracker_trigger(db_engine, org_id, pipeline_id, user_id)
    return org_id, user_id, pipeline_id, trigger_id


@pytest.fixture(autouse=True)
def _no_dispatch() -> Generator[None, None, None]:
    """Never actually dispatch runs during the intake tests."""
    with patch("farna.api.routes.webhooks._dispatch_webhook_run", lambda *a, **k: None):
        yield


# ---------------------------------------------------------------------------
# Tests — the status/transaction contract through the REAL route
# ---------------------------------------------------------------------------


async def test_authenticated_delivery_creates_one_run_and_one_snapshot(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded
    body = _issue_body()

    resp = await _post_tracker(integration_client, trigger_id, body, delivery_id=str(uuid.uuid4()))

    assert resp.status_code == 202, resp.text
    payload = resp.json()
    assert payload["status"] == "accepted"
    assert payload["run_id"] is not None
    assert await _count(db_engine, "runs", org_id) == 1
    assert await _count(db_engine, "pipeline_snapshots", org_id) == 1
    assert await _count_events_by_result(db_engine, org_id, "accepted") == 1

    # The run carries the canonical ticket as its work-item ref AND as the
    # chain anchor ``work_item_id`` (FAR-2960 review: the ticket must reach the
    # run's work-item provenance, not just the response).
    run = await _fetch_run(db_engine, uuid.UUID(str(payload["run_id"])))
    refs = run["work_item_refs"]
    assert isinstance(refs, list)
    assert len(refs) == 1
    assert refs[0]["kind"] == "github_issue"
    assert refs[0]["ref"] == "acme/repo#42"
    assert run["work_item_id"] == canonical_work_item_id(org_id, "github_issue", "acme/repo#42")
    assert run["input_payload"]["ticket_id"] == "acme/repo#42"


async def test_unauthenticated_delivery_is_refused_without_a_snapshot(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded
    body = _issue_body()

    resp = await _post_tracker(
        integration_client,
        trigger_id,
        body,
        delivery_id=str(uuid.uuid4()),
        signature="sha256=" + "0" * 64,
    )

    assert resp.status_code == 401, resp.text
    assert await _count(db_engine, "runs", org_id) == 0
    # The snapshot is created only after authentication: a refused delivery must
    # not perform or commit durable snapshot work.
    assert await _count(db_engine, "pipeline_snapshots", org_id) == 0
    assert await _count_events_by_result(db_engine, org_id, "hmac_failed") == 1


async def test_replayed_delivery_is_deduplicated_without_a_second_run_or_snapshot(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded
    body = _issue_body()
    delivery_id = str(uuid.uuid4())

    first = await _post_tracker(integration_client, trigger_id, body, delivery_id=delivery_id)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "accepted"

    replay = await _post_tracker(integration_client, trigger_id, body, delivery_id=delivery_id)
    assert replay.status_code == 202, replay.text
    assert replay.json()["status"] == "duplicate"

    assert await _count(db_engine, "runs", org_id) == 1
    assert await _count(db_engine, "pipeline_snapshots", org_id) == 1


async def test_unparseable_body_is_recorded_as_parse_failed(
    db_engine: AsyncEngine,
    integration_client: AsyncClient,
    seeded: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    org_id, _user_id, _pipeline_id, trigger_id = seeded

    resp = await _post_tracker(integration_client, trigger_id, b"not-json", delivery_id=str(uuid.uuid4()))

    assert resp.status_code == 400, resp.text
    assert await _count(db_engine, "runs", org_id) == 0
    assert await _count(db_engine, "pipeline_snapshots", org_id) == 0
    # The refusal is recorded INSIDE the request transaction and committed, so
    # the unparseable delivery is auditable rather than silently dropped.
    assert await _count_events_by_result(db_engine, org_id, "parse_failed") == 1
