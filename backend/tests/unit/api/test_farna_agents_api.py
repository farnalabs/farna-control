"""Unit tests for the Farna Agents snippet and agent-version REST surfaces."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Generator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
)
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core import agent_version_service
from farna.db.models.audit_event import AuditEvent
from farna.settings import Settings, get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    create_test_engine,
    seed_model_backend,
    seed_schema,
    session_factory,
)

_VALID_32 = "a" * 32
_TOOLS_HASH = "b" * 64


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


@contextmanager
def _patched_rls() -> Generator[None, None, None]:
    with ExitStack() as stack:
        for module in (
            "farna.api.routes.agents",
            "farna.api.routes.agent_versions",
            "farna.api.routes.snippets",
            "farna.api.routes.snippet_folders",
            "farna.api.routes.tags",
        ):
            stack.enter_context(patch(f"{module}.set_rls_org", new=AsyncMock()))
            stack.enter_context(patch(f"{module}.set_rls_user_context", new=AsyncMock()))
        yield


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_version_service, "_read_registry", lambda _path: {"classes": {"builder": {"model": "gpt-test"}}})
    monkeypatch.setattr(agent_version_service, "_model_for_class", lambda _registry, _class_name, _node_id: "gpt-test")


@pytest.fixture
def api() -> Generator[tuple[TestClient, AsyncEngine, Any], None, None]:
    import asyncio

    engine = asyncio.run(create_test_engine())
    factory = session_factory(engine)

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    principal_jwt = AuthenticatedPrincipal(
        username="agent-tester",
        organisation_id=ORG_ID,
        account_id=ACCOUNT_ID,
        org_role="admin",
    )
    tenant = TenantPrincipal(
        username="agent-tester",
        organisation_id=ORG_ID,
        account_id=ACCOUNT_ID,
        org_role="admin",
    )
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: engine
    app.dependency_overrides[get_current_user] = lambda: principal_jwt
    app.dependency_overrides[get_current_tenant_user] = lambda: tenant
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: tenant
    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_plan_context] = lambda: plan
    with _patched_rls():
        yield TestClient(app), engine, factory
    app.dependency_overrides.clear()
    asyncio.run(engine.dispose())


def _seed_schema_and_backend(engine: AsyncEngine) -> tuple[uuid.UUID, uuid.UUID]:
    import asyncio

    factory = session_factory(engine)

    async def _seed() -> tuple[uuid.UUID, uuid.UUID]:
        async with factory() as session, session.begin():
            schema = await seed_schema(session, name=f"payload-{uuid.uuid4().hex[:6]}")
            backend = await seed_model_backend(session)
            return schema.id, backend.id

    return asyncio.run(_seed())


def _create_harness_agent(client: TestClient, engine: AsyncEngine, *, slug: str = "reviewer") -> dict[str, Any]:
    schema_id, backend_id = _seed_schema_and_backend(engine)
    response = client.post(
        "/api/v1/agents",
        json={
            "name": "Reviewer",
            "description": "Reviews changes.",
            "kind": "harness",
            "slug": slug,
            "input_schema_id": str(schema_id),
            "output_schema_id": str(schema_id),
            "prompt_template": "Prompt",
            "model_backend_id": str(backend_id),
            "required_environment_capabilities": [],
            "template_id": None,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _version_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
    }
    payload.update(overrides)
    return payload


def test_snippet_folders_tags_and_versions_api(api: tuple[TestClient, AsyncEngine, Any]) -> None:
    client, _engine, _factory = api
    folder_resp = client.post("/api/v1/snippet-folders", json={"name": "Guides"})
    assert folder_resp.status_code == 201, folder_resp.text
    folder = folder_resp.json()
    child_resp = client.post("/api/v1/snippet-folders", json={"name": "Python", "parent_id": folder["id"]})
    assert child_resp.status_code == 201
    child = child_resp.json()
    assert client.get("/api/v1/snippet-folders").status_code == 200
    assert client.get(f"/api/v1/snippet-folders/{folder['id']}").status_code == 200
    assert client.get(f"/api/v1/snippet-folders/{uuid.uuid4()}").status_code == 404
    cycle_resp = client.patch(f"/api/v1/snippet-folders/{folder['id']}", json={"parent_id": child["id"]})
    assert cycle_resp.status_code == 422, cycle_resp.text
    assert client.patch(f"/api/v1/snippet-folders/{child['id']}", json={"name": "Python Guides"}).status_code == 200
    assert client.patch(f"/api/v1/snippet-folders/{child['id']}", json={}).status_code == 422

    no_body_resp = client.post(
        "/api/v1/snippets",
        json={"name": "No Body", "slug": "no-body-api", "kind": "role"},
    )
    assert no_body_resp.status_code == 201
    assert no_body_resp.json()["latest_version"] is None
    snippet_resp = client.post(
        "/api/v1/snippets",
        json={
            "name": "House Style",
            "slug": "house-style",
            "kind": "role",
            "folder_id": child["id"],
            "body": "Review first.\n",
            "tags": ["python", "review"],
        },
    )
    assert snippet_resp.status_code == 201, snippet_resp.text
    snippet = snippet_resp.json()
    assert snippet["tags"] == ["python", "review"]
    assert snippet["latest_version"]["version_no"] == 1
    list_resp = client.get("/api/v1/snippets", params={"folder_id": child["id"], "tag": "python", "search": "house"})
    assert list_resp.status_code == 200, list_resp.text
    listed = list_resp.json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == snippet["id"]
    assert client.get("/api/v1/snippets", params={"tag": ""}).status_code == 422
    assert client.get("/api/v1/snippets", params={"search": "x" * 101}).status_code == 422
    assert client.get(f"/api/v1/snippets/{snippet['id']}").status_code == 200
    assert client.get(f"/api/v1/snippets/{uuid.uuid4()}").status_code == 404
    patch_resp = client.patch(f"/api/v1/snippets/{snippet['id']}", json={"name": "Renamed"})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["name"] == "Renamed"
    version_resp = client.post(
        f"/api/v1/snippets/{snippet['id']}/versions",
        json={"body": "Second version.\n"},
    )
    assert version_resp.status_code == 201, version_resp.text
    version = version_resp.json()
    assert version["version_no"] == 2
    versions_resp = client.get(f"/api/v1/snippets/{snippet['id']}/versions", params={"limit": 1})
    assert versions_resp.status_code == 200
    versions = versions_resp.json()
    assert len(versions["items"]) == 1
    assert versions["has_more"] is True
    cursor = versions["next_cursor"]
    assert cursor
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions", params={"cursor": cursor, "limit": 1}).status_code == 200
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions/1").status_code == 200
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions/{version['id']}").status_code == 200
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions/bad").status_code == 422
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions/99").status_code == 404
    other_snippet = client.post(
        "/api/v1/snippets",
        json={"name": "Other", "slug": "other-snippet", "kind": "role", "body": "Other."},
    ).json()
    other_version_id = other_snippet["latest_version"]["id"]
    assert client.get(f"/api/v1/snippets/{snippet['id']}/versions/{other_version_id}").status_code == 404
    tag_resp = client.put(f"/api/v1/snippets/{snippet['id']}/tags", json={"tags": ["fresh"]})
    assert tag_resp.status_code == 200
    assert tag_resp.json()["tags"] == ["fresh"]
    assert client.get("/api/v1/tags").status_code == 200
    created_tag = client.post("/api/v1/tags", json={"name": "style"})
    assert created_tag.status_code == 201
    assert client.delete(f"/api/v1/tags/{created_tag.json()['id']}").status_code == 204
    assert client.delete(f"/api/v1/tags/{created_tag.json()['id']}").status_code == 404
    folder_conflict = client.delete(f"/api/v1/snippet-folders/{child['id']}")
    assert folder_conflict.status_code == 409, folder_conflict.text
    assert client.delete(f"/api/v1/snippets/{snippet['id']}").status_code == 204
    assert client.delete(f"/api/v1/snippets/{snippet['id']}").status_code == 404
    assert client.delete(f"/api/v1/snippet-folders/{child['id']}").status_code == 204
    assert client.delete(f"/api/v1/snippet-folders/{folder['id']}").status_code == 204
    bad_cycle = client.post("/api/v1/snippet-folders", json={"name": "Orphan", "parent_id": str(uuid.uuid4())})
    assert bad_cycle.status_code == 422


def test_agent_versions_publish_preview_export_api(api: tuple[TestClient, AsyncEngine, Any], registry: None) -> None:
    client, engine, factory = api
    agent = _create_harness_agent(client, engine)
    agent_id = agent["id"]
    assert agent["kind"] == "harness"
    assert agent["slug"] == "reviewer"
    assert agent["current_version_id"] is None
    unfiltered = client.get("/api/v1/agents")
    assert unfiltered.status_code == 200
    assert unfiltered.json()["total"] >= 1
    filtered = client.get("/api/v1/agents", params={"kind": "harness"})
    assert filtered.status_code == 200
    assert any(item["id"] == agent_id for item in filtered.json()["items"])
    assert client.get("/api/v1/agents", params={"kind": "bogus"}).status_code == 422
    snippet_resp = client.post(
        "/api/v1/snippets",
        json={"name": "Role", "slug": "role-one", "kind": "role", "body": "Base role."},
    )
    assert snippet_resp.status_code == 201
    snippet = snippet_resp.json()
    snippet_version_id = snippet["latest_version"]["id"]
    create_resp = client.post(
        f"/api/v1/agents/{agent_id}/versions",
        json=_version_payload(
            snippets=[{"mode": "include", "target_key": "role-base", "snippet_version_id": snippet_version_id, "ordinal": 0}],
            secret_refs=[{"env_var": "SERVICE_KEY", "secret_key": "secretref://SERVICE_KEY", "purpose": "model"}],
        ),
    )
    assert create_resp.status_code == 201, create_resp.text
    version = create_resp.json()
    assert version["status"] == "draft"
    assert version["secret_refs"] == [{"env_var": "SERVICE_KEY", "secret_key": "\u2022" * 6, "purpose": "model"}]
    assert version["secret_refs"][0]["env_var"] == "SERVICE_KEY"
    versions = client.get(f"/api/v1/agents/{agent_id}/versions", params={"status": "draft"}).json()
    assert versions["total"] == 1
    assert client.get(f"/api/v1/agents/{agent_id}/versions", params={"status": "bad"}).status_code == 422
    assert client.get(f"/api/v1/agents/{agent_id}/versions/{version['id']}").status_code == 200
    assert client.get(f"/api/v1/agents/{agent_id}/versions/{uuid.uuid4()}").status_code == 404
    assert client.patch(f"/api/v1/agents/{agent_id}/versions/{version['id']}", json={}).status_code == 422
    masked_patch = client.patch(
        f"/api/v1/agents/{agent_id}/versions/{version['id']}",
        json={"secret_refs": [{"env_var": "SERVICE_KEY", "secret_key": "\u2022" * 6, "purpose": "updated"}]},
    )
    assert masked_patch.status_code == 200, masked_patch.text
    assert masked_patch.json()["secret_refs"][0]["secret_key"] == "\u2022" * 6
    assert masked_patch.json()["secret_refs"][0]["purpose"] == "updated"
    preview_resp = client.get(f"/api/v1/agents/{agent_id}/versions/{version['id']}/preview")
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert preview["provenance"]["version"]["versionId"] == version["id"]
    assert preview["resolved_json"]["secretRefs"][0]["vaultKey"] == "\u2022" * 6
    with_vault = client.patch(
        f"/api/v1/agents/{agent_id}/versions/{version['id']}",
        json={"secret_refs": [{"env_var": "SERVICE_KEY", "secret_key": "\u2022" * 6, "purpose": "updated"}]},
    )
    assert with_vault.status_code == 200
    import asyncio

    async def _seed_secret() -> None:
        from farna.db.models.secret import Secret

        async with factory() as session, session.begin():
            session.add(Secret(organisation_id=ORG_ID, key="SERVICE_KEY", encrypted_value=b"ciphertext"))
            await session.flush()

    asyncio.run(_seed_secret())
    publish_resp = client.post(f"/api/v1/agents/{agent_id}/versions/{version['id']}/publish")
    assert publish_resp.status_code == 200, publish_resp.text
    published = publish_resp.json()
    assert published["status"] == "published"
    assert published["resolved_digest"] == preview["resolved_digest"]
    assert published["bundle_digest"] == preview["bundle_digest"]
    assert published["bundle_text"] is not None
    assert "SERVICE_KEY" not in published["bundle_text"]
    agent_after = client.get(f"/api/v1/agents/{agent_id}").json()
    assert agent_after["current_version_id"] == version["id"]
    assert client.post(f"/api/v1/agents/{agent_id}/versions/{version['id']}/publish").status_code == 409
    assert client.patch(f"/api/v1/agents/{agent_id}/versions/{version['id']}", json={"model_class": "builder"}).status_code == 409
    export_resp = client.get(f"/api/v1/agents/{agent_id}/export", params={"format": "farna"})
    assert export_resp.status_code == 200, export_resp.text
    exported = export_resp.json()
    assert exported["bundle_digest"] == published["bundle_digest"]
    assert exported["files"]
    assert client.get(f"/api/v1/agents/{agent_id}/export", params={"version": "1"}).status_code == 200
    assert client.get(f"/api/v1/agents/{agent_id}/export", params={"version": version["id"]}).status_code == 200
    assert client.get(f"/api/v1/agents/{agent_id}/export", params={"format": "json"}).status_code == 422
    assert client.get(f"/api/v1/agents/{agent_id}/export", params={"version": "bad"}).status_code == 422
    assert client.get(f"/api/v1/agents/{agent_id}/export", params={"version": "99"}).status_code == 404
    archive_resp = client.post(f"/api/v1/agents/{agent_id}/versions/{version['id']}/archive")
    assert archive_resp.status_code == 200, archive_resp.text
    assert archive_resp.json()["status"] == "archived"
    assert client.post(f"/api/v1/agents/{agent_id}/versions/{version['id']}/archive").status_code == 409
    assert client.get(f"/api/v1/agents/{uuid.uuid4()}/versions").status_code == 404
    assert client.post(f"/api/v1/agents/{uuid.uuid4()}/versions", json=_version_payload()).status_code == 404
    assert client.get(f"/api/v1/agents/{agent_id}/versions/{uuid.uuid4()}/preview").status_code == 404

    async def _audit_types() -> set[str]:
        async with factory() as session, session.begin():
            rows = (await session.execute(select(AuditEvent.event_type).where(AuditEvent.organisation_id == ORG_ID))).scalars().all()
            return set(rows)

    types = asyncio.run(_audit_types())
    assert {"agent_version_created", "agent_version_published", "agent_version_archived", "agent_exported"} <= types


def test_agent_version_validation_and_conflict_errors(api: tuple[TestClient, AsyncEngine, Any], registry: None) -> None:
    client, engine, _factory = api
    agent = _create_harness_agent(client, engine)
    agent_id = agent["id"]
    bad_kind = client.post(f"/api/v1/agents/{agent_id}/versions", json=_version_payload(kind="inline_llm"))
    assert bad_kind.status_code == 422
    bad_field = client.post(f"/api/v1/agents/{agent_id}/versions", json=_version_payload(unknown="x"))
    assert bad_field.status_code == 422
    assert client.post(f"/api/v1/agents/{agent_id}/versions", json=_version_payload(parent_version_id=str(uuid.uuid4()))).status_code == 422
    assert client.post(f"/api/v1/agents/{agent_id}/versions", json=_version_payload(model_class="Bad Class")).status_code == 422
    assert client.post(f"/api/v1/agents/{agent_id}/versions", json=_version_payload(secret_refs=[{"env_var": "A", "secret_key": "literal"}])).status_code == 422
    draft = client.post(
        f"/api/v1/agents/{agent_id}/versions",
        json=_version_payload(secret_refs=[{"env_var": "MISSING", "secret_key": "secretref://MISSING"}]),
    ).json()
    assert client.get(f"/api/v1/agents/{agent_id}/versions/{draft['id']}").status_code == 200
    publish_missing = client.post(f"/api/v1/agents/{agent_id}/versions/{draft['id']}/publish")
    assert publish_missing.status_code == 422, publish_missing.text
    assert client.get(f"/api/v1/agents/{agent_id}/export").status_code == 404
    other = _create_harness_agent(client, engine, slug="other-reviewer")
    assert client.get(f"/api/v1/agents/{other['id']}/versions/{draft['id']}").status_code == 404
    inline_schema, inline_backend = _seed_schema_and_backend(engine)
    inline_resp = client.post(
        "/api/v1/agents",
        json={
            "name": "Inline",
            "description": "Inline agent",
            "kind": "inline_llm",
            "slug": "inline-agent",
            "input_schema_id": str(inline_schema),
            "output_schema_id": str(inline_schema),
            "prompt_template": "Inline prompt",
            "model_backend_id": str(inline_backend),
            "required_environment_capabilities": [],
            "template_id": None,
        },
    )
    assert inline_resp.status_code == 201, inline_resp.text
    inline_id = inline_resp.json()["id"]
    inline_version = client.post(
        f"/api/v1/agents/{inline_id}/versions",
        json={"kind": "inline_llm", "model_backend_id": str(inline_backend), "prompt_template": "Inline"},
    )
    assert inline_version.status_code == 201, inline_version.text
    inline_publish = client.post(f"/api/v1/agents/{inline_id}/versions/{inline_version.json()['id']}/publish")
    assert inline_publish.status_code == 422


def test_agent_api_error_helper_fallback() -> None:
    from fastapi import HTTPException

    from farna.api.routes._agent_api_errors import domain_error_to_http

    mapped = domain_error_to_http(ValueError("unexpected"))
    assert isinstance(mapped, HTTPException)
    assert mapped.status_code == 500
