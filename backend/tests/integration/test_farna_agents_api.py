"""Real-Postgres integration tests for Farna Agents publish, triggers and audit."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from farna.auth.jwt import create_access_token

pytestmark = pytest.mark.integration

os.environ.setdefault("REDIS_URL", "")

_VALID_32 = "a" * 32

_INSERT_ORG_SQL = text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)")
_INSERT_ACCOUNT_SQL = text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :e, :n, 'h', 'local', true)")
_INSERT_MEMBERSHIP_SQL = text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')")
_INSERT_AGENT_SQL = text(
    "INSERT INTO agents (id, organisation_id, name, prompt_template, account_id, "
    "is_executable, prompt_always_visible, prompt_version_history, connector_type_refs, "
    "required_environment_capabilities, retry_policy, kind, slug) "
    "VALUES (:id, :oid, :n, '', :uid, true, false, '[]'::json, '[]'::json, '[]'::json, '{}'::json, 'harness', :slug)"
)


def _model_class_registry(tmp_path: Any) -> str:
    path = tmp_path / "model-management.json"
    path.write_text(json.dumps({"classes": {"builder": {"model": "gpt-test"}}}), encoding="utf-8")
    return str(path)


@pytest_asyncio.fixture
async def agents_org(db_engine: AsyncEngine) -> dict[str, Any]:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(_INSERT_ORG_SQL, {"id": str(org_id), "n": "Agents Integration Org", "s": f"agents-{org_id.hex[:8]}"})
        await conn.execute(_INSERT_ACCOUNT_SQL, {"id": str(user_id), "e": f"agents-{org_id.hex[:8]}@example.com", "n": "Agents Admin"})
        await conn.execute(_INSERT_MEMBERSHIP_SQL, {"mid": str(uuid.uuid4()), "aid": str(user_id), "oid": str(org_id)})
        await conn.execute(
            _INSERT_AGENT_SQL,
            {"id": str(agent_id), "oid": str(org_id), "n": "Integration Reviewer", "uid": str(user_id), "slug": "integration-reviewer"},
        )
    return {"org_id": org_id, "user_id": user_id, "agent_id": agent_id}


@pytest_asyncio.fixture
async def agents_client(
    db_url: str,
    app_engine: AsyncEngine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncClient, None]:
    from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
    from farna.api.main import app
    from farna.core import agent_version_service
    from farna.settings import Settings, get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _model_class_registry(tmp_path))
    monkeypatch.setattr(agent_version_service, "_model_for_class", lambda _registry, _class_name, _node_id: "gpt-test")
    settings = Settings(
        database_url=db_url,
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        csrf_enabled=False,
        auth_rate_limit_enabled=False,
        redis_url="",
        admin_password="",
    )

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        factory = async_sessionmaker(app_engine, expire_on_commit=False)
        async with factory() as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[_get_engine] = lambda: app_engine
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_plan_context] = lambda: None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
        yield client
    app.dependency_overrides.clear()


def _token(org_id: uuid.UUID, user_id: uuid.UUID) -> str:
    return create_access_token(
        subject=f"user-{user_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(user_id),
        org_role="admin",
        client_kind="browser",
    )


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(payload['org_id'], payload['user_id'])}"}


async def test_publish_persists_artifacts_enforces_immutability_and_audits(
    agents_client: AsyncClient,
    agents_org: dict[str, Any],
    db_engine: AsyncEngine,
) -> None:
    payload = agents_org
    headers = _headers(payload)
    agent_id = payload["agent_id"]
    created = await agents_client.post(
        f"/api/v1/agents/{agent_id}/versions",
        headers=headers,
        json={
            "harness": "opencodev1",
            "model_class": "builder",
            "permissions_json": {"read": "allow"},
            "required_environment_capabilities": ["harness:opencodev1"],
            "files": [
                {
                    "path": "skill/review/SKILL.md",
                    "content": "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nRead the diff.\n",
                }
            ],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["files"][0]["mode"] == "include"
    version_id = created.json()["id"]
    published = await agents_client.post(f"/api/v1/agents/{agent_id}/versions/{version_id}/publish", headers=headers)
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["status"] == "published"
    assert len(body["resolved_digest"]) == 64
    assert body["bundle_digest"] is not None
    assert "bundle_text" not in body

    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, resolved_digest, bundle_digest, current_version_id FROM agent_versions JOIN agents ON agents.id = agent_versions.agent_id WHERE agent_versions.id = :vid"),
                {"vid": version_id},
            )
        ).one()
        assert row[0] == "published"
        assert len(row[1]) == 64
        assert len(row[2]) == 64
        assert str(row[3]) == version_id

    async with db_engine.connect() as conn:
        with pytest.raises(SQLAlchemyError):
            async with conn.begin():
                await conn.execute(text("UPDATE agent_versions SET model_class = 'other' WHERE id = :vid"), {"vid": version_id})
        with pytest.raises(SQLAlchemyError):
            async with conn.begin():
                await conn.execute(text("DELETE FROM agent_versions WHERE id = :vid"), {"vid": version_id})

    child = await agents_client.post(
        f"/api/v1/agents/{agent_id}/versions",
        headers=headers,
        json={
            "parent_version_id": version_id,
            "permissions_json": {"read": "allow"},
            "required_environment_capabilities": ["harness:opencodev1"],
            "files": [{"path": "skill/review/SKILL.md", "mode": "remove"}],
        },
    )
    assert child.status_code == 201, child.text
    child_id = child.json()["id"]
    parent_archive = await agents_client.post(f"/api/v1/agents/{agent_id}/versions/{version_id}/archive", headers=headers)
    assert parent_archive.status_code == 409
    child_publish = await agents_client.post(f"/api/v1/agents/{agent_id}/versions/{child_id}/publish", headers=headers)
    assert child_publish.status_code == 200, child_publish.text
    child_body = child_publish.json()
    assert child_body["harness"] == "opencodev1"
    assert child_body["model_class"] == "builder"
    assert child_body["files"][0]["mode"] == "remove"
    assert not child_body["resolved_json"]["files"]
    child_archive = await agents_client.post(f"/api/v1/agents/{agent_id}/versions/{child_id}/archive", headers=headers)
    assert child_archive.status_code == 200
    export = await agents_client.get(f"/api/v1/agents/{agent_id}/export", headers=headers, params={"version": version_id})
    assert export.status_code == 200, export.text
    assert export.json()["bundle_digest"] == body["bundle_digest"]
    assert export.json()["files"]

    async with db_engine.connect() as conn:
        events = set(
            (
                await conn.execute(
                    text("SELECT event_type FROM audit_events WHERE organisation_id = :oid AND event_type IN ('agent_version_created','agent_version_published','agent_version_archived','agent_exported','agent_parent_pinned')"),
                    {"oid": str(payload["org_id"])},
                )
            )
            .scalars()
            .all()
        )
    assert {"agent_version_created", "agent_version_published", "agent_version_archived", "agent_exported", "agent_parent_pinned"} <= events


async def test_snippet_delete_guard_and_soft_delete_on_postgres(
    agents_client: AsyncClient,
    agents_org: dict[str, Any],
    db_engine: AsyncEngine,
) -> None:
    payload = agents_org
    headers = _headers(payload)
    snippet = await agents_client.post(
        "/api/v1/snippets",
        headers=headers,
        json={"name": "Guard snippet", "slug": f"guard-{uuid.uuid4().hex[:8]}", "kind": "role", "body": "Body text."},
    )
    assert snippet.status_code == 201, snippet.text
    snippet_body = snippet.json()
    version_id = snippet_body["latest_version"]["id"]
    draft = await agents_client.post(
        f"/api/v1/agents/{payload['agent_id']}/versions",
        headers=headers,
        json={
            "harness": "opencodev1",
            "model_class": "builder",
            "permissions_json": {"read": "allow"},
            "required_environment_capabilities": ["harness:opencodev1"],
            "snippets": [{"mode": "include", "target_key": "guard", "snippet_version_id": version_id, "ordinal": 0}],
        },
    )
    assert draft.status_code == 201, draft.text
    blocked = await agents_client.delete(f"/api/v1/snippets/{snippet_body['id']}", headers=headers)
    assert blocked.status_code == 409
    free = await agents_client.post(
        "/api/v1/snippets",
        headers=headers,
        json={"name": "Free snippet", "slug": f"free-{uuid.uuid4().hex[:8]}", "kind": "role"},
    )
    assert free.status_code == 201
    deleted = await agents_client.delete(f"/api/v1/snippets/{free.json()['id']}", headers=headers)
    assert deleted.status_code == 204
    assert (await agents_client.get(f"/api/v1/snippets/{free.json()['id']}", headers=headers)).status_code == 404
    async with db_engine.connect() as conn:
        deleted_at = (await conn.execute(text("SELECT deleted_at FROM snippets WHERE id = :sid"), {"sid": free.json()["id"]})).scalar_one()
    assert deleted_at is not None
