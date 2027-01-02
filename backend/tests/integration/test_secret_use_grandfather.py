"""Real-Postgres integration tests for migration 0395 grandfather stamps and RLS."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from farna.core.secret_use import (
    SURFACE_AGENT_VERSION_SECRET_REF,
    SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR,
    SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
    SURFACE_PIPELINE_NODE_ENV_VAR,
    SURFACE_SNIPPET_VERSION_BODY,
    SecretBinding,
    SecretUseActor,
    SecretUseDenied,
    enforce_secret_use,
)
from farna.db.models.agent_version import AgentVersion, AgentVersionSecretRef
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.snippet import SnippetVersion
from tests.integration.conftest import _create_database, _drop_database, _with_database

pytestmark = pytest.mark.integration

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-00000000d001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-00000000d002")
_AGENT_ID = uuid.UUID("00000000-0000-0000-0000-00000000d003")
_VERSION_ID = uuid.UUID("00000000-0000-0000-0000-00000000d004")
_CHILD_VERSION_ID = uuid.UUID("00000000-0000-0000-0000-00000000d00e")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-00000000d005")
_TEMPLATE_ID = uuid.UUID("00000000-0000-0000-0000-00000000d006")
_PROFILE_ID = uuid.UUID("00000000-0000-0000-0000-00000000d007")
_SNIPPET_ID = uuid.UUID("00000000-0000-0000-0000-00000000d008")
_SNIPPET_VERSION_ID = uuid.UUID("00000000-0000-0000-0000-00000000d009")
_PRIMITIVE_ID = uuid.UUID("00000000-0000-0000-0000-00000000d00a")
_OPERATOR_KEY_ID = uuid.UUID("00000000-0000-0000-0000-00000000d00b")
_RESTRICTED_KEY_ID = uuid.UUID("00000000-0000-0000-0000-00000000d00c")


def _alembic_config(database_url: str) -> Config:
    config = Config(_BACKEND_ROOT / "alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    config.set_main_option("script_location", str(_BACKEND_ROOT / "src" / "farna" / "db" / "migrations"))
    config.config_file_name = None
    return config


def _run_alembic(database_url: str, revision: str) -> None:
    config = _alembic_config(database_url)
    with patch.dict(
        os.environ,
        {
            "DATABASE_URL": database_url,
            "DATABASE_ADMIN_URL": database_url,
        },
    ):
        command.upgrade(config, revision)


@pytest.fixture
def grandfather_db_url(migrated_db_url: str) -> Generator[str, None, None]:
    database = f"secret_use_grandfather_{uuid.uuid4().hex[:10]}"
    url = _with_database(migrated_db_url, database)
    asyncio.run(_create_database(migrated_db_url, database))
    try:
        yield url
    finally:
        asyncio.run(_drop_database(migrated_db_url, database))


@pytest.mark.asyncio
async def test_migration_0395_stamps_pre_existing_bindings_and_rls_isolates_them(grandfather_db_url: str) -> None:
    _run_alembic(grandfather_db_url, "0403_agent_version_remove_modes")
    engine = create_async_engine(grandfather_db_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    node = {"id": "node-1", "node_type": "sandbox_agent", "env_vars": {"API_KEY": "{{ secrets.PIPE_KEY }}"}}
    node_template = {"id": "node-t", "node_type": "sandbox_agent", "env_vars": {"API_KEY": "{{ secrets.TEMPLATE_KEY }}"}}
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)"),
                {"id": str(_ORG_ID), "n": "Secret Use Grandfather Org", "s": "secret-use-grandfather"},
            )
            await conn.execute(
                text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :e, :n, 'h', 'local', true)"),
                {"id": str(_ACCOUNT_ID), "e": "grandfather@example.test", "n": "Grandfather Tester"},
            )
            for key_id, name, lookup_prefix, hashed_secret, grants in (
                (_OPERATOR_KEY_ID, "existing-operator-key", "opkey001", "a" * 64, None),
                (_RESTRICTED_KEY_ID, "existing-restricted-key", "restr001", "b" * 64, "pipeline.list"),
            ):
                await conn.execute(
                    text("INSERT INTO org_api_keys (id, organisation_id, name, lookup_prefix, hashed_secret, role, account_id, grants, expires_at) VALUES (:id, :org, :name, :prefix, :hashed_secret, 'operator', :account, :grants, :expires_at)"),
                    {
                        "id": str(key_id),
                        "org": str(_ORG_ID),
                        "name": name,
                        "prefix": lookup_prefix,
                        "hashed_secret": hashed_secret,
                        "account": str(_ACCOUNT_ID),
                        "grants": grants,
                        "expires_at": datetime(2030, 1, 1, tzinfo=UTC),
                    },
                )
        async with factory() as session:
            # Raw insert: this test runs against the pre-0422 schema, before the
            # FAR-3808 workspace_id/visibility columns exist on agents.
            await session.execute(
                text(
                    "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, kind, slug, "
                    "required_environment_capabilities, connector_type_refs, retry_policy, prompt_version_history, "
                    "is_executable, prompt_always_visible) "
                    "VALUES (:id, :org, :acct, 'Grandfather Agent', '', 'harness', 'grandfather-agent', "
                    "'[]'::jsonb, '[]'::jsonb, '{}'::jsonb, '[]'::jsonb, true, false)"
                ),
                {"id": str(_AGENT_ID), "org": str(_ORG_ID), "acct": str(_ACCOUNT_ID)},
            )
            parent_version = AgentVersion(
                id=_VERSION_ID,
                organisation_id=_ORG_ID,
                agent_id=_AGENT_ID,
                version_no=1,
                status="draft",
                kind="harness",
            )
            session.add(parent_version)
            await session.flush()
            session.add(
                AgentVersionSecretRef(
                    organisation_id=_ORG_ID,
                    agent_version_id=_VERSION_ID,
                    env_var="OPENAI_API_KEY",
                    secret_key="secretref://AGENT_KEY",
                )
            )
            await session.flush()
            parent_version.status = "published"
            parent_version.harness = "opencode"
            parent_version.resolved_json = {}
            parent_version.resolved_digest = "a" * 64
            parent_version.bundle_text = "x"
            parent_version.bundle_digest = "b" * 64
            parent_version.published_at = datetime(2026, 1, 1, tzinfo=UTC)
            await session.flush()
            session.add(
                AgentVersion(
                    id=_CHILD_VERSION_ID,
                    organisation_id=_ORG_ID,
                    agent_id=_AGENT_ID,
                    version_no=2,
                    status="draft",
                    kind="harness",
                    parent_version_id=_VERSION_ID,
                )
            )
            # Raw insert: this test runs against the pre-0412 schema, whose
            # pipelines table predates the ORM's workspace_id column.
            await session.execute(
                text("INSERT INTO pipelines (id, organisation_id, account_id, name, graph_nodes_json, visibility) VALUES (:id, :org, :acct, :name, CAST(:graph AS json), 'org')"),
                {
                    "id": str(_PIPELINE_ID),
                    "org": str(_ORG_ID),
                    "acct": str(_ACCOUNT_ID),
                    "name": "grandfather-pipeline",
                    "graph": json.dumps([node]),
                },
            )
            # Raw insert: this test runs against the pre-0417 schema, before the
            # FAR-3679 workspace/visibility columns exist on composite_templates.
            await session.execute(
                text("INSERT INTO composite_templates (id, organisation_id, account_id, name, sub_pipeline_graph_json, parameter_ports_json, version) VALUES (:id, :org, :acct, :name, CAST(:graph AS jsonb), '[]'::jsonb, '1.0.0')"),
                {
                    "id": str(_TEMPLATE_ID),
                    "org": str(_ORG_ID),
                    "acct": str(_ACCOUNT_ID),
                    "name": "grandfather-template",
                    "graph": json.dumps({"nodes": [node_template], "edges": []}),
                },
            )
            # Raw insert: pre-0422 schema has no environment_profiles.workspace_id.
            await session.execute(
                text(
                    "INSERT INTO environment_profiles (id, organisation_id, account_id, name, provider_type, "
                    "capabilities_json, config_json, secret_refs_json, persistence_policy, status, visibility) "
                    "VALUES (:id, :org, :acct, 'grandfather-profile', 'e2b', '[]'::json, '{}'::json, "
                    "'[\"PROFILE_KEY\"]'::json, 'ephemeral', 'active', 'org')"
                ),
                {"id": str(_PROFILE_ID), "org": str(_ORG_ID), "acct": str(_ACCOUNT_ID)},
            )
            # Raw insert: this test runs against the pre-0422 schema, before the
            # FAR-3808 visibility/owner_team_id/workspace_id columns exist on snippets.
            await session.execute(
                text("INSERT INTO snippets (id, organisation_id, name, slug, kind) VALUES (:id, :org, :name, :slug, :kind)"),
                {
                    "id": str(_SNIPPET_ID),
                    "org": str(_ORG_ID),
                    "name": "Grandfather Snippet",
                    "slug": "grandfather-snippet",
                    "kind": "guidance",
                },
            )
            session.add(
                SnippetVersion(
                    id=_SNIPPET_VERSION_ID,
                    organisation_id=_ORG_ID,
                    snippet_id=_SNIPPET_ID,
                    version_no=1,
                    body="Use {{ secrets.SNIPPET_KEY }} here.",
                    body_sha256="a" * 64,
                    config_json={},
                )
            )
            session.add(
                LibraryPrimitive(
                    id=_PRIMITIVE_ID,
                    organisation_id=_ORG_ID,
                    source="local",
                    primitive_type="pipeline_template",
                    name="Grandfather Template",
                    slug="grandfather-template",
                    author="tester",
                    version="1.0",
                    tags=[],
                    content_json={"graph_nodes_json": [{"id": "lib-node", "env_vars": {"K": "{{ secrets.LIBRARY_KEY }}"}}]},
                    visibility="org",
                    account_id=_ACCOUNT_ID,
                )
            )
            await session.commit()
    finally:
        await engine.dispose()

    await asyncio.to_thread(_run_alembic, grandfather_db_url, "heads")

    engine = create_async_engine(grandfather_db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT surface, resource_id::text, target, secret_key FROM secret_ref_grandfathers WHERE organisation_id = :org ORDER BY surface, target"),
                    {"org": str(_ORG_ID)},
                )
            ).all()
        found = {(row[0], row[1], row[2], row[3]) for row in rows}
        assert found == {
            (SURFACE_AGENT_VERSION_SECRET_REF, str(_VERSION_ID), "OPENAI_API_KEY", "AGENT_KEY"),
            (SURFACE_AGENT_VERSION_SECRET_REF, str(_CHILD_VERSION_ID), "OPENAI_API_KEY", "AGENT_KEY"),
            (SURFACE_PIPELINE_NODE_ENV_VAR, str(_PIPELINE_ID), "node-1:API_KEY", "PIPE_KEY"),
            (SURFACE_COMPOSITE_TEMPLATE_NODE_ENV_VAR, str(_TEMPLATE_ID), "node-t:API_KEY", "TEMPLATE_KEY"),
            (SURFACE_ENVIRONMENT_PROFILE_SECRET_REF, str(_PROFILE_ID), "PROFILE_KEY", "PROFILE_KEY"),
            (SURFACE_SNIPPET_VERSION_BODY, str(_SNIPPET_VERSION_ID), "body:SNIPPET_KEY", "SNIPPET_KEY"),
            ("library_primitive_content", str(_PRIMITIVE_ID), "graph_nodes_json:lib-node:K", "LIBRARY_KEY"),
        }

        async with engine.connect() as conn:
            audit_rows = (
                await conn.execute(
                    text("SELECT resource_id::text, payload_json FROM audit_events WHERE organisation_id = :org AND event_type = 'secret_use_key_granted'"),
                    {"org": str(_ORG_ID)},
                )
            ).all()
        assert len(audit_rows) == 1
        assert audit_rows[0][0] == str(_OPERATOR_KEY_ID)
        audit_payload = audit_rows[0][1]
        assert audit_payload["secret_use_granted"] is True
        assert audit_payload["grants"] is None
        assert audit_payload["backfilled_by_migration"] == "0395_secret_use_grandfather"

        other_org = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)"),
                {"id": str(other_org), "n": "Other Org", "s": f"other-{other_org.hex[:8]}"},
            )
            await conn.execute(
                text("INSERT INTO secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key) VALUES (:org, 'pipeline_node_env_var', :rid, 'n:KEY', 'OTHER_KEY')"),
                {"org": str(other_org), "rid": str(uuid.uuid4())},
            )

        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET LOCAL ROLE farna_control_app"))
                await conn.execute(text("SELECT set_config('app.organisation_id', :org, true)"), {"org": str(_ORG_ID)})
                visible = (await conn.execute(text("SELECT count(*) FROM secret_ref_grandfathers"))).scalar_one()
                assert visible == 7
            async with conn.begin():
                await conn.execute(text("SET LOCAL ROLE farna_control_app"))
                await conn.execute(text("SELECT set_config('app.organisation_id', :org, true)"), {"org": str(other_org)})
                visible_other = (await conn.execute(text("SELECT count(*) FROM secret_ref_grandfathers"))).scalar_one()
                assert visible_other == 1
    finally:
        await engine.dispose()

    engine = create_async_engine(grandfather_db_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        non_holder = SecretUseActor(
            organisation_id=_ORG_ID,
            account_id=_ACCOUNT_ID,
            org_role="operator",
            key_grants=frozenset({"pipeline.graph.update"}),
            surface="rest",
            credential="api_key",
        )
        binding = SecretBinding(
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            target="node-1:API_KEY",
            secret_key="PIPE_KEY",
            node_id="node-1",
            delivery_digest="same",
        )
        async with factory() as session:
            async with session.begin():
                await session.execute(text("SELECT set_config('app.organisation_id', :org, true)"), {"org": str(_ORG_ID)})
                await enforce_secret_use(
                    session,
                    actor=non_holder,
                    surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                    operation="pipeline.graph.update",
                    resource_type="pipeline",
                    resource_id=_PIPELINE_ID,
                    incoming={binding},
                    stored={binding},
                )

                child_binding = SecretBinding(
                    surface=SURFACE_AGENT_VERSION_SECRET_REF,
                    target="OPENAI_API_KEY",
                    secret_key="AGENT_KEY",
                    node_id=None,
                    delivery_digest="same",
                )
                await enforce_secret_use(
                    session,
                    actor=non_holder,
                    surface=SURFACE_AGENT_VERSION_SECRET_REF,
                    operation="agent_version.update",
                    resource_type="agent_version",
                    resource_id=_CHILD_VERSION_ID,
                    incoming={child_binding},
                    stored={child_binding},
                )

            async def _attempt_new_key() -> None:
                async with session.begin():
                    await session.execute(text("SELECT set_config('app.organisation_id', :org, true)"), {"org": str(_ORG_ID)})
                    await enforce_secret_use(
                        session,
                        actor=non_holder,
                        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                        operation="pipeline.graph.update",
                        resource_type="pipeline",
                        resource_id=_PIPELINE_ID,
                        incoming={SecretBinding(surface=SURFACE_PIPELINE_NODE_ENV_VAR, target="node-1:API_KEY", secret_key="NEW_KEY", node_id="node-1", delivery_digest="same")},
                        stored={binding},
                    )

            with pytest.raises(SecretUseDenied):
                await _attempt_new_key()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_migration_0395_cycle_guard_handles_cyclic_agent_version_parent_chain(
    grandfather_db_url: str,
) -> None:
    _run_alembic(grandfather_db_url, "0403_agent_version_remove_modes")
    engine = create_async_engine(grandfather_db_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    parent_a = uuid.uuid4()
    parent_b = uuid.uuid4()
    cycle_org = uuid.uuid4()
    cycle_account = uuid.uuid4()
    cycle_agent = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :n, :s, '{}'::json)"),
                {"id": str(cycle_org), "n": "Cycle Org", "s": f"cycle-{cycle_org.hex[:8]}"},
            )
            await conn.execute(
                text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :e, :n, 'h', 'local', true)"),
                {"id": str(cycle_account), "e": "cycle@example.test", "n": "Cycle Tester"},
            )
            await conn.execute(text("ALTER TABLE public.agent_versions DISABLE TRIGGER USER"))
            await conn.execute(text("ALTER TABLE public.agent_version_secret_refs DISABLE TRIGGER USER"))
        async with factory() as session:
            # Raw insert: this test runs against the pre-0422 schema, before the
            # FAR-3808 workspace_id/visibility columns exist on agents.
            await session.execute(
                text(
                    "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, kind, slug, "
                    "required_environment_capabilities, connector_type_refs, retry_policy, prompt_version_history, "
                    "is_executable, prompt_always_visible) "
                    "VALUES (:id, :org, :acct, 'Cycle Agent', '', 'harness', 'cycle-agent', "
                    "'[]'::jsonb, '[]'::jsonb, '{}'::jsonb, '[]'::jsonb, true, false)"
                ),
                {"id": str(cycle_agent), "org": str(cycle_org), "acct": str(cycle_account)},
            )
            session.add(
                AgentVersion(
                    id=parent_a,
                    organisation_id=cycle_org,
                    agent_id=cycle_agent,
                    version_no=1,
                    status="draft",
                    kind="harness",
                )
            )
            await session.flush()
            session.add(
                AgentVersion(
                    id=parent_b,
                    organisation_id=cycle_org,
                    agent_id=cycle_agent,
                    version_no=2,
                    status="draft",
                    kind="harness",
                    parent_version_id=parent_a,
                )
            )
            await session.flush()
            parent_row = await session.get(AgentVersion, parent_a)
            assert parent_row is not None
            parent_row.parent_version_id = parent_b
            session.add(
                AgentVersionSecretRef(
                    organisation_id=cycle_org,
                    agent_version_id=parent_a,
                    env_var="CYCLE_KEY",
                    secret_key="secretref://CYCLE_KEY",
                )
            )
            await session.commit()
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE public.agent_versions ENABLE TRIGGER USER"))
            await conn.execute(text("ALTER TABLE public.agent_version_secret_refs ENABLE TRIGGER USER"))
    finally:
        await engine.dispose()

    await asyncio.to_thread(_run_alembic, grandfather_db_url, "heads")

    engine = create_async_engine(grandfather_db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT resource_id::text, target, secret_key FROM secret_ref_grandfathers WHERE organisation_id = :org AND surface = 'agent_version_secret_ref' ORDER BY resource_id"),
                    {"org": str(cycle_org)},
                )
            ).all()
        assert {(row[0], row[1], row[2]) for row in rows} == {
            (str(parent_a), "CYCLE_KEY", "CYCLE_KEY"),
            (str(parent_b), "CYCLE_KEY", "CYCLE_KEY"),
        }
    finally:
        await engine.dispose()
