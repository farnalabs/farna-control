"""FAR-3513 - Farna Agents schema models, constraints and migration metadata."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from farna.db import tenant_scope
from farna.db.models import (
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
    Base,
    Snippet,
    SnippetFolder,
    SnippetTag,
    SnippetVersion,
    Tag,
)
from farna.migration_gate import classify_file, classify_stop
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_NEW_TABLES = (
    "snippet_folders",
    "snippets",
    "snippet_versions",
    "tags",
    "snippet_tags",
    "agent_versions",
    "agent_version_snippets",
    "agent_version_files",
    "agent_version_mcp_servers",
    "agent_version_secret_refs",
)

_FIXTURE_TABLES = (
    "organisations",
    "accounts",
    "model_backends",
    "parameter_schemas",
    "schemas",
    "schema_versions",
    "mcp_servers",
    "agents",
    *_NEW_TABLES,
)

_MIGRATION_PATH = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0399_farna_agent_schema.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0399_farna_agent_schema", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [Base.metadata.tables[name] for name in _FIXTURE_TABLES]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield engine
    await engine.dispose()


async def _seed_org_and_account(conn: AsyncConnection) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    await conn.execute(Base.metadata.tables["organisations"].insert().values(id=org_id, name="Org", slug=f"org-{org_id.hex[:8]}", settings_json={}))
    await conn.execute(
        Base.metadata.tables["accounts"]
        .insert()
        .values(
            id=account_id,
            email=f"user-{account_id.hex[:8]}@example.com",
            display_name="User",
            password_hash="hash",
            auth_provider="local",
            active=True,
        )
    )
    return org_id, account_id


async def _seed_agent(conn: AsyncConnection, org_id: uuid.UUID, account_id: uuid.UUID, slug: str | None) -> uuid.UUID:
    agent_id = uuid.uuid4()
    await conn.execute(
        Base.metadata.tables["agents"]
        .insert()
        .values(
            id=agent_id,
            organisation_id=org_id,
            account_id=account_id,
            name=f"Agent {agent_id.hex[:6]}",
            prompt_template="prompt",
            slug=slug,
        )
    )
    return agent_id


async def _seed_snippet(conn: AsyncConnection, org_id: uuid.UUID, slug: str, *, deleted: bool = False) -> uuid.UUID:
    snippet_id = uuid.uuid4()
    values: dict[str, object] = {
        "id": snippet_id,
        "organisation_id": org_id,
        "name": f"Snippet {snippet_id.hex[:6]}",
        "slug": slug,
        "kind": "guidance",
    }
    if deleted:
        values["deleted_at"] = datetime(2026, 1, 1, tzinfo=UTC)
    await conn.execute(Base.metadata.tables["snippets"].insert().values(**values))
    return snippet_id


async def _seed_snippet_version(conn: AsyncConnection, org_id: uuid.UUID, snippet_id: uuid.UUID, version_no: int = 1) -> uuid.UUID:
    version_id = uuid.uuid4()
    await conn.execute(
        Base.metadata.tables["snippet_versions"]
        .insert()
        .values(
            id=version_id,
            organisation_id=org_id,
            snippet_id=snippet_id,
            version_no=version_no,
            body="body",
            body_sha256="a" * 64,
            config_json={},
        )
    )
    return version_id


async def _seed_agent_version(
    conn: AsyncConnection,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    version_no: int = 1,
    *,
    status: str = "draft",
) -> uuid.UUID:
    version_id = uuid.uuid4()
    values: dict[str, object] = {
        "id": version_id,
        "organisation_id": org_id,
        "agent_id": agent_id,
        "version_no": version_no,
        "status": status,
        "kind": "inline_llm",
        "source": "authored",
        "required_environment_capabilities": [],
        "permissions_json": {},
    }
    if status != "draft":
        values.update(
            resolved_json={},
            resolved_digest="b" * 64,
            bundle_text="{}",
            bundle_digest="c" * 64,
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    await conn.execute(Base.metadata.tables["agent_versions"].insert().values(**values))
    return version_id


def test_models_are_registered_and_exported() -> None:
    import farna.db.models as models

    expected = {
        "AgentVersion": AgentVersion,
        "AgentVersionFile": AgentVersionFile,
        "AgentVersionMcpServer": AgentVersionMcpServer,
        "AgentVersionSecretRef": AgentVersionSecretRef,
        "AgentVersionSnippet": AgentVersionSnippet,
        "Snippet": Snippet,
        "SnippetFolder": SnippetFolder,
        "SnippetTag": SnippetTag,
        "SnippetVersion": SnippetVersion,
        "Tag": Tag,
    }
    for name, model in expected.items():
        assert Base.metadata.tables[model.__tablename__] is model.__table__
        assert getattr(models, name) is model
        assert name in models.__all__


def test_new_tables_are_declared_org_global_in_tenant_scope() -> None:
    for table in _NEW_TABLES:
        assert tenant_scope.scope_of(table) is tenant_scope.TenantScope.ORG_GLOBAL
        assert len(tenant_scope.justification_of(table)) >= 40


def test_migration_declares_identity_and_parent() -> None:
    module = _load_migration()
    assert module.revision == "0399_farna_agent_schema"
    assert module.down_revision == "0398_pipeline_config_json"
    assert tuple(module._NEW_TABLES) == _NEW_TABLES


def test_migration_passes_the_expand_only_gate() -> None:
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_migration_keeps_a_single_linear_head() -> None:
    head = assert_single_linear_head(script_directory())
    assert isinstance(head, str)
    assert head


def test_migration_carries_rls_guards_and_immutability_triggers() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation" in source
    assert "agent_versions_immutable" in source
    assert "snippet_versions_immutable" in source
    assert "snippet_folders_no_cycle" in source
    assert "agent_version_child_write_once" in source
    assert "uq_agents_id_organisation_id" in source
    assert "uq_mcp_servers_id_organisation_id" in source


async def test_snippet_folder_live_name_is_unique_per_parent_case_insensitively(db: AsyncEngine) -> None:
    workspace_id = uuid.uuid4()
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        folder_id = uuid.uuid4()
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=folder_id, organisation_id=org_id, workspace_id=workspace_id, name="Docs", parent_id=None))
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=workspace_id, name="docs", parent_id=None))
    async with db.begin() as conn:
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=workspace_id, name="docs", parent_id=folder_id))


async def test_snippet_folder_name_uniqueness_is_scoped_to_a_workspace(db: AsyncEngine) -> None:
    first_workspace, second_workspace = uuid.uuid4(), uuid.uuid4()
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=first_workspace, name="Reports"))
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=second_workspace, name="Reports"))
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=second_workspace, name="reports"))


async def test_soft_deleted_snippet_folder_does_not_block_name_reuse(db: AsyncEngine) -> None:
    workspace_id = uuid.uuid4()
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=workspace_id, name="Docs", deleted_at=datetime(2026, 1, 1, tzinfo=UTC)))
        await conn.execute(Base.metadata.tables["snippet_folders"].insert().values(id=uuid.uuid4(), organisation_id=org_id, workspace_id=workspace_id, name="docs"))
    async with db.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM snippet_folders WHERE organisation_id = :oid"),
                {"oid": org_id.hex},
            )
        ).scalar_one()
    assert count == 2


async def test_live_snippet_slug_is_unique_per_org_and_reusable_after_soft_delete(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        await _seed_snippet(conn, org_id, "python-review", deleted=True)
        await _seed_snippet(conn, org_id, "python-review")
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await _seed_snippet(conn, org_id, "python-review")


async def test_agent_null_slugs_allowed(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        await _seed_agent(conn, org_id, account_id, None)
        await _seed_agent(conn, org_id, account_id, None)
    async with db.connect() as conn:
        count = (
            await conn.execute(
                text("SELECT count(*) FROM agents WHERE organisation_id = :oid AND slug IS NULL"),
                {"oid": org_id.hex},
            )
        ).scalar_one()
    assert count == 2


async def test_agent_slug_is_unique_among_live_rows(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        first_agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await _seed_agent(conn, org_id, account_id, "reviewer")
    async with db.begin() as conn:
        agents_table = Base.metadata.tables["agents"]
        await conn.execute(agents_table.update().where(agents_table.c.id == first_agent_id).values(deleted_at=datetime(2026, 1, 1, tzinfo=UTC)))
        await _seed_agent(conn, org_id, account_id, "reviewer")
    async with db.connect() as conn:
        live_count = (
            await conn.execute(
                text("SELECT count(*) FROM agents WHERE organisation_id = :oid AND slug = 'reviewer' AND deleted_at IS NULL"),
                {"oid": org_id.hex},
            )
        ).scalar_one()
    assert live_count == 1


async def test_snippet_kind_check_rejects_unknown_value(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables["snippets"].insert().values(id=uuid.uuid4(), organisation_id=org_id, name="Bad", slug="bad", kind="tooling"))


@pytest.mark.parametrize(
    ("table_name", "row"),
    [
        ("snippet_folders", {"name": ""}),
        ("snippets", {"name": "", "slug": "empty-name", "kind": "role"}),
        ("tags", {"name": ""}),
    ],
)
async def test_empty_name_is_rejected_by_check_constraint(db: AsyncEngine, table_name: str, row: dict[str, object]) -> None:
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables[table_name].insert().values(id=uuid.uuid4(), organisation_id=org_id, **row))


async def test_snippet_version_number_is_unique_per_snippet(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        snippet_id = await _seed_snippet(conn, org_id, "review")
        await _seed_snippet_version(conn, org_id, snippet_id, 1)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await _seed_snippet_version(conn, org_id, snippet_id, 1)


async def test_tag_name_is_unique_per_org_and_snippet_tag_pair_is_unique(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, _account_id = await _seed_org_and_account(conn)
        tag_id = uuid.uuid4()
        await conn.execute(Base.metadata.tables["tags"].insert().values(id=tag_id, organisation_id=org_id, name="python"))
        snippet_id = await _seed_snippet(conn, org_id, "tagged")
        await conn.execute(Base.metadata.tables["snippet_tags"].insert().values(id=uuid.uuid4(), organisation_id=org_id, snippet_id=snippet_id, tag_id=tag_id))
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables["tags"].insert().values(id=uuid.uuid4(), organisation_id=org_id, name="python"))
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(Base.metadata.tables["snippet_tags"].insert().values(id=uuid.uuid4(), organisation_id=org_id, snippet_id=snippet_id, tag_id=tag_id))


async def test_agent_version_number_is_unique_per_agent_and_org(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        await _seed_agent_version(conn, org_id, agent_id, 1)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await _seed_agent_version(conn, org_id, agent_id, 1)


async def test_published_agent_version_requires_digest_artifacts(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_versions"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_id=agent_id,
                    version_no=1,
                    status="published",
                    kind="inline_llm",
                    source="authored",
                    required_environment_capabilities=[],
                    permissions_json={},
                )
            )


async def test_agent_version_checks_reject_self_parent_and_inline_harness(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = uuid.uuid4()
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_versions"]
                .insert()
                .values(
                    id=version_id,
                    organisation_id=org_id,
                    agent_id=agent_id,
                    version_no=1,
                    status="draft",
                    kind="inline_llm",
                    source="authored",
                    parent_version_id=version_id,
                    required_environment_capabilities=[],
                    permissions_json={},
                )
            )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_versions"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_id=agent_id,
                    version_no=2,
                    status="draft",
                    kind="inline_llm",
                    source="authored",
                    harness="opencodev1",
                    required_environment_capabilities=[],
                    permissions_json={},
                )
            )


async def test_agent_version_file_path_is_case_insensitively_unique_per_version(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        other_version_id = await _seed_agent_version(conn, org_id, agent_id, 2)
        await conn.execute(
            Base.metadata.tables["agent_version_files"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                path="skill/demo/SKILL.md",
                content="body",
                sha256="d" * 64,
            )
        )
        await conn.execute(
            Base.metadata.tables["agent_version_files"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=other_version_id,
                path="skill/demo/SKILL.md",
                content="body",
                sha256="d" * 64,
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_files"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    path="SKILL/DEMO/skill.md",
                    content="body",
                    sha256="d" * 64,
                )
            )


async def test_agent_version_file_path_shape_check_rejects_traversal(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
    for bad_path in ("/absolute", "../escape", "a/../b", "a/..", "a/./b", "dir./x", "file.", "a/.. /b", "..\\escape", "a\\..\\b", "C:\\file", "C:/file", "\\\\host\\share", "~/file"):
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await conn.execute(
                    Base.metadata.tables["agent_version_files"]
                    .insert()
                    .values(
                        id=uuid.uuid4(),
                        organisation_id=org_id,
                        agent_version_id=version_id,
                        path=bad_path,
                        content="body",
                        sha256="d" * 64,
                    )
                )


async def test_agent_version_snippet_override_and_remove_are_unique_per_target_key(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        snippet_id = await _seed_snippet(conn, org_id, "review")
        snippet_version_id = await _seed_snippet_version(conn, org_id, snippet_id, 1)
        await conn.execute(
            Base.metadata.tables["agent_version_snippets"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                snippet_version_id=snippet_version_id,
                mode="override",
                target_key="role.primary",
                ordinal=0,
            )
        )
        await conn.execute(
            Base.metadata.tables["agent_version_snippets"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                snippet_version_id=snippet_version_id,
                mode="include",
                target_key="role.primary",
                ordinal=1,
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_snippets"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    snippet_version_id=snippet_version_id,
                    mode="remove",
                    target_key="role.primary",
                    ordinal=2,
                )
            )


async def test_agent_version_snippet_ordinal_is_unique_per_version(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        snippet_id = await _seed_snippet(conn, org_id, "review")
        snippet_version_id = await _seed_snippet_version(conn, org_id, snippet_id, 1)
        await conn.execute(
            Base.metadata.tables["agent_version_snippets"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                snippet_version_id=snippet_version_id,
                mode="include",
                target_key="role.one",
                ordinal=0,
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_snippets"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    snippet_version_id=snippet_version_id,
                    mode="include",
                    target_key="role.two",
                    ordinal=0,
                )
            )


async def test_agent_version_mcp_server_pair_is_unique(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        server_id = uuid.uuid4()
        await conn.execute(
            Base.metadata.tables["mcp_servers"]
            .insert()
            .values(
                id=server_id,
                organisation_id=org_id,
                name="Server",
                transport="http",
                endpoint="https://example.com/mcp",
                declared_scopes=[],
                tools_json=[],
                approval_status="approved",
                visibility="org",
            )
        )
        await conn.execute(
            Base.metadata.tables["agent_version_mcp_servers"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                mcp_server_id=server_id,
                tools_hash="e" * 64,
                allowed_tools_json=["read"],
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_mcp_servers"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    mcp_server_id=server_id,
                )
            )


async def test_agent_version_secret_ref_accepts_reference_and_rejects_literal(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        await conn.execute(
            Base.metadata.tables["agent_version_secret_refs"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                env_var="OPENAI_API_KEY",
                secret_key="secretref://openai-key",
                purpose="model",
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_secret_refs"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    env_var="OTHER_KEY",
                    secret_key="sk-live-literal-secret",
                )
            )


async def test_agent_version_secret_ref_env_var_is_unique_per_version(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        await conn.execute(
            Base.metadata.tables["agent_version_secret_refs"]
            .insert()
            .values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                env_var="OPENAI_API_KEY",
                secret_key="secretref://openai-key",
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_secret_refs"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    env_var="OPENAI_API_KEY",
                    secret_key="secretref://other-key",
                )
            )


def test_composite_fk_columns_are_declared_on_models() -> None:
    agent_versions = Base.metadata.tables["agent_versions"]
    fk_columns = {tuple(column.name for column in constraint.columns) for constraint in agent_versions.foreign_key_constraints}
    assert ("agent_id", "organisation_id") in fk_columns
    assert ("parent_version_id", "organisation_id") in fk_columns
    assert ("input_schema_id", "input_schema_version", "organisation_id") in fk_columns
    assert ("output_schema_id", "output_schema_version", "organisation_id") in fk_columns
    agent_version_files = Base.metadata.tables["agent_version_files"]
    file_fk_columns = {tuple(column.name for column in constraint.columns) for constraint in agent_version_files.foreign_key_constraints}
    assert ("agent_version_id", "organisation_id") in file_fk_columns
    mcp_links = Base.metadata.tables["agent_version_mcp_servers"]
    mcp_fk_columns = {tuple(column.name for column in constraint.columns) for constraint in mcp_links.foreign_key_constraints}
    assert ("agent_version_id", "organisation_id") in mcp_fk_columns
    assert ("mcp_server_id", "organisation_id") in mcp_fk_columns
    mcp_server_fks = {constraint.name for constraint in mcp_links.foreign_key_constraints}
    assert "fk_agent_version_mcp_servers_server" in mcp_server_fks


def test_unique_indexes_exist_in_metadata() -> None:
    agent_indexes = {index.name for index in Base.metadata.tables["agents"].indexes}
    assert "uq_agents_id_organisation_id" in agent_indexes
    assert "uq_agents_org_slug_live" in agent_indexes
    mcp_server_indexes = {index.name for index in Base.metadata.tables["mcp_servers"].indexes}
    assert "uq_mcp_servers_id_organisation_id" in mcp_server_indexes
    snippet_indexes = {index.name for index in Base.metadata.tables["snippets"].indexes}
    assert "uq_snippets_org_slug_live" in snippet_indexes
    folder_indexes = {index.name for index in Base.metadata.tables["snippet_folders"].indexes}
    assert "uq_snippet_folders_live_name" in folder_indexes
    live_name_columns = [str(expr) for expr in next(index for index in Base.metadata.tables["snippet_folders"].indexes if index.name == "uq_snippet_folders_live_name").expressions]
    assert "workspace_id" in live_name_columns
    file_indexes = {index.name for index in Base.metadata.tables["agent_version_files"].indexes}
    assert "uq_agent_version_files_version_path" in file_indexes
    version_indexes = {index.name for index in Base.metadata.tables["agent_versions"].indexes}
    assert "ix_agent_versions_parent_version_id" in version_indexes
    assert "ix_agent_versions_model_backend_id" in version_indexes
    assert "ix_agent_versions_parameter_schema_id" in version_indexes
    assert "ix_agent_versions_input_schema_pin" in version_indexes
    assert "ix_agent_versions_output_schema_pin" in version_indexes
    assert "ix_agent_versions_created_by" in version_indexes
    assert "ix_agent_versions_published_by" in version_indexes
    snippet_version_indexes = {index.name for index in Base.metadata.tables["snippet_versions"].indexes}
    assert "ix_snippet_versions_created_by" in snippet_version_indexes


async def test_agents_identity_columns_exist(db: AsyncEngine) -> None:
    async with db.connect() as conn:
        columns = {row[1] for row in (await conn.execute(text("PRAGMA table_info(agents)"))).fetchall()}
    assert {"slug", "kind", "current_version_id"} <= columns


async def test_agent_kind_check_rejects_null(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO agents (id, organisation_id, account_id, name, prompt_template, is_executable, "
                    "prompt_always_visible, prompt_version_history, connector_type_refs, "
                    "required_environment_capabilities, retry_policy, kind) "
                    "VALUES (:id, :oid, :aid, 'Null kind', 'prompt', 1, 0, '[]', '[]', '[]', '{}', NULL)"
                ),
                {"id": uuid.uuid4().hex, "oid": org_id.hex, "aid": account_id.hex},
            )


async def test_agent_kind_check_rejects_invalid_value(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agents"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    account_id=account_id,
                    name="Bad kind",
                    prompt_template="prompt",
                    kind="other",
                )
            )


async def test_published_harness_agent_version_requires_harness(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "harness-agent")
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_versions"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_id=agent_id,
                    version_no=1,
                    status="published",
                    kind="harness",
                    source="authored",
                    harness=None,
                    required_environment_capabilities=[],
                    permissions_json={},
                    resolved_json={},
                    resolved_digest="b" * 64,
                    bundle_text="{}",
                    bundle_digest="c" * 64,
                    published_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )


async def test_agent_version_schema_pair_check_rejects_half_specified(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "pair-check")
    half_specs = (
        {"input_schema_id": uuid.uuid4()},
        {"input_schema_version": "1"},
        {"output_schema_id": uuid.uuid4()},
        {"output_schema_version": "1"},
    )
    for spec in half_specs:
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await conn.execute(
                    Base.metadata.tables["agent_versions"]
                    .insert()
                    .values(
                        id=uuid.uuid4(),
                        organisation_id=org_id,
                        agent_id=agent_id,
                        version_no=1,
                        status="draft",
                        kind="inline_llm",
                        source="authored",
                        required_environment_capabilities=[],
                        permissions_json={},
                        **spec,
                    )
                )


_REMOVE_MODE_MIGRATION_PATH = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0403_agent_version_remove_modes.py"


def test_remove_mode_migration_metadata_and_gate() -> None:
    spec = importlib.util.spec_from_file_location("migration_0403_agent_version_remove_modes", _REMOVE_MODE_MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0403_agent_version_remove_modes"
    assert module.down_revision == "0394_agent_bundle_grants"
    assert not classify_file(_REMOVE_MODE_MIGRATION_PATH)
    assert classify_stop(_REMOVE_MODE_MIGRATION_PATH) is None
    assert assert_single_linear_head(script_directory()) == "0423_definition_workspace_scope_remainder"


async def test_remove_mode_columns_accept_null_payloads_and_reject_missing_include_payloads(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        org_id, account_id = await _seed_org_and_account(conn)
        agent_id = await _seed_agent(conn, org_id, account_id, "reviewer")
        version_id = await _seed_agent_version(conn, org_id, agent_id, 1)
        mcp_id = uuid.uuid4()
        await conn.execute(
            Base.metadata.tables["mcp_servers"]
            .insert()
            .values(
                id=mcp_id,
                organisation_id=org_id,
                name="mcp",
                transport="stdio",
                command="cmd",
                approval_status="approved",
                tools_hash=None,
            )
        )
        file_table = Base.metadata.tables["agent_version_files"]
        await conn.execute(
            file_table.insert().values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                path="skill/remove/SKILL.md",
                mode="remove",
            )
        )
        await conn.execute(
            file_table.insert().values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                path="skill/keep/SKILL.md",
                mode="include",
                content="Body",
                sha256="d" * 64,
            )
        )
        await conn.execute(Base.metadata.tables["agent_version_mcp_servers"].insert().values(id=uuid.uuid4(), organisation_id=org_id, agent_version_id=version_id, mcp_server_id=mcp_id, mode="remove"))
        secret_table = Base.metadata.tables["agent_version_secret_refs"]
        await conn.execute(
            secret_table.insert().values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                env_var="REMOVED_KEY",
                mode="remove",
            )
        )
        await conn.execute(
            secret_table.insert().values(
                id=uuid.uuid4(),
                organisation_id=org_id,
                agent_version_id=version_id,
                env_var="KEPT_KEY",
                mode="include",
                secret_key="secretref://KEPT_KEY",
            )
        )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_files"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    path="skill/missing/SKILL.md",
                    mode="include",
                )
            )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_files"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    path="skill/bad/SKILL.md",
                    mode="bogus",
                    content="Body",
                    sha256="d" * 64,
                )
            )
    with pytest.raises(IntegrityError):
        async with db.begin() as conn:
            await conn.execute(
                Base.metadata.tables["agent_version_secret_refs"]
                .insert()
                .values(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    agent_version_id=version_id,
                    env_var="MISSING_KEY",
                    mode="include",
                )
            )
