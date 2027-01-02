"""Shared real-SQLite fixtures for Farna Agents API, service and MCP tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.models import Base
from farna.db.models.agent import Agent
from farna.db.models.audit_event import AuditEvent
from farna.db.models.mcp_server import McpServer
from farna.db.models.model_backend import ModelBackend
from farna.db.models.workspace import Workspace

_TABLES: tuple[str, ...] = (
    "organisations",
    "accounts",
    "workspaces",
    "agents",
    "agent_versions",
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
    "snippet_folders",
    "snippets",
    "snippet_versions",
    "tags",
    "snippet_tags",
    "mcp_servers",
    "secrets",
    "secret_ref_grandfathers",
    "model_backends",
    "parameter_schemas",
    "schemas",
    "schema_versions",
    "pipelines",
    "composite_templates",
    "audit_events",
    "audit_chain_heads",
)

ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")


async def create_test_engine() -> AsyncEngine:
    """Create an in-memory SQLite engine carrying the Farna Agents tables."""
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [Base.metadata.tables[name] for name in _TABLES]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    org = Base.metadata.tables["organisations"]
    account = Base.metadata.tables["accounts"]
    workspace = Base.metadata.tables["workspaces"]
    async with engine.begin() as conn:
        await conn.execute(
            org.insert().values(
                id=ORG_ID,
                name="Org",
                slug="org-farna-agents",
                settings_json={},
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await conn.execute(
            account.insert().values(
                id=ACCOUNT_ID,
                email="agent-tester@example.com",
                display_name="Agent Tester",
                password_hash="hash",
                auth_provider="local",
                active=True,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await conn.execute(
            workspace.insert().values(
                id=WORKSPACE_ID,
                organisation_id=ORG_ID,
                name="Default",
                visibility="org",
                created_by=ACCOUNT_ID,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
    return engine


def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Return an async session factory bound to the test engine."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def seed_workspace(session: AsyncSession, *, name: str = "Second", org_id: uuid.UUID = ORG_ID) -> Workspace:
    workspace = Workspace(
        id=uuid.uuid4(),
        organisation_id=org_id,
        name=name,
        visibility="org",
        created_by=ACCOUNT_ID,
    )
    session.add(workspace)
    await session.flush()
    return workspace


async def seed_agent(
    session: AsyncSession,
    *,
    name: str = "Reviewer",
    slug: str = "reviewer",
    kind: str = "harness",
    description: str = "Reviews changes and reports what could not be verified.",
    org_id: uuid.UUID = ORG_ID,
) -> Agent:
    """Insert one agent identity row."""
    agent = Agent(
        organisation_id=org_id,
        workspace_id=WORKSPACE_ID,
        visibility="org",
        account_id=ACCOUNT_ID,
        name=name,
        description=description,
        prompt_template="",
        kind=kind,
        slug=slug,
        required_environment_capabilities=[],
        connector_type_refs=[],
        retry_policy={},
        prompt_version_history=[],
    )
    session.add(agent)
    await session.flush()
    return agent


async def seed_model_backend(session: AsyncSession, *, org_id: uuid.UUID = ORG_ID) -> ModelBackend:
    """Insert a model backend row for agent create/update tests."""
    backend = ModelBackend(
        organisation_id=org_id,
        workspace_id=WORKSPACE_ID,
        name="stub-backend",
        display_name="Stub Backend",
        provider="openai",
        model_id="gpt-test",
        credentials_ciphertext=b"{}",
        default_params={},
        visibility="org",
        account_id=ACCOUNT_ID,
    )
    session.add(backend)
    await session.flush()
    return backend


async def seed_schema(session: AsyncSession, *, org_id: uuid.UUID = ORG_ID, name: str = "payload") -> Any:
    """Insert a schema plus its latest SchemaVersion row."""
    from farna.db.models.schema import Schema, SchemaVersion

    schema = Schema(
        organisation_id=org_id,
        workspace_id=WORKSPACE_ID,
        visibility="org",
        name=name,
        description="test schema",
        account_id=ACCOUNT_ID,
    )
    session.add(schema)
    await session.flush()
    version = SchemaVersion(
        organisation_id=org_id,
        schema_id=schema.id,
        version="latest",
        version_number=1,
        definition_json={"type": "object", "properties": {}},
        account_id=ACCOUNT_ID,
    )
    session.add(version)
    await session.flush()
    return schema


async def seed_mcp_server(
    session: AsyncSession,
    *,
    org_id: uuid.UUID = ORG_ID,
    approval_status: str = "approved",
    tools_hash: str | None = "a" * 64,
    transport: str = "stdio",
) -> McpServer:
    """Insert an MCP server registry row."""
    server = McpServer(
        organisation_id=org_id,
        name="contract-mcp",
        transport=transport,
        command="npx" if transport == "stdio" else None,
        endpoint=None if transport == "stdio" else "https://mcp.example.test/sse",
        declared_scopes=[],
        tools_json=[],
        tools_hash=tools_hash,
        approval_status=approval_status,
        visibility="org",
    )
    session.add(server)
    await session.flush()
    return server


async def seed_secret(session: AsyncSession, key: str, *, org_id: uuid.UUID = ORG_ID) -> None:
    """Insert one org vault secret row (value is never read by these surfaces)."""
    from farna.db.models.secret import Secret

    session.add(Secret(organisation_id=org_id, key=key, encrypted_value=b"ciphertext"))
    await session.flush()


async def audit_events_for(session: AsyncSession, *, event_type: str) -> list[AuditEvent]:
    """Read audit events of one type for the test org."""
    result = await session.execute(select(AuditEvent).where(AuditEvent.organisation_id == ORG_ID, AuditEvent.event_type == event_type).order_by(AuditEvent.created_at, AuditEvent.id))
    return list(result.scalars().all())
