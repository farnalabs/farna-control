"""Unit tests for portable agent-version/snippet transfer (FAR-3531).

Uses the real in-memory SQLite Farna Agents schema (no Docker) to prove
export projection and import materialisation of versioned agents, pinned
snippet definitions, files, MCP references and reference-only secret bindings.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from farna.auth.permissions import PermissionDenied
from farna.core import agent_version_service as avs
from farna.core.agent_snippet_service import create_snippet_service
from farna.core.agent_version_transfer import (
    ensure_imported_agent_slug,
    export_agent_version_fields,
    is_versioned_agent_entry,
    materialize_agent_version,
    plan_agent_version_import,
)
from farna.core.secret_use import SecretUseActor
from farna.db.crud.agent_errors import AgentValidationError
from farna.db.models.agent_version import (
    AgentVersion,
    AgentVersionFile,
    AgentVersionMcpServer,
    AgentVersionSecretRef,
    AgentVersionSnippet,
)
from farna.db.models.snippet import Snippet, SnippetVersion
from farna.settings import get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    WORKSPACE_ID,
    create_test_engine,
    seed_agent,
    seed_mcp_server,
    seed_secret,
    session_factory,
)

TOOLS_HASH = "a" * 64
ADMIN_SECRET_ACTOR = SecretUseActor(organisation_id=ORG_ID, account_id=ACCOUNT_ID, org_role="admin")
ROLE_BODY = "You review changes carefully.\n"
GUIDANCE_BODY = "Prefer small reversible changes.\n"
SKILL_FILE = "---\nkind: skill\nid: review\ndescription: Review changes.\n---\n\nRead the diff.\n"


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    test_engine = await create_test_engine()
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "model-management.json"
    path.write_text('{"classes": {"builder": {"model": "gpt-test"}}}', encoding="utf-8")
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


def _ad(**overrides: Any) -> dict[str, Any]:
    ad: dict[str, Any] = {
        "kind": "harness",
        "agent_version": 2,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "slug": "harness-reviewer",
        "harness": "opencodev1",
        "model_class": "builder",
        "prompt_template": "Review the change.",
        "agent_commands": ["opencode run --model {{ model }}"],
        "token_budget": 1000,
        "schema_profile": "verbatim",
        "required_environment_capabilities": ["harness:opencodev1"],
        "permissions_json": {"read": "allow", "edit": "ask"},
        "snippets": [
            {"slug": "review-role", "kind": "role", "version": 1, "name": "Review Role", "body": ROLE_BODY, "config_json": {}},
            {"slug": "review-guidance", "kind": "guidance", "version": 1, "name": "Review Guidance", "body": GUIDANCE_BODY, "config_json": {}},
        ],
        "snippet_refs": [
            {"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role", "ordinal": 0},
            {"slug": "review-guidance", "version": 1, "mode": "include", "target_key": "review-guidance", "ordinal": 1},
        ],
        "files": [{"path": "skill/review/SKILL.md", "mode": "include", "content": SKILL_FILE}],
        "mcp_servers": [],
        "secret_refs": [],
    }
    ad.update(overrides)
    return ad


@pytest_asyncio.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = session_factory(engine)
    async with factory() as s, s.begin():
        yield s


async def test_materialize_publishes_harness_version_and_exports_portable_fields(
    session: AsyncSession,
    registry: None,
) -> None:
    server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
    await seed_secret(session, "API_KEY")
    agent = await seed_agent(session, name="Reviewer", slug="reviewer", kind="harness")
    ad = _ad(
        mcp_servers=[{"mcp_server_id": str(server.id), "mode": "include", "tools_hash": TOOLS_HASH, "allowed_tools": ["read"]}],
        secret_refs=[{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY", "purpose": "model"}],
        resolved_agent_fields={"kind": "harness"},
    )
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=ad,
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
        secret_use_actor=ADMIN_SECRET_ACTOR,
    )
    assert version is not None
    assert version.status == "published"
    assert version.version_no == 2
    assert agent.current_version_id == version.id
    assert agent.slug == "harness-reviewer"
    rows = list((await session.execute(select(SnippetVersion))).scalars())
    assert len(rows) == 2
    snippets = list((await session.execute(select(Snippet))).scalars())
    assert {item.slug for item in snippets} == {"review-role", "review-guidance"}
    assert list((await session.execute(select(AgentVersionFile))).scalars())
    assert list((await session.execute(select(AgentVersionMcpServer))).scalars())
    assert list((await session.execute(select(AgentVersionSecretRef))).scalars())
    assert list((await session.execute(select(AgentVersionSnippet))).scalars())

    fields = await export_agent_version_fields(session, agent, version, [], [])
    assert fields["kind"] == "harness"
    assert fields["agent_version"] == 2
    assert fields["agent_version_source"] == "library"
    assert fields["agent_version_status"] == "published"
    assert fields["harness"] == "opencodev1"
    assert fields["model_class"] == "builder"
    assert fields["prompt_template"] == "Review the change."
    assert fields["token_budget"] == 1000
    assert fields["agent_commands"] == ["opencode run --model {{ model }}"]
    assert fields["permissions_json"] == {"read": "allow", "edit": "ask"}
    assert fields["files"][0]["path"] == "skill/review/SKILL.md"
    assert fields["mcp_servers"][0]["mcp_server_name"] == "contract-mcp"
    assert fields["secret_refs"][0]["secret_key"] == "secretref://API_KEY"
    assert "encrypted" not in str(fields)
    assert {item["slug"] for item in fields["snippets"]} == {"review-role", "review-guidance"}
    assert fields["snippet_refs"][0]["slug"] == "review-role"


async def test_export_direct_children_fallback_covers_draft_rows(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    agent = await seed_agent(session, name="Draft Agent", slug="draft-agent", kind="harness")
    ad = _ad(
        agent_version=1,
        agent_version_status="draft",
        snippet_refs=[
            {"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role", "ordinal": 0},
        ],
        snippets=[{"slug": "review-role", "kind": "role", "version": 1, "body": ROLE_BODY, "config_json": {}}],
        secret_refs=[{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY", "purpose": "model"}],
    )
    warnings: list[str] = []
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=ad,
        resolved_agent_fields={"kind": "harness"},
        warnings=warnings,
        secret_use_allowed=True,
    )
    assert version is not None
    assert version.status == "draft"
    assert agent.current_version_id is None
    assert any("imported as a draft" in warning for warning in warnings)
    refs = list((await session.execute(select(AgentVersionSnippet).where(AgentVersionSnippet.agent_version_id == version.id))).scalars())
    snippet_version = (await session.execute(select(SnippetVersion))).scalars().first()
    assert snippet_version is not None
    snippets = [
        {
            "snippet_version_id": str(snippet_version.id),
            "slug": "review-role",
            "kind": "role",
            "version": 1,
            "body": ROLE_BODY,
            "config_json": {},
        }
    ]
    fields = await export_agent_version_fields(session, agent, version, refs, snippets)
    assert fields["agent_version_status"] == "draft"
    assert fields["snippet_refs"][0]["slug"] == "review-role"
    assert fields["snippets"][0]["body"] == ROLE_BODY
    assert fields["files"][0]["path"] == "skill/review/SKILL.md"
    assert fields["secret_refs"][0]["secret_key"] == "secretref://API_KEY"


async def test_plan_does_not_create_rows_and_reuses_immutable_snippet(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    _snippet, created_version, _tags = await create_snippet_service(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        account_id=ACCOUNT_ID,
        name="Review Role",
        slug="review-role",
        kind="role",
        folder_id=None,
        body=ROLE_BODY,
        config_json=None,
        tags=None,
    )
    assert created_version is not None
    ad = _ad(
        agent_version_status="draft",
        snippets=[{"slug": "review-role", "kind": "role", "version": 1, "name": "Review Role", "body": ROLE_BODY, "config_json": {}}],
        snippet_refs=[{"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role", "ordinal": 0}],
        files=[],
        mcp_servers=[],
        secret_refs=[],
    )
    plan = await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID)
    assert plan is not None
    assert not plan.new_snippets
    assert not plan.new_snippet_versions
    assert plan.snippet_rows[0]["snippet_version_id"] == created_version.id
    assert len(list((await session.execute(select(Snippet))).scalars())) == 1


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"agent_version": None}, "without a positive agent_version"),
        ({"agent_version": 0}, "invalid agent version"),
        ({"agent_version": True}, "invalid agent version"),
        ({"kind": "bad"}, "unsupported kind"),
        ({"agent_version_source": "bad"}, "invalid agent_version_source"),
        ({"agent_version_status": "bad"}, "invalid agent_version_status"),
        ({"kind": "inline_llm", "agent_version_status": "published"}, "cannot be imported as published"),
        ({"harness": None, "model_class": None, "agent_version_status": "published"}, "requires harness and model_class"),
        ({"harness": "bad"}, "unsupported harness target"),
        ({"kind": "inline_llm", "harness": "opencodev1"}, "must not declare a harness target"),
        ({"model_class": "Bad Class"}, "model_class is invalid"),
        ({"token_budget": 0}, "token_budget must be"),
        ({"token_budget": "ten"}, "token_budget must be"),
        ({"agent_commands": "run"}, "agent_commands must be"),
        ({"agent_commands": [1]}, "agent_commands must be"),
        ({"schema_profile": "bad"}, "schema_profile is invalid"),
        ({"required_environment_capabilities": "x"}, "required_environment_capabilities must be"),
        ({"required_environment_capabilities": ["bad token"]}, "capability tokens"),
        ({"permissions_json": "x"}, "permissions_json must be"),
        ({"permissions_json": {"bogus": "allow"}}, "permissions_json is invalid"),
        ({"input_schema_id": "bad"}, "input_schema_id must be"),
        ({"output_schema_id": "bad"}, "output_schema_id must be"),
        ({"snippets": "x"}, "snippets must be a list"),
        ({"snippets": ["x"]}, "malformed snippet definition"),
        ({"snippets": [{"slug": "x", "kind": "role"}]}, "incomplete snippet definition"),
        ({"snippets": [{"slug": "x", "kind": "bad", "body": "b"}]}, "snippet 'x' is invalid"),
        ({"files": "x"}, "files must be"),
        ({"files": [{"path": "bad/path", "content": "x"}]}, "file definition is invalid"),
        ({"mcp_servers": "x"}, "mcp_servers must be"),
        ({"mcp_servers": ["x"]}, "malformed MCP server reference"),
        ({"mcp_servers": [{"mode": "bad"}]}, "MCP server mode is invalid"),
        ({"mcp_servers": [{"mcp_server_id": str(uuid.uuid4())}]}, "MCP server reference is invalid"),
        ({"secret_refs": "x"}, "secret_refs must be"),
        ({"secret_refs": [{"env_var": "API_KEY", "mode": "include", "secret_key": "literal"}]}, "secret reference is invalid"),
        ({"secret_refs": [{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://MISSING"}]}, "missing vault keys"),
        ({"snippet_refs": [{"slug": "missing", "version": 1}]}, "was not found"),
        ({"snippet_refs": [{"slug": "review-role", "version": 1, "mode": "bad"}]}, "mode is invalid"),
        (
            {
                "snippet_refs": [
                    {"slug": "review-role", "version": 1, "ordinal": 0},
                    {"slug": "review-role", "version": 1, "ordinal": 0},
                ]
            },
            "ordinals must be unique",
        ),
        (
            {
                "snippet_refs": [
                    {"slug": "review-role", "version": 1, "mode": "override", "target_key": "x", "ordinal": 0},
                    {"slug": "review-role", "version": 1, "mode": "override", "target_key": "x", "ordinal": 1},
                ]
            },
            "more than one override",
        ),
        ({"snippet_refs": [{"slug": "review-role", "version": 1, "target_key": ""}]}, "target_key"),
    ],
    ids=lambda value: "-".join(sorted(value.keys())) or "default" if isinstance(value, dict) else str(value),
)
async def test_plan_validation_errors(
    session: AsyncSession,
    registry: None,
    overrides: dict[str, Any],
    match: str,
) -> None:
    ad = _ad(**{"agent_version_status": "draft", **overrides})
    with pytest.raises(ValueError, match=match):
        await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID, secret_use_allowed=True)


async def test_harness_publish_requires_approved_mcp_and_resolvable_model(
    session: AsyncSession,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = await seed_mcp_server(session, approval_status="unapproved", tools_hash=TOOLS_HASH)
    ad = _ad(mcp_servers=[{"mcp_server_id": str(server.id)}], secret_refs=[], files=[])
    with pytest.raises(ValueError, match="not approved"):
        await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID)

    server.approval_status = "approved"
    await session.flush()

    def _fail(*_args: Any, **_kwargs: Any) -> str:
        raise AgentValidationError("no model")

    monkeypatch.setattr(avs, "_resolve_model_id", _fail)
    with pytest.raises(ValueError, match="model_class cannot be resolved"):
        await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID)


async def test_plan_resolves_mcp_by_name_and_existing_snippet_ref(session: AsyncSession) -> None:
    server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
    snippet, snippet_version, _tags = await create_snippet_service(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        account_id=ACCOUNT_ID,
        name="Existing Role",
        slug="existing-role",
        kind="role",
        folder_id=None,
        body=ROLE_BODY,
        config_json=None,
        tags=None,
    )
    assert snippet_version is not None
    ad = _ad(
        agent_version_status="draft",
        snippets=[],
        snippet_refs=[{"slug": snippet.slug, "version": snippet_version.version_no, "mode": "include", "target_key": "existing-role"}],
        mcp_servers=[{"mcp_server_name": "contract-mcp", "mode": "include", "allowed_tools": ["read"]}],
        files=[],
        secret_refs=[],
    )
    plan = await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID)
    assert plan is not None
    assert plan.snippet_rows[0]["snippet_version_id"] == snippet_version.id
    assert plan.mcp_rows[0]["mcp_server_id"] == server.id


async def test_plan_existing_snippet_kind_and_immutable_conflicts(session: AsyncSession) -> None:
    await create_snippet_service(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        account_id=ACCOUNT_ID,
        name="Review Role",
        slug="review-role",
        kind="role",
        folder_id=None,
        body=ROLE_BODY,
        config_json=None,
        tags=None,
    )
    bad_body = _ad(
        agent_version_status="draft",
        snippets=[{"slug": "review-role", "kind": "role", "version": 1, "body": "different body\n"}],
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[],
    )
    with pytest.raises(ValueError, match="differs from this organisation's immutable version"):
        await plan_agent_version_import(session, ORG_ID, "Agent", bad_body, created_by=ACCOUNT_ID)
    bad_kind = _ad(
        agent_version_status="draft",
        snippets=[{"slug": "review-role", "kind": "guidance", "version": 1, "body": GUIDANCE_BODY}],
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[],
    )
    with pytest.raises(ValueError, match="different kind"):
        await plan_agent_version_import(session, ORG_ID, "Agent", bad_kind, created_by=ACCOUNT_ID)


async def test_plan_auto_snippet_refs_and_secret_validation(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    ad = _ad(
        agent_version_status="draft",
        files=[],
        mcp_servers=[],
        secret_refs=[{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY"}],
    )
    ad.pop("snippet_refs")
    plan = await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID, secret_use_allowed=True)
    assert plan is not None
    assert len(plan.snippet_rows) == 2
    assert plan.snippet_rows[0]["target_key"] == "review-role"
    with pytest.raises(ValueError, match="secret_refs must be a list"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(agent_version_status="draft", secret_refs="x"),
            created_by=ACCOUNT_ID,
            secret_use_allowed=True,
        )


async def test_plan_mcp_remove_mode_and_unresolved_server(session: AsyncSession) -> None:
    server = await seed_mcp_server(session, tools_hash=TOOLS_HASH)
    ad = _ad(
        agent_version_status="draft",
        files=[],
        secret_refs=[],
        snippet_refs=[],
        snippets=[],
        mcp_servers=[{"mcp_server_id": str(server.id), "mode": "remove"}],
    )
    with pytest.raises(ValueError, match="agent_mcp_remove_target_missing"):
        await plan_agent_version_import(session, ORG_ID, "Agent", ad, created_by=ACCOUNT_ID)
    with pytest.raises(ValueError, match="MCP server reference is invalid"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(agent_version_status="draft", files=[], secret_refs=[], snippet_refs=[], snippets=[], mcp_servers=[{"mcp_server_id": str(uuid.uuid4()), "mode": "include"}]),
            created_by=ACCOUNT_ID,
        )


async def test_plan_rejects_unsatisfiable_composition_operations(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    base_snippets = [
        {"slug": "review-role", "kind": "role", "version": 1, "body": ROLE_BODY, "config_json": {}},
    ]
    overrides = [
        {
            "snippets": base_snippets,
            "snippet_refs": [{"slug": "review-role", "version": 1, "mode": "override", "target_key": "review-role"}],
            "files": [],
            "mcp_servers": [],
            "secret_refs": [],
        },
        {
            "snippets": base_snippets,
            "snippet_refs": [{"slug": "review-role", "version": 1, "mode": "remove", "target_key": "review-role"}],
            "files": [],
            "mcp_servers": [],
            "secret_refs": [],
        },
        {
            "snippets": base_snippets,
            "snippet_refs": [{"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role"}],
            "files": [{"path": "skill/remove/SKILL.md", "mode": "remove"}],
            "mcp_servers": [],
            "secret_refs": [],
        },
        {
            "snippets": base_snippets,
            "snippet_refs": [{"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role"}],
            "files": [],
            "mcp_servers": [],
            "secret_refs": [{"env_var": "API_KEY", "mode": "override", "secret_key": "secretref://API_KEY"}],
        },
        {
            "snippets": base_snippets,
            "snippet_refs": [{"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role"}],
            "files": [],
            "mcp_servers": [],
            "secret_refs": [{"env_var": "API_KEY", "mode": "remove"}],
        },
    ]
    matches = [
        "agent_snippet_override_target_missing",
        "agent_snippet_remove_target_missing",
        "agent_file_remove_target_missing",
        "agent_secret_ref_override_target_missing",
        "agent_secret_ref_remove_target_missing",
    ]
    for overrides_kwargs, match in zip(overrides, matches, strict=True):
        with pytest.raises(ValueError, match=match):
            await plan_agent_version_import(
                session,
                ORG_ID,
                "Agent",
                _ad(agent_version_status="draft", **overrides_kwargs),
                created_by=ACCOUNT_ID,
                secret_use_allowed=True,
            )


async def test_plan_rejects_unpinned_git_content(session: AsyncSession) -> None:
    unpinned = "git+https://github.com/org/repo#skills/review/SKILL.md"
    with pytest.raises(ValueError, match="content pin check failed"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(agent_version_status="draft", prompt_template=unpinned),
            created_by=ACCOUNT_ID,
        )
    with pytest.raises(ValueError, match="content pin check failed"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(agent_version_status="draft", agent_commands=[unpinned]),
            created_by=ACCOUNT_ID,
        )
    with pytest.raises(ValueError, match="non-empty strings"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(agent_version_status="draft", agent_commands=["", unpinned]),
            created_by=ACCOUNT_ID,
        )


async def test_preflight_agent_definition_issues_reports_pins_and_composition(session: AsyncSession) -> None:
    from farna.core.library_service import preflight

    legacy_issues = await preflight._agent_definition_issues(
        session,
        ORG_ID,
        {
            "agents": [
                {"name": "Legacy Bad Prompt", "prompt_template": "git+https://github.com/org/repo#skill/x/SKILL.md"},
                {"name": "Legacy Bad Commands", "prompt_template": "pt", "agent_commands": ["git+https://github.com/org/repo#skill/x/SKILL.md"]},
            ]
        },
    )
    assert len([issue for issue in legacy_issues if issue.code == "agent_definition_invalid" and "content pin check failed" in issue.detail]) == 2
    composition_issues = await preflight._agent_definition_issues(
        session,
        ORG_ID,
        {
            "agents": [
                _ad(
                    agent_version_status="draft",
                    snippets=[{"slug": "role-preflight", "kind": "role", "version": 1, "body": "Body\n"}],
                    snippet_refs=[{"slug": "role-preflight", "version": 1, "mode": "override", "target_key": "role-preflight"}],
                    files=[],
                    mcp_servers=[],
                    secret_refs=[],
                )
            ]
        },
    )
    assert any(issue.code == "agent_definition_invalid" and "agent_snippet_override_target_missing" in issue.detail for issue in composition_issues)


async def test_kind_mismatch_with_resolved_agent_fields(session: AsyncSession, registry: None) -> None:
    ad = _ad(agent_version_status="draft", kind="inline_llm", harness=None, model_class=None, secret_refs=[], mcp_servers=[])
    with pytest.raises(ValueError, match="does not match agent kind"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            ad,
            created_by=ACCOUNT_ID,
            resolved_agent_fields={"kind": "harness"},
        )


def test_is_versioned_agent_entry_ignores_empty_legacy_fields() -> None:
    assert not is_versioned_agent_entry({"kind": "inline_llm", "files": [], "mcp_servers": [], "secret_refs": [], "permissions_json": {}, "agent_version": None})
    assert is_versioned_agent_entry({"agent_version": 1})
    assert is_versioned_agent_entry({"snippet_refs": [{"slug": "x"}]})


async def test_ensure_imported_agent_slug_generates_unique_valid_slug(session: AsyncSession) -> None:
    first = await seed_agent(session, name="Reviewer", slug="reviewer", kind="harness")
    second = await seed_agent(session, name="Reviewer 2", slug="reviewer-2", kind="harness")
    newcomer = await seed_agent(session, name="Newcomer", slug="newcomer", kind="harness")
    assert await ensure_imported_agent_slug(session, ORG_ID, first, "reviewer") == "reviewer"
    assert await ensure_imported_agent_slug(session, ORG_ID, second, "Bad Slug") == "reviewer-2"
    assert await ensure_imported_agent_slug(session, ORG_ID, newcomer, "reviewer") == "reviewer-3"
    third = await seed_agent(session, name="!!!", slug="z", kind="harness")
    assert await ensure_imported_agent_slug(session, ORG_ID, third, "!!!") == "agent"


async def test_export_branch_edges_skip_malformed_entries(session: AsyncSession) -> None:
    agent = await seed_agent(session, name="Agent", slug="agent-x", kind="harness")
    version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=agent.id,
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        prompt_template="pt",
        source="import",
        required_environment_capabilities=[],
        permissions_json={},
    )
    session.add(version)
    await session.flush()
    fields = await export_agent_version_fields(
        session,
        agent,
        version,
        [SimpleRef()],
        [{"snippet_version_id": "missing", "slug": "x", "kind": "role", "version": 1, "body": "b"}],
    )
    assert fields["agent_version"] == 1
    assert fields["snippet_refs"][0]["slug"] == "x"


class SimpleRef:
    mode = "include"
    target_key = "x"
    ordinal = 0
    snippet_version_id = uuid.uuid4()


async def test_seeded_harness_example_materializes_as_draft(session: AsyncSession) -> None:
    from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG

    seed = _BUILTIN_BY_SLUG[("agent", "harness-agent-starter")]
    agent = await seed_agent(session, name="Starter", slug="starter", kind="harness")
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=dict(seed.content_json or {}),
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
    )
    assert version is not None
    assert version.status == "draft"
    assert version.version_no == 1
    assert len(list((await session.execute(select(AgentVersionSnippet))).scalars())) == 2
    assert not list((await session.execute(select(AgentVersionFile))).scalars())


async def test_materialize_reuses_existing_snippet_rows_without_duplicates(session: AsyncSession) -> None:
    await create_snippet_service(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        account_id=ACCOUNT_ID,
        name="Review Role",
        slug="review-role",
        kind="role",
        folder_id=None,
        body=ROLE_BODY,
        config_json=None,
        tags=None,
    )
    agent = await seed_agent(session, name="Reuse", slug="reuse", kind="harness")
    ad = _ad(
        agent_version=1,
        agent_version_status="draft",
        snippets=[{"slug": "review-role", "kind": "role", "version": 1, "name": "Review Role", "body": ROLE_BODY, "config_json": {}}],
        snippet_refs=[{"slug": "review-role", "version": 1, "mode": "include", "target_key": "review-role", "ordinal": 0}],
        files=[],
        mcp_servers=[],
        secret_refs=[],
    )
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=ad,
        resolved_agent_fields={"kind": "harness"},
    )
    assert version is not None
    snippets = list((await session.execute(select(Snippet))).scalars())
    assert len(snippets) == 1
    versions = list((await session.execute(select(SnippetVersion))).scalars())
    assert len(versions) == 1


def _minimal_ad(**overrides: Any) -> dict[str, Any]:
    ad: dict[str, Any] = {
        "kind": "inline_llm",
        "agent_version": 1,
        "agent_version_source": "import",
        "agent_version_status": "draft",
        "prompt_template": "pt",
    }
    ad.update(overrides)
    return ad


async def test_plan_minimal_inline_defaults_and_none_branches(session: AsyncSession) -> None:
    plan = await plan_agent_version_import(session, ORG_ID, "Minimal", _minimal_ad(), created_by=ACCOUNT_ID)
    assert plan is not None
    assert not plan.version_fields["permissions_json"]
    assert not plan.version_fields["required_environment_capabilities"]
    assert plan.version_fields["schema_profile"] is None
    assert plan.version_fields["agent_commands"] is None
    assert not plan.snippet_rows
    assert not plan.file_rows
    assert not plan.mcp_rows
    assert not plan.secret_ref_rows
    # Explicit None optional collections follow the same defaults.
    explicit_none = await plan_agent_version_import(
        session,
        ORG_ID,
        "Explicit None",
        _minimal_ad(
            snippets=None,
            snippet_refs=None,
            files=None,
            mcp_servers=None,
            secret_refs=None,
            permissions_json=None,
            required_environment_capabilities=None,
            schema_profile=None,
            agent_commands=None,
        ),
        created_by=ACCOUNT_ID,
    )
    assert explicit_none is not None
    assert not explicit_none.version_fields["permissions_json"]


async def test_plan_legacy_entry_returns_none(session: AsyncSession) -> None:
    legacy = {"name": "Legacy", "prompt_template": "pt", "kind": "inline_llm"}
    assert await plan_agent_version_import(session, ORG_ID, "Legacy", legacy, created_by=ACCOUNT_ID) is None
    agent = await seed_agent(session, name="Legacy", slug="legacy", kind="inline_llm")
    assert await materialize_agent_version(session, org_id=ORG_ID, created_by=ACCOUNT_ID, agent=agent, ad=legacy) is None


async def test_plan_without_explicit_status_defaults_by_kind(session: AsyncSession, registry: None) -> None:
    inline_ad = _minimal_ad()
    inline_ad.pop("agent_version_status")
    inline_plan = await plan_agent_version_import(session, ORG_ID, "Inline", inline_ad, created_by=ACCOUNT_ID)
    assert inline_plan is not None
    assert inline_plan.publish is False
    harness_ad = _ad(permissions_json={"read": "allow"}, snippets=None, snippet_refs=None, files=None, mcp_servers=None, secret_refs=None)
    harness_ad.pop("agent_version_status")
    harness_plan = await plan_agent_version_import(session, ORG_ID, "Harness", harness_ad, created_by=ACCOUNT_ID)
    assert harness_plan is not None
    assert harness_plan.publish is True


async def test_plan_valid_schema_ids_and_bad_field_variants(session: AsyncSession) -> None:
    from tests.unit.api.farna_agents_db import seed_schema

    schema = await seed_schema(session)
    schema_id = schema.id
    plan = await plan_agent_version_import(
        session,
        ORG_ID,
        "Schemas",
        _minimal_ad(input_schema_id=str(schema_id), output_schema_id=schema_id, permissions_json={"*": "allow"}),
        created_by=ACCOUNT_ID,
    )
    assert plan is not None
    assert plan.version_fields["input_schema_id"] == schema_id
    assert plan.version_fields["output_schema_id"] == schema_id
    with pytest.raises(ValueError, match="snippet reference has no snippet slug"):
        await plan_agent_version_import(session, ORG_ID, "Ref", _minimal_ad(snippet_refs=[{"version": 1, "target_key": "x"}]), created_by=ACCOUNT_ID)
    with pytest.raises(ValueError, match="snippet_refs must be a list"):
        await plan_agent_version_import(session, ORG_ID, "Ref", _minimal_ad(snippet_refs="x"), created_by=ACCOUNT_ID)
    with pytest.raises(ValueError, match="malformed snippet reference"):
        await plan_agent_version_import(session, ORG_ID, "Ref", _minimal_ad(snippet_refs=["x"]), created_by=ACCOUNT_ID)
    with pytest.raises(ValueError, match="ordinal must be"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Ref",
            _minimal_ad(
                snippets=[{"slug": "role", "kind": "role", "version": 1, "body": "B\n"}],
                snippet_refs=[{"slug": "role", "version": 1, "ordinal": -1}],
            ),
            created_by=ACCOUNT_ID,
        )
    with pytest.raises(ValueError, match="mode is invalid"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Ref",
            _minimal_ad(
                snippets=[{"slug": "role", "kind": "role", "version": 1, "body": "B\n"}],
                snippet_refs=[{"slug": "role", "version": 1, "mode": "bad"}],
            ),
            created_by=ACCOUNT_ID,
        )


async def test_plan_uses_resolved_agent_schema_fields_without_export_fallback(session: AsyncSession) -> None:
    source_input = uuid.uuid4()
    source_output = uuid.uuid4()
    ad = _minimal_ad(
        input_schema_id=str(source_input),
        input_schema_version="2.0",
        output_schema_id=str(source_output),
        output_schema_version="3.0",
    )
    unresolved = await plan_agent_version_import(
        session,
        ORG_ID,
        "Unresolved",
        ad,
        created_by=ACCOUNT_ID,
        resolved_agent_fields={"kind": "inline_llm"},
    )
    assert unresolved is not None
    assert unresolved.version_fields["input_schema_id"] is None
    assert unresolved.version_fields["input_schema_version"] is None
    assert unresolved.version_fields["output_schema_id"] is None
    assert unresolved.version_fields["output_schema_version"] is None
    from farna.db.models.schema import SchemaVersion
    from tests.unit.api.farna_agents_db import seed_schema

    input_schema = await seed_schema(session, name="input-schema")
    output_schema = await seed_schema(session, name="output-schema")
    session.add(
        SchemaVersion(
            organisation_id=ORG_ID,
            schema_id=input_schema.id,
            version="4.0",
            version_number=2,
            definition_json={"type": "object"},
            account_id=ACCOUNT_ID,
        )
    )
    session.add(
        SchemaVersion(
            organisation_id=ORG_ID,
            schema_id=output_schema.id,
            version="5.0",
            version_number=2,
            definition_json={"type": "object"},
            account_id=ACCOUNT_ID,
        )
    )
    await session.flush()
    local_input = input_schema.id
    local_output = output_schema.id
    resolved = await plan_agent_version_import(
        session,
        ORG_ID,
        "Resolved",
        ad,
        created_by=ACCOUNT_ID,
        resolved_agent_fields={
            "kind": "inline_llm",
            "input_schema_id": local_input,
            "input_schema_version": "4.0",
            "output_schema_id": local_output,
            "output_schema_version": "5.0",
        },
    )
    assert resolved is not None
    assert resolved.version_fields["input_schema_id"] == local_input
    assert resolved.version_fields["input_schema_version"] == "4.0"
    assert resolved.version_fields["output_schema_id"] == local_output
    assert resolved.version_fields["output_schema_version"] == "5.0"


async def test_plan_rejects_resolved_schema_references_missing_in_org(session: AsyncSession) -> None:
    from tests.unit.api.farna_agents_db import seed_schema

    schema = await seed_schema(session, name="versioned-schema")
    for field in ("input_schema_id", "output_schema_id"):
        with pytest.raises(ValueError, match=f"{field} references a schema version"):
            await plan_agent_version_import(
                session,
                ORG_ID,
                "Missing Schema",
                _minimal_ad(),
                created_by=ACCOUNT_ID,
                resolved_agent_fields={
                    "kind": "inline_llm",
                    field: uuid.uuid4(),
                },
            )
        with pytest.raises(ValueError, match=f"{field} references a schema version"):
            await plan_agent_version_import(
                session,
                ORG_ID,
                "Missing Schema Version",
                _minimal_ad(),
                created_by=ACCOUNT_ID,
                resolved_agent_fields={
                    "kind": "inline_llm",
                    field: schema.id,
                    f"{'input' if field.startswith('input') else 'output'}_schema_version": "9.9",
                },
            )


async def test_preflight_versioned_agent_with_unresolved_schema_refs_is_not_blocked(session: AsyncSession) -> None:
    from farna.core.library_service import preflight

    ad = _ad(
        agent_version_status="draft",
        snippets=[],
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[],
        input_schema_id=str(uuid.uuid4()),
        input_schema_version="2.0",
        output_schema_id=str(uuid.uuid4()),
        output_schema_version="3.0",
    )
    issues = await preflight._agent_definition_issues(session, ORG_ID, {"agents": [ad]})
    assert not issues


async def test_plan_duplicate_snippet_definitions_reuse_and_conflict(session: AsyncSession) -> None:
    same = _minimal_ad(
        snippets=[
            {"slug": "role", "kind": "role", "version": 1, "body": "B\n"},
            {"slug": "role", "kind": "role", "version": 1, "body": "B\n"},
        ],
        snippet_refs=[],
    )
    plan = await plan_agent_version_import(session, ORG_ID, "Dup", same, created_by=ACCOUNT_ID)
    assert plan is not None
    assert len(plan.new_snippets) == 1
    assert len(plan.new_snippet_versions) == 1
    conflict = _minimal_ad(
        snippets=[
            {"slug": "role", "kind": "role", "version": 1, "body": "B\n"},
            {"slug": "role", "kind": "role", "version": 1, "body": "C\n"},
        ],
        snippet_refs=[],
    )
    with pytest.raises(ValueError, match="immutable version"):
        await plan_agent_version_import(session, ORG_ID, "Dup", conflict, created_by=ACCOUNT_ID)
    kind_conflict = _minimal_ad(
        snippets=[
            {"slug": "role", "kind": "role", "version": 1, "body": "B\n"},
            {"slug": "role", "kind": "guidance", "version": 1, "body": "B\n"},
        ],
        snippet_refs=[],
    )
    with pytest.raises(ValueError, match="different kind"):
        await plan_agent_version_import(session, ORG_ID, "Dup", kind_conflict, created_by=ACCOUNT_ID)


async def test_plan_mcp_resolution_failure_branches(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="MCP server reference is invalid"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "M",
            _minimal_ad(mcp_servers=[{"mcp_server_id": "not-a-uuid"}]),
            created_by=ACCOUNT_ID,
        )
    with pytest.raises(ValueError, match="MCP server reference is invalid"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "M",
            _minimal_ad(mcp_servers=[{"mcp_server_name": "missing-server"}]),
            created_by=ACCOUNT_ID,
        )


async def test_ensure_mcp_approval_detects_missing_server_row() -> None:
    from farna.core.agent_version_transfer import _ensure_mcp_servers_approved

    fake_session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    fake_session.execute = AsyncMock(return_value=result)
    with pytest.raises(ValueError, match="does not exist in this organisation"):
        await _ensure_mcp_servers_approved(fake_session, ORG_ID, "A", [{"mcp_server_id": str(uuid.uuid4()), "mode": "include"}])


async def test_secret_ref_rows_missing_key_field_monkeypatched(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(avs, "_validate_secret_ref_rows", lambda _rows, existing_by_env=None: [{"env_var": "API_KEY", "mode": "include", "secret_key": None}])
    with pytest.raises(ValueError, match="missing its secret_key"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "S",
            _minimal_ad(secret_refs=[{"env_var": "API_KEY", "secret_key": "secretref://X"}]),
            created_by=ACCOUNT_ID,
            secret_use_allowed=True,
        )


async def test_ensure_slug_handles_none_declared_and_double_hyphens(session: AsyncSession) -> None:
    agent = await seed_agent(session, name="My  Weird--Name", slug="weird", kind="harness")
    slug = await ensure_imported_agent_slug(session, ORG_ID, agent, None)
    assert slug == "my-weird-name"


async def test_export_handles_malformed_resolved_json_and_direct_entries(session: AsyncSession) -> None:
    agent = await seed_agent(session, name="Agent", slug="agent-malformed", kind="harness")
    version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=agent.id,
        version_no=3,
        status="draft",
        kind="harness",
        harness=None,
        model_class=None,
        prompt_template=None,
        source="import",
        required_environment_capabilities=[],
        permissions_json={},
        resolved_json={
            "roleSnippets": [None, {"snippetVersionId": "bad"}, {"snippetVersionId": str(uuid.uuid4())}],
            "guidanceSnippets": "not-a-list",
            "files": [None, {"path": "x"}],
            "mcpServers": [None, {"mcpServerId": "not-a-uuid"}, {"mcpServerId": str(uuid.uuid4()), "toolsHash": TOOLS_HASH}],
            "secretRefs": [None],
            "permissions": "not-a-map",
            "requiredEnvironmentCapabilities": "not-a-list",
            "harness": 123,
            "model": "not-a-map",
        },
    )
    session.add(version)
    await session.flush()
    fields = await export_agent_version_fields(session, agent, version, [], [])
    assert not fields["snippets"]
    assert not fields["files"]
    assert len(fields["mcp_servers"]) == 2
    assert not fields["secret_refs"]
    assert not fields["permissions_json"]
    assert fields["harness"] is None
    assert fields["model_class"] is None
    # Direct fallback skips malformed snippet entries and invalid refs.
    from farna.core.agent_version_transfer import _export_direct_snippets

    defs, refs = _export_direct_snippets(
        ["not-a-ref", SimpleRef()],
        ["not-a-dict", {"slug": "no-id"}, {"snippet_version_id": str(uuid.uuid4()), "slug": "role", "kind": "role", "version": 1, "body": "Body\n"}],
    )
    assert defs[0]["body_sha256"]
    assert refs[0]["slug"] in (None, "x")


async def test_export_empty_mcp_and_secret_resolved_lists(session: AsyncSession) -> None:
    agent = await seed_agent(session, name="Empty", slug="empty-agent", kind="harness")
    version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=agent.id,
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        prompt_template="pt",
        source="import",
        required_environment_capabilities=[],
        permissions_json={},
        resolved_json={"roleSnippets": [], "guidanceSnippets": [], "files": [], "mcpServers": [], "secretRefs": []},
    )
    session.add(version)
    await session.flush()
    fields = await export_agent_version_fields(session, agent, version, [], [])
    assert not fields["mcp_servers"]
    assert not fields["secret_refs"]


async def test_plan_is_org_scoped_for_snippets_mcp_and_secrets(session: AsyncSession) -> None:
    from farna.db.models.mcp_server import McpServer
    from farna.db.models.organisation import Organisation
    from farna.db.models.secret import Secret

    other_org = uuid.uuid4()
    session.add(Organisation(id=other_org, name="Other", slug=f"other-{other_org.hex[:8]}", settings_json={}))
    await session.flush()
    foreign_snippet = Snippet(id=uuid.uuid4(), organisation_id=other_org, name="Foreign Role", slug="review-role", kind="role")
    session.add(foreign_snippet)
    await session.flush()
    foreign_server = McpServer(
        organisation_id=other_org,
        name="foreign-mcp",
        transport="stdio",
        command="npx",
        declared_scopes=[],
        tools_json=[],
        tools_hash=TOOLS_HASH,
        approval_status="approved",
        visibility="org",
    )
    session.add(foreign_server)
    session.add(Secret(organisation_id=other_org, key="FOREIGN_KEY", encrypted_value=b"cipher"))
    await session.flush()
    plan = await plan_agent_version_import(
        session,
        ORG_ID,
        "Scoped",
        _minimal_ad(
            snippets=[{"slug": "review-role", "kind": "role", "version": 1, "body": "Local role\n"}],
            snippet_refs=[{"slug": "review-role", "version": 1, "target_key": "review-role"}],
            mcp_servers=[],
            secret_refs=[],
        ),
        created_by=ACCOUNT_ID,
    )
    assert plan is not None
    assert plan.new_snippets[0].organisation_id == ORG_ID
    assert plan.new_snippets[0].id != foreign_snippet.id
    # A foreign-org MCP server and secret key are invisible to the target org.
    with pytest.raises(ValueError, match="MCP server reference is invalid"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Scoped",
            _minimal_ad(mcp_servers=[{"mcp_server_id": str(foreign_server.id)}]),
            created_by=ACCOUNT_ID,
        )
    with pytest.raises(ValueError, match="missing vault keys"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Scoped",
            _minimal_ad(secret_refs=[{"env_var": "API_KEY", "secret_key": "secretref://FOREIGN_KEY"}]),
            created_by=ACCOUNT_ID,
            secret_use_allowed=True,
        )


async def test_create_agent_defaults_kind_to_inline(session: AsyncSession) -> None:
    from farna.db.crud.agent import create_agent

    agent = await create_agent(
        session,
        org_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        name="Default Kind",
        account_id=ACCOUNT_ID,
        prompt_template="pt",
    )
    assert agent.kind == "inline_llm"


async def test_materialize_import_end_to_end_copies_versioned_agent(registry: None) -> None:
    from datetime import UTC, datetime

    from farna.core import workflow_import_export as wix
    from farna.db.models import Base
    from tests.unit.api.farna_agents_db import _TABLES
    from tests.unit.api.farna_agents_db import ACCOUNT_ID as TEST_ACCOUNT_ID
    from tests.unit.api.farna_agents_db import ORG_ID as TEST_ORG_ID

    tables = [*_TABLES, "pipeline_edges", "library_primitives", "teams", "connector_instances"]
    test_engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Base.metadata.tables[name] for name in tables]))
            await conn.run_sync(
                lambda sync_conn: sync_conn.execute(
                    Base.metadata.tables["organisations"]
                    .insert()
                    .values(
                        id=TEST_ORG_ID,
                        name="Org",
                        slug="org-transfer",
                        settings_json={},
                        otel_config_json={},
                        created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
            )
            await conn.run_sync(
                lambda sync_conn: sync_conn.execute(
                    Base.metadata.tables["accounts"]
                    .insert()
                    .values(
                        id=TEST_ACCOUNT_ID,
                        email="transfer@example.com",
                        display_name="Transfer",
                        password_hash="hash",
                        auth_provider="local",
                        active=True,
                        created_at=datetime(2026, 1, 1, tzinfo=UTC),
                        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
            )
        factory = session_factory(test_engine)
        from farna.db.models.mcp_server import McpServer
        from farna.db.models.secret import Secret

        mcp_server_id = uuid.uuid4()
        bundle = {
            "format_version": wix.BUNDLE_FORMAT_VERSION,
            "pipeline": {
                "name": "Versioned Import",
                "description": "d",
                "graph_nodes_json": [{"id": str(uuid.uuid4()), "node_type": "agent", "agent_id": "{{AGENT_ID}}"}],
                "retry_policy": {},
                "node_timeout_seconds": 300,
                "run_context_defaults": {},
            },
            "agents": [
                {
                    "id": "{{AGENT_ID}}",
                    "name": "Versioned Imported Agent",
                    "prompt_template": "pt",
                    "kind": "harness",
                    "agent_version": 1,
                    "agent_version_source": "library",
                    "agent_version_status": "published",
                    "harness": "opencodev1",
                    "model_class": "builder",
                    "agent_commands": ["opencode run --model {{ model }}"],
                    "input_schema_id": str(uuid.uuid4()),
                    "input_schema_version": "2.0",
                    "output_schema_id": str(uuid.uuid4()),
                    "output_schema_version": "3.0",
                    "schema_profile": "verbatim",
                    "required_environment_capabilities": ["harness:opencodev1"],
                    "permissions_json": {"read": "allow"},
                    "snippets": [{"slug": "import-role", "kind": "role", "version": 1, "body": "Role body\n"}],
                    "snippet_refs": [{"slug": "import-role", "version": 1, "target_key": "import-role", "ordinal": 0}],
                    "files": [
                        {
                            "path": "skill/import/SKILL.md",
                            "mode": "include",
                            "content": "---\nkind: skill\nid: import\ndescription: Import\n---\n\nRead.\n",
                        }
                    ],
                    "mcp_servers": [
                        {
                            "mcp_server_id": str(mcp_server_id),
                            "mode": "include",
                            "tools_hash": TOOLS_HASH,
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
                }
            ],
            "schemas": [],
            "model_backends": [],
            "edges": [],
        }
        async with factory() as session, session.begin():
            server = McpServer(
                id=mcp_server_id,
                organisation_id=TEST_ORG_ID,
                name="import-mcp",
                transport="stdio",
                command="npx",
                declared_scopes=[],
                tools_json=[],
                tools_hash=TOOLS_HASH,
                approval_status="approved",
                visibility="org",
            )
            session.add(server)
            session.add(Secret(organisation_id=TEST_ORG_ID, key="API_KEY", encrypted_value=b"ciphertext"))
            await session.flush()
            result = await wix.materialize_import(
                session,
                TEST_ORG_ID,
                TEST_ACCOUNT_ID,
                bundle,
                secret_use_allowed=True,
                secret_use_actor=ADMIN_SECRET_ACTOR,
            )
            agent_id = uuid.UUID(result["agents"]["{{AGENT_ID}}"])
            version = (await session.execute(select(AgentVersion).where(AgentVersion.agent_id == agent_id))).scalar_one()
            assert version.status == "published"
            assert version.version_no == 1
            assert version.harness == "opencodev1"
            assert version.source == "library"
            assert version.resolved_json is not None
            assert version.input_schema_id is None
            assert version.input_schema_version is None
            assert version.output_schema_id is None
            assert version.output_schema_version is None
            from farna.db.models.agent import Agent

            agent_row = (await session.execute(select(Agent).where(Agent.id == agent_id))).scalar_one()
            assert agent_row.input_schema_id is None
            assert agent_row.output_schema_id is None
            warnings = result.get("warnings") or []
            assert any("unresolved input schema" in warning for warning in warnings)
            assert any("unresolved output schema" in warning for warning in warnings)
            snippet = (await session.execute(select(Snippet).where(Snippet.slug == "import-role"))).scalar_one()
            assert snippet.organisation_id == TEST_ORG_ID
            from farna.db.models.agent_version import (
                AgentVersionFile,
                AgentVersionMcpServer,
                AgentVersionSecretRef,
                AgentVersionSnippet,
            )

            assert list((await session.execute(select(AgentVersionSnippet))).scalars())
            files = list((await session.execute(select(AgentVersionFile))).scalars())
            assert [item.path for item in files] == ["skill/import/SKILL.md"]
            mcp_rows = list((await session.execute(select(AgentVersionMcpServer))).scalars())
            assert mcp_rows[0].mcp_server_id == mcp_server_id
            secret_rows = list((await session.execute(select(AgentVersionSecretRef))).scalars())
            assert secret_rows[0].secret_key == "secretref://API_KEY"
    finally:
        await test_engine.dispose()


async def test_upgrade_agent_savepoint_rolls_back_child_writes_on_publish_failure(
    session: AsyncSession,
    registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.library_service.upgrade import CollectionUpgradeError, _reconcile_agent_entity

    agent = await seed_agent(session, name="Upgrade Agent", slug="upgrade-agent", kind="harness")
    monkeypatch.setattr(avs, "publish_agent_version_service", AsyncMock(side_effect=AgentValidationError("publish rejected")))
    content = {
        "prompt_template": "new prompt",
        "name": "Upgrade Agent",
        "description": "desc",
        "agent_version": 1,
        "agent_version_status": "published",
        "kind": "harness",
        "harness": "opencodev1",
        "model_class": "builder",
        "snippets": [{"slug": "upgrade-role", "kind": "role", "version": 1, "body": "Role\n"}],
        "snippet_refs": [{"slug": "upgrade-role", "version": 1, "mode": "include", "target_key": "upgrade-role", "ordinal": 0}],
    }
    with pytest.raises(CollectionUpgradeError, match="publish rejected"):
        await _reconcile_agent_entity(session, ORG_ID, agent.id, content, {}, [], created_by=ACCOUNT_ID, secret_use_actor=ADMIN_SECRET_ACTOR)
    await session.refresh(agent)
    assert not agent.prompt_template
    assert agent.description == "Reviews changes and reports what could not be verified."
    assert not list((await session.execute(select(Snippet))).scalars())
    assert not list((await session.execute(select(SnippetVersion))).scalars())
    assert not list((await session.execute(select(AgentVersion))).scalars())


async def test_preflight_accepts_seeded_harness_example_built_bundle_entry(session: AsyncSession) -> None:
    from farna.core.library_service import preflight
    from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG
    from farna.core.library_service.install import _agent_bundle_entry

    seed = _BUILTIN_BY_SLUG[("agent", "harness-agent-starter")]
    entry = _agent_bundle_entry(seed, {})
    assert not entry["input_schema_id"]
    assert entry["input_schema_version"] is None
    issues = await preflight._agent_definition_issues(session, ORG_ID, {"agents": [entry]})
    assert not issues


async def test_plan_snippet_ref_existing_snippet_missing_version(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="was not found"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Agent",
            _ad(
                agent_version_status="draft",
                snippets=[{"slug": "versioned-role", "kind": "role", "version": 1, "body": "Role\n"}],
                snippet_refs=[{"slug": "versioned-role", "version": 2, "target_key": "versioned-role"}],
                files=[],
                mcp_servers=[],
                secret_refs=[],
            ),
            created_by=ACCOUNT_ID,
        )


async def test_composition_validator_private_missing_records(session: AsyncSession) -> None:
    from farna.core.agent_version_transfer import (
        _load_mcp_servers_for_validation,
        _SnippetPlanState,
        _validate_composition_contract,
    )

    fake_session = AsyncMock()
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    fake_session.execute = AsyncMock(return_value=empty_result)
    with pytest.raises(ValueError, match="does not exist in this organisation"):
        await _load_mcp_servers_for_validation(fake_session, ORG_ID, "Agent", [{"mcp_server_id": str(uuid.uuid4()), "mode": "include"}])
    fields = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {},
        "required_environment_capabilities": [],
    }
    missing_version_state = _SnippetPlanState({}, {}, [], [], [])
    with pytest.raises(ValueError, match="snippet reference cannot be resolved"):
        await _validate_composition_contract(
            session,
            ORG_ID,
            "Agent",
            1,
            fields,
            missing_version_state,
            [{"snippet_version_id": uuid.uuid4(), "mode": "include", "target_key": "x", "ordinal": 0}],
            [],
            [],
            [],
        )
    version_id = uuid.uuid4()
    missing_snippet_state = _SnippetPlanState({}, {("x", 1): SimpleNamespace(id=version_id, snippet_id=uuid.uuid4())}, [], [], [])
    with pytest.raises(ValueError, match="snippet definition cannot be resolved"):
        await _validate_composition_contract(
            session,
            ORG_ID,
            "Agent",
            1,
            fields,
            missing_snippet_state,
            [{"snippet_version_id": version_id, "mode": "include", "target_key": "x", "ordinal": 0}],
            [],
            [],
            [],
        )


async def test_plan_requires_secret_use_permission_for_secret_refs(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    include_ad = _minimal_ad(
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY"}],
    )
    remove_ad = _minimal_ad(
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[{"env_var": "API_KEY", "mode": "remove"}],
    )
    with pytest.raises(PermissionDenied, match=r"secret\.use"):
        await plan_agent_version_import(session, ORG_ID, "Denied", include_ad, created_by=ACCOUNT_ID)
    with pytest.raises(PermissionDenied, match=r"secret\.use"):
        await plan_agent_version_import(session, ORG_ID, "Denied", remove_ad, created_by=ACCOUNT_ID)
    assert (
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Allowed",
            include_ad,
            created_by=ACCOUNT_ID,
            secret_use_allowed=True,
        )
        is not None
    )
    assert (
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Allowed draft",
            _minimal_ad(snippet_refs=[], files=[], mcp_servers=[], secret_refs=[]),
            created_by=ACCOUNT_ID,
            secret_use_allowed=False,
        )
        is not None
    )


async def test_plan_requires_secret_use_for_snippet_body_secret_refs(session: AsyncSession) -> None:
    await seed_secret(session, "API_KEY")
    ad = _minimal_ad(
        snippets=[{"slug": "secret-role", "kind": "role", "version": 1, "body": "Use {{ secrets.API_KEY }}.\n"}],
        snippet_refs=[],
    )
    with pytest.raises(PermissionDenied, match=r"secret\.use"):
        await plan_agent_version_import(session, ORG_ID, "Snippet Secret", ad, created_by=ACCOUNT_ID)
    allowed = await plan_agent_version_import(session, ORG_ID, "Snippet Secret", ad, created_by=ACCOUNT_ID, secret_use_allowed=True)
    assert allowed is not None


def test_export_direct_snippets_accepts_mapping_refs() -> None:
    from farna.core.agent_version_transfer import _export_direct_snippets

    defs, refs = _export_direct_snippets(
        [{"snippet_version_id": "v1", "mode": "include", "target_key": "role", "ordinal": 1}],
        [{"snippet_version_id": "v1", "slug": "role", "kind": "role", "version": 1, "body": "Role\n"}],
    )
    assert len(defs) == 1
    assert refs[0]["snippet_version_id"] == "v1"
    assert refs[0]["kind"] == "role"


async def test_preflight_reports_secret_use_required_issue(session: AsyncSession) -> None:
    from farna.core.library_service import preflight

    await seed_secret(session, "API_KEY")
    bundle = {
        "agents": [
            _minimal_ad(
                snippet_refs=[],
                files=[],
                mcp_servers=[],
                secret_refs=[{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY"}],
            )
        ]
    }
    denied = await preflight._agent_definition_issues(session, ORG_ID, bundle, secret_use_allowed=False)
    assert any(issue.code == "secret_use_required" for issue in denied)
    allowed = await preflight._agent_definition_issues(session, ORG_ID, bundle, secret_use_allowed=True)
    assert not allowed


async def test_materialize_assigns_default_workspace_when_agent_has_none(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await seed_agent(session, name="No Workspace", slug="no-workspace-agent", kind="harness")
    agent.workspace_id = None
    await session.flush()
    default_workspace = uuid.UUID("00000000-0000-0000-0000-0000000000d9")
    ensure = AsyncMock(return_value=SimpleNamespace(id=default_workspace))
    monkeypatch.setattr("farna.db.crud.workspace.ensure_default_workspace", ensure)
    monkeypatch.setattr(session, "get_bind", lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))
    ad = _ad(
        agent_version=1,
        agent_version_status="draft",
        snippets=[{"slug": "new-role", "kind": "role", "version": 1, "name": "New Role", "body": ROLE_BODY, "config_json": {}}],
        snippet_refs=[],
        files=[],
        mcp_servers=[],
        secret_refs=[],
    )

    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=ad,
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
    )

    assert version is not None
    snippet = (await session.execute(select(Snippet).where(Snippet.slug == "new-role"))).scalar_one()
    assert snippet.workspace_id == default_workspace
    assert snippet.visibility == "org"
    ensure.assert_awaited_once()
