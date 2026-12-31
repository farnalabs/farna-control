"""Endpoint test: create-pipeline from a workflow template materialises a
versioned harness companion agent with immutable version children (FAR-3531)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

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
from farna.db.models import Base
from farna.db.models.agent import Agent
from farna.db.models.agent_version import (
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
)
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.pipeline import Pipeline
from farna.db.models.snippet import Snippet, SnippetVersion
from farna.settings import Settings, get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    create_test_engine,
    seed_mcp_server,
    seed_model_backend,
    seed_secret,
    session_factory,
)

_VALID_32 = "a" * 32
_TOOLS_HASH = "b" * 64


@contextmanager
def _patched_rls() -> Any:
    with ExitStack() as stack:
        stack.enter_context(patch("farna.api.routes.library.set_rls_org", new=AsyncMock()))
        stack.enter_context(patch("farna.api.routes.library.set_rls_user_context", new=AsyncMock()))
        yield


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
    )


async def _extra_tables(engine: AsyncEngine) -> None:
    extra = ("workspaces", "pipelines", "pipeline_edges", "library_primitives", "teams", "connector_instances")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Base.metadata.tables[name] for name in extra],
            )
        )


def _build_client(engine: AsyncEngine, factory: Any, principal: TenantPrincipal) -> TestClient:
    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: engine
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        username=principal.username,
        organisation_id=principal.organisation_id,
        account_id=principal.account_id,
        org_role=principal.org_role,
    )
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user_or_api_key] = lambda: principal
    plan = MagicMock()
    plan.feature_enabled.return_value = True
    app.dependency_overrides[get_plan_context] = lambda: plan
    return TestClient(app)


def _sync_build_client(engine: AsyncEngine, factory: Any, principal: TenantPrincipal) -> TestClient:
    return _build_client(engine, factory, principal)


async def _seed_template_bundle(factory: Any) -> tuple[uuid.UUID, uuid.UUID]:
    async with factory() as session, session.begin():
        backend = await seed_model_backend(session)
        server = await seed_mcp_server(session, tools_hash=_TOOLS_HASH)
        await seed_secret(session, "API_KEY")
        agent_primitive = LibraryPrimitive(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            source="local",
            primitive_type="agent",
            name="PRD Ingestion Agent",
            slug="prd-ingestion",
            description="Versioned harness agent for templates.",
            author="test",
            version="1.0",
            tags=[],
            content_json={
                "kind": "harness",
                "agent_version": 1,
                "agent_version_source": "library",
                "agent_version_status": "published",
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Use the template snippets and files.",
                "agent_commands": ["opencode run --model {{ model }}"],
                "schema_profile": "verbatim",
                "required_environment_capabilities": ["harness:opencodev1"],
                "permissions_json": {"read": "allow"},
                "snippets": [{"slug": "template-role", "kind": "role", "version": 1, "body": "Role body.\n", "config_json": {}}],
                "snippet_refs": [{"slug": "template-role", "version": 1, "mode": "include", "target_key": "template-role", "ordinal": 0}],
                "files": [
                    {
                        "path": "skill/template/SKILL.md",
                        "mode": "include",
                        "content": "---\nkind: skill\nid: template\ndescription: Template\n---\n\nRead.\n",
                    }
                ],
                "mcp_servers": [
                    {
                        "mcp_server_id": str(server.id),
                        "mode": "include",
                        "tools_hash": _TOOLS_HASH,
                        "allowed_tools": ["read"],
                    }
                ],
                "secret_refs": [
                    {
                        "env_var": "API_KEY",
                        "mode": "include",
                        "secret_key": "secretref://API_KEY",
                        "purpose": "model",
                    }
                ],
            },
            manifest_pins=[],
            status="published",
        )
        workflow_primitive = LibraryPrimitive(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            source="local",
            primitive_type="workflow",
            name="Versioned Template",
            slug="versioned-template",
            description="Template referencing a versioned harness agent.",
            author="test",
            version="1.0",
            tags=[],
            content_json={
                "nodes": [{"id": "n1", "agent": "prd-ingestion"}],
                "edges": [],
                "entry": "n1",
            },
            manifest_pins=[],
            status="published",
        )
        session.add(agent_primitive)
        session.add(workflow_primitive)
        await session.flush()
        assert backend.id is not None
        return workflow_primitive.id, agent_primitive.id


def _principal(grants: frozenset[str]) -> TenantPrincipal:
    return TenantPrincipal(
        username="template-tester",
        organisation_id=ORG_ID,
        account_id=ACCOUNT_ID,
        org_role="admin",
        key_grants=grants,
    )


def test_template_agent_schema_version_uses_declared_version_or_latest() -> None:
    from farna.api.routes.library import _template_agent_schema_version

    schema_id = uuid.uuid4()
    assert _template_agent_schema_version(schema_id, "2.0") == "2.0"
    assert _template_agent_schema_version(schema_id, None) == "latest"
    assert _template_agent_schema_version(None, "2.0") == "latest"


def test_create_pipeline_from_template_materialises_versioned_harness_agent(tmp_path: Any, monkeypatch: Any) -> None:
    import json

    registry_path = tmp_path / "model-management.json"
    registry_path.write_text('{"classes": {"builder": {"model": "gpt-test"}}}', encoding="utf-8")
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(registry_path))
    engine = asyncio.run(_create_engine_with_extra_tables())
    factory = session_factory(engine)
    workflow_id, _agent_primitive_id = asyncio.run(_seed_template_bundle(factory))
    allowed_principal = _principal(frozenset({"pipeline.create", "agent.create", "secret.use"}))
    denied_principal = _principal(frozenset({"pipeline.create", "agent.create"}))
    try:
        with (
            patch("farna.api.routes.library.set_rls_org", new=AsyncMock()),
            patch("farna.api.routes.library.set_rls_user_context", new=AsyncMock()),
            patch.object(agent_version_service, "_read_registry", lambda _path: {"classes": {"builder": {"model": "gpt-test"}}}),
            patch.object(agent_version_service, "_model_for_class", lambda _registry, _class_name, _node_id: "gpt-test"),
        ):
            denied_client = _build_client(engine, factory, denied_principal)
            denied = denied_client.post(f"/api/v1/libraries/{workflow_id}/create-pipeline", json={})
            assert denied.status_code == 403, denied.text
            assert "secret.use" in denied.json()["detail"]

            allowed_client = _build_client(engine, factory, allowed_principal)
            created = allowed_client.post(f"/api/v1/libraries/{workflow_id}/create-pipeline", json={})
            assert created.status_code == 201, created.text
            pipeline_id = uuid.UUID(created.json()["id"])
    finally:
        app.dependency_overrides.clear()

    async def _verify() -> None:
        async with factory() as session:
            agents = list((await session.execute(select(Agent))).scalars())
            assert len(agents) == 1
            agent = agents[0]
            assert agent.kind == "harness"
            assert agent.agent_commands == ["opencode run --model {{ model }}"]
            assert agent.schema_profile == "verbatim"
            assert agent.slug == "prd-ingestion"
            assert agent.current_version_id is not None
            versions = list((await session.execute(select(AgentVersion))).scalars())
            assert len(versions) == 1
            version = versions[0]
            assert version.id == agent.current_version_id
            assert version.status == "published"
            assert version.version_no == 1
            assert version.kind == "harness"
            assert version.source == "library"
            assert version.harness == "opencodev1"
            assert version.model_class == "builder"
            assert version.resolved_json is not None
            assert version.bundle_digest is not None
            snippets = list((await session.execute(select(Snippet))).scalars())
            assert [snippet.slug for snippet in snippets] == ["template-role"]
            snippet_versions = list((await session.execute(select(SnippetVersion))).scalars())
            assert len(snippet_versions) == 1
            assert list((await session.execute(select(AgentVersionSnippet))).scalars())
            files = list((await session.execute(select(AgentVersionFile))).scalars())
            assert [item.path for item in files] == ["skill/template/SKILL.md"]
            assert list((await session.execute(select(AgentVersionMcpServer))).scalars())
            secret_refs = list((await session.execute(select(AgentVersionSecretRef))).scalars())
            assert [(item.env_var, item.secret_key) for item in secret_refs] == [("API_KEY", "secretref://API_KEY")]
            pipeline = (await session.execute(select(Pipeline).where(Pipeline.id == pipeline_id))).scalar_one()
            nodes = json.loads(pipeline.graph_nodes_json) if isinstance(pipeline.graph_nodes_json, str) else pipeline.graph_nodes_json
            assert nodes[0]["agent_id"] == str(agent.id)
            from farna.db.models.audit_event import AuditEvent

            events = list(
                (
                    await session.execute(
                        select(AuditEvent).where(
                            AuditEvent.organisation_id == ORG_ID,
                            AuditEvent.event_type == "agent_created",
                        )
                    )
                ).scalars()
            )
            assert len(events) == 1
            payload = events[0].payload_json
            assert payload["library_slug"] == "prd-ingestion"
            assert payload["agent_version_id"] == str(version.id)
            assert payload["agent_version_source"] == "library"

    asyncio.run(_verify())
    asyncio.run(engine.dispose())


async def _create_engine_with_extra_tables() -> AsyncEngine:
    engine = await create_test_engine()
    await _extra_tables(engine)
    return engine
