from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import farna.db.models  # noqa: F401  (registers every table on Base.metadata)
from farna.api.dependencies import (
    get_current_tenant_user,
    get_current_tenant_user_or_api_key,
    get_current_user,
    get_db_session,
    get_plan_context,
    get_settings,
)
from farna.api.main import app
from farna.auth.jwt import AuthenticatedPrincipal, TenantPrincipal
from farna.core.agent_catalogue import bundle_digest, get_agent_catalogue_bundle
from farna.db.crud.agent import create_agent
from farna.db.models.account import Account
from farna.db.models.agent import Agent
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base
from farna.db.models.org_membership import OrgMembership
from farna.db.models.pipeline import Pipeline
from farna.settings import Settings

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000101")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000102")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000103")

_TABLE_NAMES = {
    "accounts",
    "agents",
    "agent_versions",
    "audit_events",
    "audit_chain_heads",
    "checks",
    "composite_templates",
    "connector_instances",
    "organisations",
    "org_memberships",
    "pipeline_edges",
    "pipeline_snapshots",
    "pipelines",
    "policy_gates",
    "schemas",
    "snapshot_schema_pins",
    "workspaces",
}


@pytest_asyncio.fixture(scope="function")
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        echo=False,
    )
    async with eng.begin() as conn:
        tables = [t for t in Base.metadata.sorted_tables if t.name in _TABLE_NAMES]
        await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=tables))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture(scope="function")
async def seeded_db(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        session.add(Account(id=_ACCOUNT_ID, email="admin@test", display_name="Test Admin"))
        session.add(OrgMembership(account_id=_ACCOUNT_ID, organisation_id=_ORG_ID, role="admin"))
        session.add(
            Pipeline(
                id=_PIPELINE_ID,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="Catalogue Pipeline",
                graph_nodes_json=[],
                workspace_id=uuid.uuid4(),
            )
        )
        await session.commit()


def _make_settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        db="sqlite",
        allow_sqlite=True,
        secret_key="a" * 32,
        fernet_key="a" * 32,
        admin_password="test",
    )


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="admin@test",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        is_system_admin=False,
        via_api_key=False,
    )


def _tenant() -> TenantPrincipal:
    return TenantPrincipal(
        username="admin@test",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="admin",
        is_system_admin=False,
        via_api_key=False,
    )


async def _override_tenant_user() -> TenantPrincipal:
    return _tenant()


async def _override_tenant_user_or_key() -> TenantPrincipal:
    return _tenant()


async def _override_plan_context() -> Any:
    from farna.core.feature_flags import PlanContext

    class _AllFeatures(PlanContext):
        def feature_enabled(self, name: str) -> bool:
            return True

        def get_limit(self, name: str) -> int | None:
            return None

    return _AllFeatures()


@pytest_asyncio.fixture(scope="function")
async def asgi_client(engine: AsyncEngine, seeded_db: None) -> AsyncGenerator[AsyncClient, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    app.dependency_overrides.clear()
    app.dependency_overrides[get_settings] = _make_settings
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_current_user] = _principal
    app.dependency_overrides[get_current_tenant_user] = _override_tenant_user
    app.dependency_overrides[get_current_tenant_user_or_api_key] = _override_tenant_user_or_key
    app.dependency_overrides[get_plan_context] = _override_plan_context
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=30.0) as client:
        yield client
    app.dependency_overrides.clear()


def _sqlite_graph_save_patches():
    return (
        patch("farna.db.crud.pipeline_snapshot._acquire_snapshot_lock", AsyncMock(return_value=MagicMock())),
        patch("farna.db.crud.pipeline_snapshot._release_snapshot_lock", AsyncMock(return_value=None)),
        patch("farna.db.crud.org_membership.resolve_role_from_membership", AsyncMock(return_value="admin")),
    )


@asynccontextmanager
async def _graph_save_context():
    lock_patch, release_patch, role_patch = _sqlite_graph_save_patches()
    with lock_patch, release_patch, role_patch:
        yield


@pytest.mark.asyncio
async def test_catalogue_lists_prebuilt_runtime_and_persona_bundles(asgi_client: AsyncClient) -> None:
    response = await asgi_client.get("/api/v1/agents/catalogue")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == len(body["items"])
    assert body["items"]
    kinds = {item["kind"] for item in body["items"]}
    assert kinds == {"runtime", "persona"}
    for item in body["items"]:
        assert item["identifier"]
        assert item["version"] == "1.0.0"
        assert item["digest"].startswith("sha256:")
        assert item["provenance_class"] == "observed"
        assert item["compatible_stack_tuples"] == ["python-uv-pytest"]
        assert item["compatible_stack_names"] == ["Python with uv and pytest"]
        assert item["required_capabilities"]
        assert item["deprecated"] is False
        assert item["deprecation_notice"] is None
        assert item["replaced_by_version"] is None
        assert len(item["available_versions"]) == 1
        assert item["available_versions"][0]["version"] == item["version"]
        assert item["available_versions"][0]["digest"] == item["digest"]
        assert item["available_versions"][0]["deprecated"] is False
        for forbidden in ("rating", "average_rating", "review_count", "download_count", "price"):
            assert forbidden not in item


@pytest.mark.asyncio
async def test_copy_edit_diverges_and_keeps_exact_source_provenance(
    asgi_client: AsyncClient,
    engine: AsyncEngine,
) -> None:
    identifier = "persona-pull-request-reviewer"
    bundle = get_agent_catalogue_bundle(identifier)
    assert bundle is not None
    expected_digest = bundle_digest(bundle)

    copy_response = await asgi_client.post(f"/api/v1/agents/catalogue/{identifier}/copy")
    assert copy_response.status_code == 201, copy_response.text
    copied = copy_response.json()
    source = copied["catalogue_source"]
    assert source == {
        "identifier": identifier,
        "version": bundle.version,
        "digest": expected_digest,
        "provenance_class": "observed",
    }
    assert copied["diverged_from_source"] is False
    assert copied["prompt_template"] == bundle.prompt_template
    agent_id = copied["id"]

    edit_response = await asgi_client.patch(
        f"/api/v1/agents/{agent_id}",
        json={
            "prompt_template": "Edited copy prompt",
            "required_environment_capabilities": list(bundle.required_environment_capabilities),
            "template_id": None,
        },
    )
    assert edit_response.status_code == 200, edit_response.text
    edited = edit_response.json()
    assert edited["prompt_template"] == "Edited copy prompt"
    assert edited["catalogue_source"] == source
    assert edited["diverged_from_source"] is True

    tamper_response = await asgi_client.patch(
        f"/api/v1/agents/{agent_id}",
        json={
            "catalogue_source": {
                "identifier": "forged",
                "version": "9.9.9",
                "digest": "sha256:" + "0" * 64,
                "provenance_class": "observed",
            },
            "required_environment_capabilities": list(bundle.required_environment_capabilities),
            "template_id": None,
        },
    )
    assert tamper_response.status_code == 200, tamper_response.text
    assert tamper_response.json()["catalogue_source"] == source

    reread = await asgi_client.get(f"/api/v1/agents/{agent_id}")
    assert reread.status_code == 200, reread.text
    reread_body = reread.json()
    assert reread_body["catalogue_source"] == source
    assert reread_body["diverged_from_source"] is True

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        row = (await session.execute(select(Agent).where(Agent.id == uuid.UUID(agent_id)))).scalar_one()
        assert row.catalogue_source == source
        assert row.prompt_template == "Edited copy prompt"
        events = (await session.execute(select(AuditEvent).where(AuditEvent.event_type == "agent_created"))).scalars().all()
        assert len(events) == 1
        assert events[0].payload_json == {
            "source": "agents_catalogue",
            "bundle_identifier": identifier,
            "bundle_version": bundle.version,
            "bundle_digest": expected_digest,
        }


@pytest.mark.asyncio
async def test_add_to_pipeline_creates_existing_agent_entity_and_agent_node(
    asgi_client: AsyncClient,
    engine: AsyncEngine,
) -> None:
    identifier = "persona-specification-implementer"
    bundle = get_agent_catalogue_bundle(identifier)
    assert bundle is not None
    expected_digest = bundle_digest(bundle)

    async with _graph_save_context():
        response = await asgi_client.post(f"/api/v1/pipelines/{_PIPELINE_ID}/catalogue-agents/{identifier}")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["pipeline_id"] == str(_PIPELINE_ID)
    assert body["node_type"] == "agent"
    assert body["node_id"]
    assert body["agent"]["name"] == bundle.name
    assert body["agent"]["catalogue_source"] == {
        "identifier": identifier,
        "version": bundle.version,
        "digest": expected_digest,
        "provenance_class": "observed",
    }
    assert body["agent"]["diverged_from_source"] is False

    graph_response = await asgi_client.get(f"/api/v1/pipelines/{_PIPELINE_ID}/graph")
    assert graph_response.status_code == 200, graph_response.text
    nodes = graph_response.json()["nodes"]
    node = next(n for n in nodes if n["id"] == body["node_id"])
    assert node["node_type"] == "agent"
    assert node["agent_id"] == body["agent"]["id"]
    assert node["label"] == bundle.name

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        agent = (await session.execute(select(Agent).where(Agent.id == uuid.UUID(body["agent"]["id"])))).scalar_one()
        assert agent.catalogue_source == body["agent"]["catalogue_source"]
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.id == _PIPELINE_ID))).scalar_one()
        persisted_ids = {str(n["id"]) for n in pipeline.graph_nodes_json}
        assert body["node_id"] in persisted_ids
        events = (await session.execute(select(AuditEvent))).scalars().all()
        by_type = {event.event_type: event for event in events}
        assert by_type["agent_created"].payload_json == {
            "source": "agents_catalogue",
            "bundle_identifier": identifier,
            "bundle_version": bundle.version,
            "bundle_digest": expected_digest,
        }
        assert by_type["pipeline_catalogue_agent_added"].payload_json == {
            "node_id": body["node_id"],
            "agent_id": body["agent"]["id"],
            "bundle_identifier": identifier,
            "bundle_version": bundle.version,
            "bundle_digest": expected_digest,
        }


@pytest.mark.asyncio
async def test_agent_list_catalogue_only_filters_to_catalogue_copies(
    asgi_client: AsyncClient,
    engine: AsyncEngine,
) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        await create_agent(
            session,
            org_id=_ORG_ID,
            workspace_id=uuid.uuid4(),
            account_id=_ACCOUNT_ID,
            name="Plain Agent",
            prompt_template="Plain prompt",
        )
    copy_response = await asgi_client.post("/api/v1/agents/catalogue/persona-pull-request-reviewer/copy")
    assert copy_response.status_code == 201, copy_response.text
    copied_id = copy_response.json()["id"]

    filtered = await asgi_client.get("/api/v1/agents", params={"catalogue_only": True})
    assert filtered.status_code == 200, filtered.text
    filtered_body = filtered.json()
    assert filtered_body["total"] == 1
    assert [item["id"] for item in filtered_body["items"]] == [copied_id]

    unfiltered = await asgi_client.get("/api/v1/agents")
    assert unfiltered.status_code == 200, unfiltered.text
    assert unfiltered.json()["total"] == 2
