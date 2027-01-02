from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.core import agent_version_transfer as transfer
from farna.core import workflow_import_export
from farna.core.agent_resolution import validate_node_agent_version_bindings
from farna.core.agent_version_transfer import export_agent_version_fields, materialize_agent_version, plan_agent_version_import
from farna.core.environment_profile_pinning import AgentVersionBindingError
from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG
from farna.core.library_service.install import (
    CollectionInstallError,
    _agent_bundle_entry,
    _build_bundle_from_pins,
    _reject_non_executable_agent_bindings,
    _template_agent_entry,
)
from farna.core.secret_use import SecretUseActor
from farna.db.crud.pipeline_snapshot import _materialize_agent_fields
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.snippet import Snippet
from farna.settings import get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    create_test_engine,
    seed_agent,
    seed_mcp_server,
    seed_model_backend,
    seed_secret,
    session_factory,
)

_BLUEPRINT_SLUGS = ("implementer-base", "reviewer-base", "fixer-base")
_BASE_ROLE_POSTURE = {"read": "allow", "write": "allow", "edit": "allow", "shell": "ask", "network": "deny", "mcp": "ask", "task": "deny"}
_REVIEWER_ROLE_POSTURE = {"read": "allow", "write": "deny", "edit": "deny", "shell": "ask", "network": "deny", "mcp": "deny", "task": "deny"}
_HARNESS_LAUNCH_COMMAND = ["opencode run --model {{ model }}"]
_STACK_CHECK_COMMAND_TERMS = ("pytest", "ruff", "mypy", "vitest", "eslint", "vue-tsc")
_STACK_SPECIALIZATIONS: dict[str, dict[str, Any]] = {
    "python-implementer": {
        "id": "00000000-0000-0000-0000-0000000000b5",
        "name": "Python Implementer",
        "base": "implementer-base",
        "role_target": "implementer-role",
        "snippets": ("python-stack-preset", "migration-safety-guidance"),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the Python Implementer.",
    },
    "python-reviewer": {
        "id": "00000000-0000-0000-0000-0000000000b6",
        "name": "Python Reviewer",
        "base": "reviewer-base",
        "role_target": "reviewer-role",
        "snippets": ("python-stack-preset", "migration-safety-guidance"),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _REVIEWER_ROLE_POSTURE,
        "prompt_template": "You are the Python Reviewer.",
    },
    "python-fixer": {
        "id": "00000000-0000-0000-0000-0000000000b7",
        "name": "Python Fixer",
        "base": "fixer-base",
        "role_target": "fixer-role",
        "snippets": ("python-stack-preset", "migration-safety-guidance"),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the Python Fixer.",
    },
    "vue-typescript-implementer": {
        "id": "00000000-0000-0000-0000-0000000000b8",
        "name": "TypeScript/Vue Implementer",
        "base": "implementer-base",
        "role_target": "implementer-role",
        "snippets": ("vue-typescript-stack-preset",),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the TypeScript and Vue Implementer.",
    },
    "vue-typescript-reviewer": {
        "id": "00000000-0000-0000-0000-0000000000b9",
        "name": "TypeScript/Vue Reviewer",
        "base": "reviewer-base",
        "role_target": "reviewer-role",
        "snippets": ("vue-typescript-stack-preset",),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _REVIEWER_ROLE_POSTURE,
        "prompt_template": "You are the TypeScript and Vue Reviewer.",
    },
    "vue-typescript-fixer": {
        "id": "00000000-0000-0000-0000-0000000000ba",
        "name": "TypeScript/Vue Fixer",
        "base": "fixer-base",
        "role_target": "fixer-role",
        "snippets": ("vue-typescript-stack-preset",),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the TypeScript and Vue Fixer.",
    },
}
_GENERIC_GUIDANCE_SLUG = "generic-check-discovery-guidance"
_GENERIC_ROLES: dict[str, dict[str, Any]] = {
    "implementer": {
        "id": "00000000-0000-0000-0000-0000000000bb",
        "name": "Implementer",
        "base": "implementer-base",
        "role_target": "implementer-role",
        "snippets": (_GENERIC_GUIDANCE_SLUG,),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the Implementer.",
    },
    "reviewer": {
        "id": "00000000-0000-0000-0000-0000000000bc",
        "name": "Reviewer",
        "base": "reviewer-base",
        "role_target": "reviewer-role",
        "snippets": (_GENERIC_GUIDANCE_SLUG,),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _REVIEWER_ROLE_POSTURE,
        "prompt_template": "You are the Reviewer.",
    },
    "fixer": {
        "id": "00000000-0000-0000-0000-0000000000bd",
        "name": "Fixer",
        "base": "fixer-base",
        "role_target": "fixer-role",
        "snippets": (_GENERIC_GUIDANCE_SLUG,),
        "commands": _HARNESS_LAUNCH_COMMAND,
        "permissions": _BASE_ROLE_POSTURE,
        "prompt_template": "You are the Fixer.",
    },
}
_BASE_PROMPTS = {
    "implementer-base": "You are an Implementer.",
    "reviewer-base": "You are a Reviewer.",
    "fixer-base": "You are a Fixer.",
}
_BASE_ROLE_TARGETS = {
    "implementer-base": "implementer-role",
    "reviewer-base": "reviewer-role",
    "fixer-base": "fixer-role",
}
_STACK_PRESET_SLUGS = frozenset({"python-stack-preset", "vue-typescript-stack-preset"})
_SCOPED_GUIDANCE_SLUGS = frozenset({"migration-safety-guidance"})
_RETIRED_GENERIC_LENS_SLUGS = frozenset(
    {
        "security-review-lens",
        "sql-migration-safety-lens",
        "accessibility-review-lens",
        "python-review-correctness-lens",
        "python-review-typing-lens",
        "vue-typescript-review-correctness-lens",
        "vue-typescript-review-performance-lens",
        "python-implementation-guidance",
        "python-fix-guidance",
        "vue-typescript-implementation-guidance",
        "vue-typescript-fix-guidance",
    }
)
_BASE_SNIPPET_SLUGS = frozenset(
    {
        "agent-work-contract",
        "agent-evidence-honesty",
        "agent-scope-discipline",
        "agent-stop-safety",
        "implementer-role",
        "reviewer-role",
        "fixer-role",
        "reviewer-verdict-contract",
    }
)
_SECRET_ACTOR = SecretUseActor(organisation_id=ORG_ID, account_id=ACCOUNT_ID, org_role="admin")
_FORBIDDEN_STACK_OR_ENV_TERMS = (
    "python",
    "typescript",
    "vue",
    "sql",
    "postgres",
    "github",
    "farnalabs",
    "farnalabs.com",
    "farna.dev",
    "mod" + "ulo",
    "secretref://",
    "/home/",
    "/users/",
)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    test_engine = await create_test_engine()
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "model-management.json"
    path.write_text(json.dumps({"classes": {"builder": {"model": "gpt-test"}, "reviewer": {"model": "gpt-test"}}}), encoding="utf-8")
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


@pytest_asyncio.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = session_factory(engine)
    async with factory() as active_session, active_session.begin():
        yield active_session


def _seed_blueprint_primitive(slug: str) -> LibraryPrimitive:
    primitive = _BUILTIN_BY_SLUG[("agent", slug)]
    assert primitive.primitive_type == "agent"
    return primitive


async def _materialize_blueprint(session: AsyncSession, slug: str) -> tuple[Agent, AgentVersion]:
    primitive = _seed_blueprint_primitive(slug)
    agent = await seed_agent(session, name=primitive.name, slug=f"{slug}-source", kind="harness")
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=agent,
        ad=dict(primitive.content_json or {}),
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
        secret_use_actor=_SECRET_ACTOR,
    )
    assert version is not None
    return agent, version


def _specialization_ad(base_slug: str) -> dict[str, Any]:
    return {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "slug": "python-reviewer",
        "extends": {"agent": base_slug, "version": 1},
        "prompt_template": "Review the change with stack-specific checks while following the Reviewer contract.",
        "agent_commands": _HARNESS_LAUNCH_COMMAND,
        "permissions_json": {"shell": "deny", "mcp": "deny"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "snippets": [
            {
                "slug": "python-reviewer-role",
                "kind": "role",
                "version": 1,
                "name": "Python Reviewer Role",
                "body": "Apply the stack-specific review checklist for this change.\n",
                "config_json": {},
            },
            {
                "slug": "python-review-guidance",
                "kind": "guidance",
                "version": 1,
                "name": "Python Review Guidance",
                "body": "Inspect typed interfaces, error paths, and test coverage for the change.\n",
                "config_json": {},
            },
            {
                "slug": "python-reviewer-verdict",
                "kind": "guidance",
                "version": 1,
                "name": "Python Reviewer Verdict",
                "body": "Add stack-specific file and symbol detail to each finding when it helps the author act.\n",
                "config_json": {},
            },
        ],
        "snippet_refs": [
            {"slug": "python-reviewer-role", "version": 1, "mode": "include", "target_key": "python-reviewer-role", "ordinal": 0},
            {"slug": "python-review-guidance", "version": 1, "mode": "include", "target_key": "python-review-guidance", "ordinal": 1},
            {
                "slug": "python-reviewer-verdict",
                "version": 1,
                "mode": "override",
                "target_key": "reviewer-verdict-contract",
                "ordinal": 2,
            },
        ],
        "files": [
            {
                "path": "skill/python-review/SKILL.md",
                "mode": "include",
                "content": "---\nkind: skill\nid: python-review\ndescription: Review the change.\n---\n\nInspect the change.\n",
            }
        ],
    }


@pytest.mark.parametrize("slug", _BLUEPRINT_SLUGS)
def test_blueprint_seed_content_is_role_only_and_non_executable(slug: str) -> None:
    primitive = _seed_blueprint_primitive(slug)
    content = primitive.content_json or {}
    assert content["kind"] == "harness"
    assert content["agent_version"] == 1
    assert content["agent_version_status"] == "published"
    assert content["is_executable"] is False
    assert content["harness"] == "opencodev1"
    assert content["model_class"] == "builder"
    assert content["permissions_json"]
    assert content["snippet_refs"]
    assert content["snippets"]
    assert "model_backend_id" not in content
    assert "secret_refs" not in content
    assert "mcp_servers" not in content
    assert "files" not in content
    serialized = json.dumps(content, sort_keys=True).lower()
    for term in _FORBIDDEN_STACK_OR_ENV_TERMS:
        assert term not in serialized, f"{slug} content contains forbidden term {term!r}"
    snippet_slugs = {snippet["slug"] for snippet in content["snippets"]}
    assert {"agent-work-contract", "agent-evidence-honesty", "agent-scope-discipline", "agent-stop-safety"} <= snippet_slugs


async def test_blueprints_publish_as_non_executable_v1_agents(session: AsyncSession, registry: None) -> None:
    expected_role_targets = {
        "implementer-base": "implementer-role",
        "reviewer-base": "reviewer-role",
        "fixer-base": "fixer-role",
    }
    for slug, role_target in expected_role_targets.items():
        agent, version = await _materialize_blueprint(session, slug)
        assert version.status == "published"
        assert version.version_no == 1
        assert version.kind == "harness"
        assert version.parent_version_id is None
        assert agent.is_executable is False
        assert agent.current_version_id == version.id
        assert agent.slug == slug
        resolved = version.resolved_json or {}
        role_targets = {item["targetKey"] for item in resolved["roleSnippets"]}
        guidance_targets = {item["targetKey"] for item in resolved["guidanceSnippets"]}
        assert {"agent-work-contract", role_target} <= role_targets
        assert {"agent-evidence-honesty", "agent-scope-discipline", "agent-stop-safety"} <= guidance_targets
        assert resolved["model"]["modelClass"] == "builder"
        assert resolved["harness"] == "opencodev1"


async def test_blueprint_permissions_are_role_least_privilege(session: AsyncSession, registry: None) -> None:
    implementer, implementer_version = await _materialize_blueprint(session, "implementer-base")
    reviewer, reviewer_version = await _materialize_blueprint(session, "reviewer-base")
    fixer, fixer_version = await _materialize_blueprint(session, "fixer-base")
    assert implementer.is_executable is False
    assert reviewer.is_executable is False
    assert fixer.is_executable is False
    assert implementer_version.resolved_json["permissions"] == {"edit": "allow", "mcp": "ask", "network": "deny", "read": "allow", "shell": "ask", "task": "deny", "write": "allow"}
    assert reviewer_version.resolved_json["permissions"] == {"edit": "deny", "mcp": "ask", "network": "deny", "read": "allow", "shell": "ask", "task": "deny", "write": "deny"}
    assert fixer_version.resolved_json["permissions"] == {"edit": "allow", "mcp": "ask", "network": "deny", "read": "allow", "shell": "ask", "task": "deny", "write": "allow"}


async def test_reviewer_blueprint_carries_verdict_contract(session: AsyncSession, registry: None) -> None:
    _agent, version = await _materialize_blueprint(session, "reviewer-base")
    resolved = version.resolved_json or {}
    guidance_by_target = {item["targetKey"]: item for item in resolved["guidanceSnippets"]}
    verdict = guidance_by_target["reviewer-verdict-contract"]
    body = verdict["body"]
    assert "APPROVE or REQUEST_CHANGES" in body
    assert "critical, major, or minor" in body
    assert "Severity definitions" in body
    assert "critical: data loss or corruption" in body
    assert "major: a correctness bug" in body
    assert "minor: a style preference" in body
    assert "Must block." in body
    assert "Must not block." in body
    assert "Request changes when at least one finding is critical or major" in body
    assert "Approve when no critical or major finding remains" in body
    assert "minor notes" in body
    assert "Do not block on style preferences" in body
    assert "Evidence sufficiency" in body
    assert "never block on speculation" in body
    assert "Choose APPROVE only when no blocking finding remains" not in body


async def test_proof_specialization_extends_blueprint_inherits_and_overrides_without_copying(session: AsyncSession, registry: None) -> None:
    base_agent, base_version = await _materialize_blueprint(session, "reviewer-base")
    assert base_agent.is_executable is False
    child_agent = await seed_agent(session, name="Python Reviewer", slug="python-reviewer-source", kind="harness")
    child_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=child_agent,
        ad=_specialization_ad("reviewer-base"),
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert child_version is not None
    assert child_version.parent_version_id == base_version.id
    assert child_version.status == "published"
    assert child_version.version_no == 1
    assert child_version.kind == "harness"
    assert child_agent.is_executable is True
    assert child_agent.slug == "python-reviewer"

    resolved = child_version.resolved_json or {}
    role_by_target = {item["targetKey"]: item for item in resolved["roleSnippets"]}
    guidance_by_target = {item["targetKey"]: item for item in resolved["guidanceSnippets"]}
    base_resolved = base_version.resolved_json or {}
    base_roles = {item["targetKey"]: item for item in base_resolved["roleSnippets"]}
    assert role_by_target["agent-work-contract"]["body"] == base_roles["agent-work-contract"]["body"]
    assert role_by_target["agent-work-contract"]["origin"] == "parent"
    assert role_by_target["reviewer-role"]["body"] == base_roles["reviewer-role"]["body"]
    assert role_by_target["reviewer-role"]["origin"] == "parent"
    assert role_by_target["python-reviewer-role"]["origin"] == "version"
    assert "python-reviewer-role" not in base_roles
    assert guidance_by_target["agent-evidence-honesty"]["origin"] == "parent"
    assert guidance_by_target["agent-scope-discipline"]["origin"] == "parent"
    assert guidance_by_target["python-review-guidance"]["origin"] == "version"
    verdict = guidance_by_target["reviewer-verdict-contract"]
    assert verdict["origin"] == "override"
    assert "stack-specific file and symbol detail" in verdict["body"]
    assert "APPROVE or REQUEST_CHANGES" not in verdict["body"]
    assert resolved["files"][0]["path"] == "skill/python-review/SKILL.md"
    assert resolved["files"][0]["origin"] == "version"
    assert child_version.agent_commands == _HARNESS_LAUNCH_COMMAND
    assert resolved["model"]["modelClass"] == "builder"
    assert resolved["harness"] == "opencodev1"
    assert resolved["permissions"] == {"edit": "deny", "mcp": "deny", "network": "deny", "read": "allow", "shell": "deny", "task": "deny", "write": "deny"}
    assert resolved["provenance"]["parent"]["chain"] == [str(base_version.id)]

    exported = await export_agent_version_fields(session, child_agent, child_version, [], [])
    assert exported["parent_version_id"] == str(base_version.id)
    assert exported["extends"] == {"agent": "reviewer-base", "version": 1}
    assert exported["is_executable"] is True
    assert exported["agent_commands"] == _HARNESS_LAUNCH_COMMAND
    exported_targets = {ref["target_key"] for ref in exported["snippet_refs"]}
    assert exported_targets == {"python-reviewer-role", "python-review-guidance", "reviewer-verdict-contract"}
    assert "agent-work-contract" not in exported_targets
    base_exported = await export_agent_version_fields(session, base_agent, base_version, [], [])
    assert base_exported["is_executable"] is False
    assert base_exported["parent_version_id"] is None


@pytest.mark.parametrize("slug", tuple(_STACK_SPECIALIZATIONS))
def test_stack_specialization_seed_content(slug: str) -> None:
    expected = _STACK_SPECIALIZATIONS[slug]
    primitive = _seed_blueprint_primitive(slug)
    content = primitive.content_json or {}
    assert str(primitive.id) == expected["id"]
    assert primitive.name == expected["name"]
    assert primitive.primitive_type == "agent"
    assert content["kind"] == "harness"
    assert content["agent_version"] == 1
    assert content["agent_version_source"] == "library"
    assert content["agent_version_status"] == "published"
    assert content["is_executable"] is True
    assert content["extends"] == {"agent": expected["base"], "version": 1}
    assert "parent_version_id" not in content
    assert content["harness"] == "opencodev1"
    assert content["model_class"] == "builder"
    assert content["required_environment_capabilities"] == ["harness:opencodev1"]
    assert content["prompt_template"] == expected["prompt_template"]
    assert content["agent_commands"] == expected["commands"]
    assert content["permissions_json"] == expected["permissions"]
    assert not content["mcp_servers"]
    assert not content["secret_refs"]
    assert not content.get("files")
    assert "skill/" not in json.dumps(content)
    expected_snippet_slugs = set(expected["snippets"])
    snippet_slugs = {snippet["slug"] for snippet in content["snippets"]}
    assert snippet_slugs == expected_snippet_slugs
    assert snippet_slugs.isdisjoint(_BASE_SNIPPET_SLUGS)
    assert snippet_slugs.isdisjoint(_RETIRED_GENERIC_LENS_SLUGS)
    assert {snippet["kind"] for snippet in content["snippets"]} == {"guidance"}
    assert {ref["target_key"] for ref in content["snippet_refs"]} == expected_snippet_slugs
    assert {ref["mode"] for ref in content["snippet_refs"]} == {"include"}
    for snippet in content["snippets"]:
        config = snippet["config_json"]
        if snippet["slug"] in _SCOPED_GUIDANCE_SLUGS:
            assert config["load"] == "scoped"
            assert config["emit"] == "router"
            assert config["scope"]
            assert config["safety"] is False
        else:
            assert snippet["slug"] in _STACK_PRESET_SLUGS
            assert not config


def test_stack_specializations_launch_the_harness_not_the_stack_checks() -> None:
    starter = _seed_blueprint_primitive("harness-agent-starter")
    starter_commands = (starter.content_json or {})["agent_commands"]
    assert starter_commands == _HARNESS_LAUNCH_COMMAND
    for slug in _STACK_SPECIALIZATIONS:
        content = _seed_blueprint_primitive(slug).content_json or {}
        commands = content["agent_commands"]
        assert commands == starter_commands
        for command in commands:
            for term in _STACK_CHECK_COMMAND_TERMS:
                assert term not in command


@pytest.mark.parametrize("slug", tuple(_GENERIC_ROLES))
def test_generic_role_seed_content(slug: str) -> None:
    expected = _GENERIC_ROLES[slug]
    primitive = _seed_blueprint_primitive(slug)
    content = primitive.content_json or {}
    assert str(primitive.id) == expected["id"]
    assert primitive.name == expected["name"]
    assert primitive.primitive_type == "agent"
    description = primitive.description.lower()
    assert "generic default" in description
    assert "stack-independent" in description
    assert "optional presets" in description
    for tag in ("agent", "harness", "generic", "starter", "default", slug):
        assert tag in primitive.tags
    assert content["kind"] == "harness"
    assert content["agent_version"] == 1
    assert content["agent_version_source"] == "library"
    assert content["agent_version_status"] == "published"
    assert content["is_executable"] is True
    assert content["slug"] == slug
    assert content["extends"] == {"agent": expected["base"], "version": 1}
    assert "parent_version_id" not in content
    assert content["harness"] == "opencodev1"
    assert content["model_class"] == "builder"
    assert content["required_environment_capabilities"] == ["harness:opencodev1"]
    assert content["prompt_template"] == expected["prompt_template"]
    assert content["agent_commands"] == expected["commands"]
    assert content["permissions_json"] == expected["permissions"]
    assert not content["mcp_servers"]
    assert not content["secret_refs"]
    assert not content.get("files")
    assert "skill/" not in json.dumps(content)
    expected_snippet_slugs = set(expected["snippets"])
    snippet_slugs = {snippet["slug"] for snippet in content["snippets"]}
    assert snippet_slugs == expected_snippet_slugs
    assert snippet_slugs.isdisjoint(_BASE_SNIPPET_SLUGS)
    assert snippet_slugs.isdisjoint(_STACK_PRESET_SLUGS)
    assert snippet_slugs.isdisjoint(_SCOPED_GUIDANCE_SLUGS)
    assert snippet_slugs.isdisjoint(_RETIRED_GENERIC_LENS_SLUGS)
    assert {snippet["kind"] for snippet in content["snippets"]} == {"guidance"}
    assert {ref["target_key"] for ref in content["snippet_refs"]} == expected_snippet_slugs
    assert {ref["mode"] for ref in content["snippet_refs"]} == {"include"}
    for snippet in content["snippets"]:
        assert not snippet["config_json"]
        body = snippet["body"]
        assert "inspect" in body
        assert "CI" in body
        assert "test, lint, type-check" in body
        assert len(body) < 800
    serialized = json.dumps(content, sort_keys=True).lower()
    for term in _FORBIDDEN_STACK_OR_ENV_TERMS:
        assert term not in serialized, f"{slug} content contains forbidden term {term!r}"
    for term in ("fastapi", "pydantic", "pnpm"):
        assert term not in serialized
    if slug == "reviewer":
        assert content["permissions_json"]["edit"] == "deny"
        assert content["permissions_json"]["write"] == "deny"
        assert content["permissions_json"]["mcp"] == "deny"
    else:
        assert content["permissions_json"]["edit"] == "allow"
        assert content["permissions_json"]["write"] == "allow"
        assert content["permissions_json"]["mcp"] == "ask"


def test_generic_roles_share_one_discovery_guidance_snippet() -> None:
    occurrences: list[dict[str, Any]] = []
    for slug in _GENERIC_ROLES:
        content = _seed_blueprint_primitive(slug).content_json or {}
        occurrences.extend(snippet for snippet in content["snippets"] if snippet["slug"] == _GENERIC_GUIDANCE_SLUG)
    assert len(occurrences) == 3
    assert len({json.dumps(item, sort_keys=True) for item in occurrences}) == 1


def test_generic_roles_launch_the_harness_not_stack_commands() -> None:
    for slug in _GENERIC_ROLES:
        content = _seed_blueprint_primitive(slug).content_json or {}
        commands = content["agent_commands"]
        assert commands == _HARNESS_LAUNCH_COMMAND
        for command in commands:
            for term in _STACK_CHECK_COMMAND_TERMS:
                assert term not in command


@pytest.mark.parametrize("slug", tuple(_GENERIC_ROLES))
async def test_generic_role_composes_onto_its_base(session: AsyncSession, registry: None, slug: str) -> None:
    from farna.core.library_service import preflight

    expected = _GENERIC_ROLES[slug]
    base_agent, base_version = await _materialize_blueprint(session, expected["base"])
    assert base_agent.is_executable is False
    primitive = _seed_blueprint_primitive(slug)
    entry = _agent_bundle_entry(primitive, {})
    assert entry["slug"] == slug
    assert entry["is_executable"] is True
    assert entry["extends"] == {"agent": expected["base"], "version": 1}
    issues = await preflight._agent_definition_issues(session, ORG_ID, {"agents": [entry]})
    assert not issues
    child_agent = await seed_agent(session, name=primitive.name, slug=f"{slug}-source", kind="harness")
    child_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=child_agent,
        ad=entry,
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert child_version is not None
    assert child_version.parent_version_id == base_version.id
    assert child_version.status == "published"
    assert child_version.version_no == 1
    assert child_version.kind == "harness"
    assert child_version.agent_commands == expected["commands"]
    assert child_agent.is_executable is True
    assert child_agent.slug == slug

    resolved = child_version.resolved_json or {}
    base_resolved = base_version.resolved_json or {}
    child_roles = {item["targetKey"]: item for item in resolved["roleSnippets"]}
    base_roles = {item["targetKey"]: item for item in base_resolved["roleSnippets"]}
    child_guidance = {item["targetKey"]: item for item in resolved["guidanceSnippets"]}
    base_guidance = {item["targetKey"]: item for item in base_resolved["guidanceSnippets"]}
    assert set(child_roles) == set(base_roles)
    assert {"agent-work-contract", expected["role_target"]} <= set(child_roles)
    for target_key, base_item in base_roles.items():
        assert child_roles[target_key]["origin"] == "parent"
        assert child_roles[target_key]["body"] == base_item["body"]
    assert set(base_guidance) <= set(child_guidance)
    for target_key, base_item in base_guidance.items():
        assert child_guidance[target_key]["origin"] == "parent"
        assert child_guidance[target_key]["body"] == base_item["body"]
    expected_snippet_slugs = set(expected["snippets"])
    assert set(child_guidance) == set(base_guidance) | expected_snippet_slugs
    assert child_guidance[_GENERIC_GUIDANCE_SLUG]["origin"] == "version"
    assert child_guidance[_GENERIC_GUIDANCE_SLUG]["body"].strip()
    if slug == "reviewer":
        verdict = child_guidance["reviewer-verdict-contract"]
        assert verdict["origin"] == "parent"
        assert "APPROVE or REQUEST_CHANGES" in verdict["body"]
        assert "Severity definitions" in verdict["body"]
    assert set(child_guidance).isdisjoint(_STACK_PRESET_SLUGS)
    assert set(child_guidance).isdisjoint(_SCOPED_GUIDANCE_SLUGS)
    assert not resolved["files"]
    assert resolved["permissions"] == expected["permissions"]
    if slug == "reviewer":
        assert base_resolved["permissions"]["mcp"] == "ask"
        assert resolved["permissions"]["edit"] == "deny"
        assert resolved["permissions"]["write"] == "deny"
        assert resolved["permissions"]["mcp"] == "deny"
    else:
        assert resolved["permissions"]["edit"] == "allow"
        assert resolved["permissions"]["write"] == "allow"
        assert resolved["permissions"]["shell"] == "ask"
        assert resolved["permissions"]["network"] == "deny"
        assert resolved["permissions"]["mcp"] == "ask"
        assert resolved["permissions"]["task"] == "deny"
    assert resolved["model"]["modelClass"] == "builder"
    assert resolved["harness"] == "opencodev1"
    assert resolved["requiredEnvironmentCapabilities"] == ["harness:opencodev1"]
    assert resolved["provenance"]["parent"]["chain"] == [str(base_version.id)]

    exported = await export_agent_version_fields(session, child_agent, child_version, [], [])
    assert exported["parent_version_id"] == str(base_version.id)
    assert exported["extends"] == {"agent": expected["base"], "version": 1}
    assert exported["is_executable"] is True
    exported_targets = {ref["target_key"] for ref in exported["snippet_refs"]}
    assert exported_targets == expected_snippet_slugs
    assert exported_targets.isdisjoint(base_roles)
    assert exported_targets.isdisjoint(base_guidance)

    round_trip = {**exported, "slug": f"{slug}-imported"}
    imported_agent = await seed_agent(session, name=f"{expected['name']} Imported", slug=f"{slug}-imported", kind="harness")
    imported_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=imported_agent,
        ad=round_trip,
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert imported_version is not None
    assert imported_version.parent_version_id == base_version.id
    assert imported_version.status == "published"
    imported_resolved = imported_version.resolved_json or {}
    for key in ("roleSnippets", "guidanceSnippets"):
        child_items = {item["targetKey"]: item["body"] for item in resolved[key]}
        imported_items = {item["targetKey"]: item["body"] for item in imported_resolved[key]}
        assert imported_items == child_items
    assert not imported_resolved["files"]
    assert imported_resolved["permissions"] == resolved["permissions"]
    assert imported_resolved["harness"] == resolved["harness"]
    assert imported_resolved["model"]["modelClass"] == resolved["model"]["modelClass"]


def test_stack_presets_and_scoped_guidance_are_shared_snippets() -> None:
    occurrences: dict[str, list[dict[str, Any]]] = {}
    for slug in _STACK_SPECIALIZATIONS:
        content = _seed_blueprint_primitive(slug).content_json or {}
        for snippet in content["snippets"]:
            occurrences.setdefault(snippet["slug"], []).append(snippet)
    expected_counts = {
        "python-stack-preset": 3,
        "vue-typescript-stack-preset": 3,
        "migration-safety-guidance": 3,
    }
    for snippet_slug, expected_count in expected_counts.items():
        variants = {json.dumps(item, sort_keys=True) for item in occurrences[snippet_slug]}
        assert len(variants) == 1
        assert len(occurrences[snippet_slug]) == expected_count
        snippet = occurrences[snippet_slug][0]
        assert snippet["kind"] == "guidance"
        assert snippet["version"] == 1
        assert snippet["body"].strip()
    for slug, expected in _STACK_SPECIALIZATIONS.items():
        content = _seed_blueprint_primitive(slug).content_json or {}
        attached = {snippet["slug"] for snippet in content["snippets"]}
        assert set(expected["snippets"]) <= attached


def test_no_generic_always_on_lens_attachments() -> None:
    for slug in _STACK_SPECIALIZATIONS:
        content = _seed_blueprint_primitive(slug).content_json or {}
        for snippet in content["snippets"]:
            assert snippet["slug"] not in _RETIRED_GENERIC_LENS_SLUGS
            assert snippet["slug"] in _STACK_PRESET_SLUGS or snippet["slug"] in _SCOPED_GUIDANCE_SLUGS
            if snippet["slug"] in _STACK_PRESET_SLUGS:
                assert not snippet["config_json"]
            else:
                assert snippet["config_json"]["load"] == "scoped"
                assert snippet["config_json"]["emit"] == "router"
                assert snippet["config_json"]["scope"]
                assert snippet["config_json"]["safety"] is False


def test_stack_presets_are_labelled_assumptions_and_discover_first() -> None:
    python_snippets = (_seed_blueprint_primitive("python-reviewer").content_json or {})["snippets"]
    python_body = next(snippet["body"] for snippet in python_snippets if snippet["slug"] == "python-stack-preset")
    vue_snippets = (_seed_blueprint_primitive("vue-typescript-reviewer").content_json or {})["snippets"]
    vue_body = next(snippet["body"] for snippet in vue_snippets if snippet["slug"] == "vue-typescript-stack-preset")
    for body in (python_body, vue_body):
        assert "Assumption, override if wrong" in body
        assert "Inspect" in body
        assert "CI workflows" in body
        assert "fall back" in body
        assert len(body) < 1500
    for term in ("pyproject.toml", "tox.ini", "Makefile"):
        assert term in python_body
    for term in ("tenant", "FastAPI", "Pydantic", "PostgreSQL", "ruff check .", "uv run mypy ."):
        assert term not in python_body
    for term in ("package.json", "tsconfig", "packageManager", "lockfile"):
        assert term in vue_body
    for term in ("script setup", "locale file", "locale files", "Avoid any", "pnpm exec", "vue-tsc --noEmit"):
        assert term not in vue_body


def test_agent_definitions_use_one_canonical_place_per_rule() -> None:
    definitions: list[tuple[str, dict[str, Any]]] = []
    for slug in _BLUEPRINT_SLUGS:
        content = _seed_blueprint_primitive(slug).content_json or {}
        assert content["prompt_template"] == _BASE_PROMPTS[slug]
        definitions.append((slug, content))
    for slug, expected in _STACK_SPECIALIZATIONS.items():
        content = _seed_blueprint_primitive(slug).content_json or {}
        assert content["prompt_template"] == expected["prompt_template"]
        definitions.append((slug, content))
    for slug, expected in _GENERIC_ROLES.items():
        content = _seed_blueprint_primitive(slug).content_json or {}
        assert content["prompt_template"] == expected["prompt_template"]
        definitions.append((slug, content))
    for slug, content in definitions:
        assert "- " not in content["prompt_template"]
        seen: dict[str, str] = {}
        for snippet in content["snippets"]:
            for raw_line in snippet["body"].splitlines():
                line = raw_line.strip().lower()
                if not line.startswith("- "):
                    continue
                assert line not in seen, f"{slug} repeats {line!r} in {snippet['slug']} and {seen[line]}"
                seen[line] = snippet["slug"]


def test_base_role_contracts_are_short_and_role_defining() -> None:
    defining_phrase = {
        "implementer-role": "implementation",
        "reviewer-role": "Do not edit the code under review",
        "fixer-role": "root cause",
    }
    for slug, role_target in _BASE_ROLE_TARGETS.items():
        content = _seed_blueprint_primitive(slug).content_json or {}
        role = next(snippet for snippet in content["snippets"] if snippet["slug"] == role_target)
        bullet_lines = [line for line in role["body"].splitlines() if line.strip().startswith("- ")]
        assert 1 <= len(bullet_lines) <= 4
        assert len(role["body"]) < 600
        assert defining_phrase[role_target].lower() in role["body"].lower()


def test_harness_starter_has_no_pseudo_skill_file() -> None:
    starter = _seed_blueprint_primitive("harness-agent-starter")
    content = starter.content_json or {}
    assert not content.get("files")
    assert "skill/" not in json.dumps(content)


def test_role_blueprint_docs_describe_trimmed_contract_and_shell_caveat() -> None:
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[4]
    docs = (repo_root / "docs/operations/agent-role-blueprints.md").read_text(encoding="utf-8").lower()
    for term in (
        "minimum sufficient harness",
        "one canonical place per rule",
        "opinionated",
        "override",
        "discover-first",
        "blocking",
        "interactive",
        "unattended",
        "shell: ask",
        "cannot widen an inherited permission",
        "standalone (non-extending) agent version",
        "generic default",
        "stack-independent",
        "optional presets",
    ):
        assert term in docs
    assert "must explicitly set `shell: allow` in its own agent version" not in docs
    architecture = (repo_root / "docs/architecture.md").read_text(encoding="utf-8").lower()
    assert "plus one skill file" not in architecture


@pytest.mark.parametrize("slug", tuple(_STACK_SPECIALIZATIONS))
async def test_stack_specialization_composes_onto_its_base(session: AsyncSession, registry: None, slug: str) -> None:
    from farna.core.library_service import preflight

    expected = _STACK_SPECIALIZATIONS[slug]
    base_agent, base_version = await _materialize_blueprint(session, expected["base"])
    assert base_agent.is_executable is False
    primitive = _seed_blueprint_primitive(slug)
    entry = _agent_bundle_entry(primitive, {})
    assert entry["slug"] == slug
    assert entry["is_executable"] is True
    assert entry["extends"] == {"agent": expected["base"], "version": 1}
    issues = await preflight._agent_definition_issues(session, ORG_ID, {"agents": [entry]})
    assert not issues
    child_agent = await seed_agent(session, name=primitive.name, slug=f"{slug}-source", kind="harness")
    child_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=child_agent,
        ad=entry,
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert child_version is not None
    assert child_version.parent_version_id == base_version.id
    assert child_version.status == "published"
    assert child_version.version_no == 1
    assert child_version.kind == "harness"
    assert child_version.agent_commands == expected["commands"]
    assert child_agent.is_executable is True
    assert child_agent.slug == slug

    resolved = child_version.resolved_json or {}
    base_resolved = base_version.resolved_json or {}
    child_roles = {item["targetKey"]: item for item in resolved["roleSnippets"]}
    base_roles = {item["targetKey"]: item for item in base_resolved["roleSnippets"]}
    child_guidance = {item["targetKey"]: item for item in resolved["guidanceSnippets"]}
    base_guidance = {item["targetKey"]: item for item in base_resolved["guidanceSnippets"]}
    assert set(child_roles) == set(base_roles)
    assert {"agent-work-contract", expected["role_target"]} <= set(child_roles)
    for target_key, base_item in base_roles.items():
        assert child_roles[target_key]["origin"] == "parent"
        assert child_roles[target_key]["body"] == base_item["body"]
    assert set(base_guidance) <= set(child_guidance)
    for target_key, base_item in base_guidance.items():
        assert child_guidance[target_key]["origin"] == "parent"
        assert child_guidance[target_key]["body"] == base_item["body"]
    expected_snippet_slugs = set(expected["snippets"])
    assert set(child_guidance) == set(base_guidance) | expected_snippet_slugs
    base_bodies = {item["body"] for item in [*base_resolved["roleSnippets"], *base_resolved["guidanceSnippets"]]}
    for target_key in expected_snippet_slugs:
        assert child_guidance[target_key]["origin"] == "version"
        assert child_guidance[target_key]["body"].strip()
        assert child_guidance[target_key]["body"] not in base_bodies
    if "migration-safety-guidance" in child_guidance:
        scoped = child_guidance["migration-safety-guidance"]["configJson"]
        assert scoped["load"] == "scoped"
        assert scoped["scope"]
    assert not resolved["files"]

    assert resolved["permissions"] == expected["permissions"]
    if expected["base"] == "reviewer-base":
        assert base_resolved["permissions"]["mcp"] == "ask"
        assert resolved["permissions"]["edit"] == "deny"
        assert resolved["permissions"]["write"] == "deny"
        assert resolved["permissions"]["mcp"] == "deny"
    assert resolved["model"]["modelClass"] == "builder"
    assert resolved["harness"] == "opencodev1"
    assert resolved["requiredEnvironmentCapabilities"] == ["harness:opencodev1"]
    assert resolved["provenance"]["parent"]["chain"] == [str(base_version.id)]

    exported = await export_agent_version_fields(session, child_agent, child_version, [], [])
    assert exported["parent_version_id"] == str(base_version.id)
    assert exported["extends"] == {"agent": expected["base"], "version": 1}
    assert exported["is_executable"] is True
    exported_targets = {ref["target_key"] for ref in exported["snippet_refs"]}
    assert exported_targets == expected_snippet_slugs
    assert exported_targets.isdisjoint(base_roles)
    assert exported_targets.isdisjoint(base_guidance)

    round_trip = {**exported, "slug": f"{slug}-imported"}
    imported_agent = await seed_agent(session, name=f"{expected['name']} Imported", slug=f"{slug}-imported", kind="harness")
    imported_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=imported_agent,
        ad=round_trip,
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert imported_version is not None
    assert imported_version.parent_version_id == base_version.id
    assert imported_version.status == "published"
    imported_resolved = imported_version.resolved_json or {}
    for key in ("roleSnippets", "guidanceSnippets"):
        child_items = {item["targetKey"]: item["body"] for item in resolved[key]}
        imported_items = {item["targetKey"]: item["body"] for item in imported_resolved[key]}
        assert imported_items == child_items
    assert not imported_resolved["files"]
    assert imported_resolved["permissions"] == resolved["permissions"]
    assert imported_resolved["harness"] == resolved["harness"]
    assert imported_resolved["model"]["modelClass"] == resolved["model"]["modelClass"]


async def test_shared_stack_preset_reuses_one_snippet_version(session: AsyncSession, registry: None) -> None:
    from farna.db.models.snippet import SnippetVersion

    for base_slug in ("implementer-base", "reviewer-base", "fixer-base"):
        await _materialize_blueprint(session, base_slug)
    resolved_guidance: dict[str, dict[str, Any]] = {}
    for slug in ("python-implementer", "python-reviewer", "python-fixer"):
        primitive = _seed_blueprint_primitive(slug)
        entry = _agent_bundle_entry(primitive, {})
        child_agent = await seed_agent(session, name=primitive.name, slug=f"{slug}-reuse-source", kind="harness")
        child_version = await materialize_agent_version(
            session,
            org_id=ORG_ID,
            created_by=ACCOUNT_ID,
            agent=child_agent,
            ad=entry,
            resolved_agent_fields={"kind": "harness"},
            secret_use_actor=_SECRET_ACTOR,
        )
        assert child_version is not None
        resolved_guidance[slug] = {item["targetKey"]: item for item in (child_version.resolved_json or {})["guidanceSnippets"]}
    for slug in ("python-stack-preset", "migration-safety-guidance"):
        rows = (await session.execute(select(SnippetVersion).join(Snippet, SnippetVersion.snippet_id == Snippet.id).where(Snippet.slug == slug))).scalars().all()
        assert len(rows) == 1
        shared_ids = {resolved_guidance[slug_name][slug]["snippetVersionId"] for slug_name in resolved_guidance}
        assert shared_ids == {str(rows[0].id)}


def test_non_executable_blueprint_is_never_bound_to_install_graph_nodes() -> None:
    base_primitive = _seed_blueprint_primitive("implementer-base")
    bundle = _build_bundle_from_pins([base_primitive])
    assert len(bundle["agents"]) == 1
    assert bundle["agents"][0]["is_executable"] is False
    assert not bundle["pipeline"]["graph_nodes_json"]

    template = LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        source="farna_control",
        primitive_type="pipeline_template",
        name="Blueprint Binding Template",
        slug="blueprint-binding-template",
        description="Template that attempts to bind a non-executable blueprint.",
        author="Farna Control",
        version="1.0",
        tags=[],
        content_json={
            "agents": [
                {
                    "name": "Blueprint Agent",
                    "prompt_template": "Base role.",
                    "kind": "harness",
                    "is_executable": False,
                    "agent_version": 1,
                    "agent_version_status": "draft",
                    "harness": "opencodev1",
                    "model_class": "builder",
                }
            ],
            "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
            "edges": [],
        },
        status="published",
    )
    with pytest.raises(CollectionInstallError, match="non-executable blueprint agent"):
        _build_bundle_from_pins([template])


def test_blueprint_agent_entry_preserves_executable_parent_and_extends_fields() -> None:
    primitive = LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        source="farna_control",
        primitive_type="agent",
        name="Specialized Reviewer",
        slug="specialized-reviewer",
        description="Extends a base.",
        author="Farna Control",
        version="1.0",
        tags=[],
        content_json={
            "kind": "harness",
            "is_executable": False,
            "agent_version": 1,
            "agent_version_status": "draft",
            "parent_version_id": str(uuid.uuid4()),
            "extends": {"agent": "reviewer-base", "version": 1},
        },
    )
    entry = _agent_bundle_entry(primitive, {})
    assert entry["is_executable"] is False
    assert entry["parent_version_id"] == primitive.content_json["parent_version_id"]
    assert entry["extends"] == {"agent": "reviewer-base", "version": 1}


async def test_parent_must_be_published_same_kind_and_acyclic(session: AsyncSession, registry: None) -> None:
    draft_agent = await seed_agent(session, name="Draft Parent", slug="draft-parent", kind="harness")
    draft_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=draft_agent,
        ad={
            "kind": "harness",
            "agent_version": 1,
            "agent_version_status": "draft",
            "harness": "opencodev1",
            "model_class": "builder",
            "prompt_template": "Draft role.",
        },
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert draft_version is not None
    await seed_agent(session, name="Child Agent", slug="child-agent", kind="harness")
    with pytest.raises(ValueError, match="agent_version_unpublished"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Child Agent",
            {
                "kind": "harness",
                "agent_version": 1,
                "agent_version_status": "published",
                "parent_version_id": str(draft_version.id),
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Child.",
            },
            created_by=ACCOUNT_ID,
        )

    wrong_kind_agent = await seed_agent(session, name="Inline Parent", slug="inline-parent", kind="inline_llm")
    wrong_kind_version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=wrong_kind_agent.id,
        version_no=1,
        status="published",
        kind="inline_llm",
        harness=None,
        model_class=None,
        prompt_template="Inline.",
        source="authored",
        required_environment_capabilities=[],
        permissions_json={},
        resolved_json={},
        resolved_digest="a" * 64,
        bundle_text="{}",
        bundle_digest="b" * 64,
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    session.add(wrong_kind_version)
    await session.flush()
    with pytest.raises(ValueError, match="agent_kind_mismatch"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Child Agent",
            {
                "kind": "harness",
                "agent_version": 1,
                "agent_version_status": "published",
                "parent_version_id": str(wrong_kind_version.id),
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Child.",
            },
            created_by=ACCOUNT_ID,
        )

    base_agent, base_version = await _materialize_blueprint(session, "reviewer-base")
    second_agent, second_version = await _materialize_blueprint(session, "implementer-base")
    base_version.parent_version_id = second_version.id
    second_version.parent_version_id = base_version.id
    await session.flush()
    with pytest.raises(ValueError, match="agent_parent_cycle"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Child Agent",
            {
                "kind": "harness",
                "agent_version": 1,
                "agent_version_status": "published",
                "parent_version_id": str(base_version.id),
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Child.",
            },
            created_by=ACCOUNT_ID,
        )
    assert base_agent.is_executable is False
    assert second_agent.is_executable is False


async def test_extends_unknown_parent_is_rejected(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="was not found in this organisation"):
        await plan_agent_version_import(
            session,
            ORG_ID,
            "Child Agent",
            {
                "kind": "harness",
                "agent_version": 1,
                "agent_version_status": "published",
                "extends": {"agent": "missing-base", "version": 1},
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Child.",
            },
            created_by=ACCOUNT_ID,
        )


def test_parse_is_executable_and_parent_id_variants() -> None:
    assert transfer._parse_is_executable({}, "Agent") is None
    assert transfer._parse_is_executable({"is_executable": None}, "Agent") is None
    assert transfer._parse_is_executable({"is_executable": True}, "Agent") is True
    with pytest.raises(ValueError, match="is_executable must be a boolean"):
        transfer._parse_is_executable({"is_executable": "yes"}, "Agent")
    assert transfer._parse_parent_version_id(str(uuid.uuid4()), "Agent")
    with pytest.raises(ValueError, match="parent_version_id must be a UUID"):
        transfer._parse_parent_version_id("not-a-uuid", "Agent")


async def test_extends_reference_validation_errors(session: AsyncSession) -> None:
    cases: list[tuple[Any, str]] = [
        (["not", "an", "object"], "extends must be an object"),
        ({"agent": "reviewer-base", "version": 1, "extra": True}, "unsupported keys"),
        ({"version": 1}, "requires a parent agent slug"),
        ({"agent": "Bad Slug", "version": 1}, "parent slug is invalid"),
    ]
    for raw_extends, match in cases:
        with pytest.raises(ValueError, match=match):
            await transfer._parent_version_id_from_extends(session, ORG_ID, "Child", raw_extends)
    await seed_agent(session, name="Existing Base", slug="existing-base", kind="harness")
    with pytest.raises(ValueError, match="was not found in this organisation"):
        await transfer._parent_version_id_from_extends(session, ORG_ID, "Child", {"agent": "existing-base", "version": 1})


async def test_parent_lookup_and_composition_context_reject_missing_rows(session: AsyncSession, registry: None) -> None:
    with pytest.raises(ValueError, match="does not resolve to an agent version"):
        await transfer._effective_parent_model_fields(session, ORG_ID, uuid.uuid4())
    with pytest.raises(ValueError, match="does not resolve to an agent version"):
        await transfer._parent_composition_context(session, ORG_ID, uuid.uuid4())

    base_agent, base_version = await _materialize_blueprint(session, "reviewer-base")
    chained_version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=base_agent.id,
        version_no=2,
        status="draft",
        kind="harness",
        parent_version_id=base_version.id,
        harness="opencodev1",
        model_class="builder",
        prompt_template="Chained.",
        source="authored",
        required_environment_capabilities=[],
        permissions_json={},
    )
    session.add(chained_version)
    await session.flush()
    assert await transfer._effective_parent_model_fields(session, ORG_ID, chained_version.id) == ("opencodev1", "builder")


async def test_export_parent_extends_rejects_missing_parent_or_agent(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="cannot be exported because it is missing"):
        await transfer._export_parent_extends(session, ORG_ID, SimpleNamespace(id=uuid.uuid4(), parent_version_id=uuid.uuid4()))
    parent_version = AgentVersion(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        agent_id=uuid.uuid4(),
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        prompt_template="Parent.",
        source="authored",
        required_environment_capabilities=[],
        permissions_json={},
    )
    session.add(parent_version)
    await session.flush()
    with pytest.raises(ValueError, match="parent agent cannot be exported"):
        await transfer._export_parent_extends(session, ORG_ID, SimpleNamespace(id=uuid.uuid4(), parent_version_id=parent_version.id))


def test_reject_non_executable_bindings_covers_node_and_agent_variants() -> None:
    agents: list[Any] = [
        {"id": "base", "name": "Base", "is_executable": False},
        {"id": "base-slug", "slug": "base-slug", "is_executable": False},
        {"id": "base-id", "is_executable": False},
        "not-an-agent",
        {"id": "exec", "name": "Exec", "is_executable": True},
    ]
    _reject_non_executable_agent_bindings(["not-a-node", {"id": "n-none"}, {"id": "n-other", "agent_id": "exec"}], agents)
    expected_messages = [
        ("Base", {"id": "n-label", "label": "Bound", "agent_id": "base"}),
        ("base-slug", {"id": "n-slug", "agent_id": "base-slug"}),
        ("base-id", {"agent_id": "base-id"}),
    ]
    for agent_label, node in expected_messages:
        with pytest.raises(CollectionInstallError, match=agent_label):
            _reject_non_executable_agent_bindings([node], agents)


def test_agent_bundle_entry_rejects_invalid_is_executable() -> None:
    pin = SimpleNamespace(
        id=uuid.uuid4(),
        name="Bad Executable",
        description="desc",
        slug=None,
        content_json={"agent_version": 1, "is_executable": "yes"},
    )
    with pytest.raises(CollectionInstallError, match="invalid is_executable"):
        _agent_bundle_entry(pin, {})


async def test_non_executable_blueprint_cannot_be_bound_or_minted(session: AsyncSession, registry: None) -> None:
    base_agent, base_version = await _materialize_blueprint(session, "reviewer-base")
    pinned_node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "agent_version_id": str(base_version.id),
        "agent_commands": ["run"],
    }
    with pytest.raises(AgentVersionBindingError) as pinned_exc:
        await validate_node_agent_version_bindings(session, [pinned_node], ORG_ID)
    assert pinned_exc.value.error_code == "agent_not_executable"
    plain_node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "agent_id": str(base_agent.id),
        "agent_commands": ["run"],
    }
    with pytest.raises(AgentVersionBindingError) as plain_save_exc:
        await validate_node_agent_version_bindings(session, [plain_node], ORG_ID)
    assert plain_save_exc.value.error_code == "agent_not_executable"
    executable_agent = await seed_agent(session, name="Executable Agent", slug="executable-agent", kind="harness")
    await validate_node_agent_version_bindings(
        session,
        [{"id": str(uuid.uuid4()), "node_type": "agent", "agent_id": str(executable_agent.id)}],
        ORG_ID,
    )
    await validate_node_agent_version_bindings(
        session,
        [{"id": str(uuid.uuid4()), "node_type": "agent", "agent_id": "not-a-uuid"}],
        ORG_ID,
    )
    with pytest.raises(AgentVersionBindingError) as pinned_mint_exc:
        await _materialize_agent_fields(session, [pinned_node], organisation_id=ORG_ID)
    assert pinned_mint_exc.value.error_code == "agent_not_executable"
    with pytest.raises(AgentVersionBindingError) as plain_mint_exc:
        await _materialize_agent_fields(session, [plain_node], organisation_id=ORG_ID)
    assert plain_mint_exc.value.error_code == "agent_not_executable"
    base_agent.deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    await session.flush()
    with pytest.raises(AgentVersionBindingError) as soft_deleted_save_exc:
        await validate_node_agent_version_bindings(session, [pinned_node], ORG_ID)
    assert soft_deleted_save_exc.value.error_code == "agent_not_executable"
    with pytest.raises(AgentVersionBindingError) as soft_deleted_mint_exc:
        await _materialize_agent_fields(session, [pinned_node], organisation_id=ORG_ID)
    assert soft_deleted_mint_exc.value.error_code == "agent_not_executable"
    executable_agent.prompt_template = "deleted prompt"
    executable_agent.agent_commands = ["deleted command"]
    executable_agent.deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    await session.flush()
    legacy_node = {
        "id": str(uuid.uuid4()),
        "node_type": "agent",
        "agent_id": str(executable_agent.id),
    }
    returned_agents, returned_agents_by_id, _schemas, _versions, _by_node = await _materialize_agent_fields(session, [legacy_node], organisation_id=ORG_ID)
    assert "prompt_template" not in legacy_node
    assert "agent_commands" not in legacy_node
    assert not returned_agents
    assert not returned_agents_by_id


def _published_parent_ad(slug: str, server_id: uuid.UUID, second_server_id: uuid.UUID) -> dict[str, Any]:
    return {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "slug": slug,
        "is_executable": False,
        "harness": "opencodev1",
        "model_class": "builder",
        "prompt_template": "Parent role prompt.",
        "agent_commands": ["run parent"],
        "permissions_json": {"read": "allow", "mcp": "ask"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "snippets": [
            {"slug": "parent-role", "kind": "role", "version": 1, "name": "Parent Role", "body": "Parent role body.\n", "config_json": {}},
            {"slug": "parent-guidance", "kind": "guidance", "version": 1, "name": "Parent Guidance", "body": "Parent guidance body.\n", "config_json": {}},
            {"slug": "parent-removable", "kind": "guidance", "version": 1, "name": "Parent Removable", "body": "Removable parent guidance.\n", "config_json": {}},
        ],
        "snippet_refs": [
            {"slug": "parent-role", "version": 1, "mode": "include", "target_key": "parent-role", "ordinal": 0},
            {"slug": "parent-guidance", "version": 1, "mode": "include", "target_key": "parent-guidance", "ordinal": 1},
            {"slug": "parent-removable", "version": 1, "mode": "include", "target_key": "parent-removable", "ordinal": 2},
        ],
        "files": [
            {
                "path": "skill/parent/SKILL.md",
                "mode": "include",
                "content": "---\nkind: skill\nid: parent\ndescription: Parent.\n---\n\nParent file.\n",
            },
            {
                "path": "skill/removed/SKILL.md",
                "mode": "include",
                "content": "---\nkind: skill\nid: removed\ndescription: Removed.\n---\n\nRemoved parent file.\n",
            },
        ],
        "mcp_servers": [
            {"mcp_server_id": str(server_id), "mode": "include", "tools_hash": "a" * 64, "allowed_tools": ["read"]},
            {"mcp_server_id": str(second_server_id), "mode": "include", "tools_hash": "a" * 64, "allowed_tools": ["read"]},
        ],
        "secret_refs": [
            {"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY", "purpose": "model"},
            {"env_var": "API_KEY_2", "mode": "include", "secret_key": "secretref://API_KEY_2", "purpose": "model second"},
        ],
    }


def _specialized_child_ad(parent_slug: str, server_id: uuid.UUID, second_server_id: uuid.UUID) -> dict[str, Any]:
    return {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "slug": "specialized-child",
        "is_executable": True,
        "extends": {"agent": parent_slug, "version": 1},
        "prompt_template": "Child role prompt.",
        "agent_commands": ["run child"],
        "permissions_json": {"shell": "deny"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "snippets": [
            {"slug": "child-role", "kind": "role", "version": 1, "name": "Child Role", "body": "Child role body.\n", "config_json": {}},
            {"slug": "child-guidance", "kind": "guidance", "version": 1, "name": "Child Guidance", "body": "Child guidance body.\n", "config_json": {}},
            {"slug": "parent-guidance-override", "kind": "guidance", "version": 1, "name": "Parent Guidance Override", "body": "Overridden parent guidance body.\n", "config_json": {}},
            {"slug": "child-appended", "kind": "guidance", "version": 1, "name": "Child Appended", "body": "Appended child guidance.\n", "config_json": {}},
        ],
        "snippet_refs": [
            {"slug": "child-role", "version": 1, "mode": "include", "target_key": "child-role", "ordinal": 0},
            {"slug": "child-guidance", "version": 1, "mode": "include", "target_key": "child-guidance", "ordinal": 1},
            {"slug": "parent-guidance-override", "version": 1, "mode": "override", "target_key": "parent-guidance", "ordinal": 2},
            {"slug": "child-appended", "version": 1, "mode": "append", "target_key": "child-appended", "ordinal": 3},
            {"slug": "parent-removable", "version": 1, "mode": "remove", "target_key": "parent-removable", "ordinal": 4},
        ],
        "files": [
            {
                "path": "skill/child/SKILL.md",
                "mode": "include",
                "content": "---\nkind: skill\nid: child\ndescription: Child.\n---\n\nChild file.\n",
            },
            {
                "path": "skill/parent/SKILL.md",
                "mode": "override",
                "content": "---\nkind: skill\nid: parent\ndescription: Parent override.\n---\n\nOverridden parent file.\n",
            },
            {
                "path": "skill/removed/SKILL.md",
                "mode": "remove",
            },
        ],
        "mcp_servers": [
            {"mcp_server_id": str(server_id), "mode": "override", "tools_hash": "a" * 64, "allowed_tools": ["read", "write"]},
            {"mcp_server_id": str(second_server_id), "mode": "repin", "tools_hash": "a" * 64, "allowed_tools": ["write"]},
        ],
        "secret_refs": [
            {"env_var": "API_KEY", "mode": "override", "secret_key": "secretref://API_KEY", "purpose": "child model"},
            {"env_var": "API_KEY_2", "mode": "remove"},
        ],
    }


async def test_specialization_export_round_trips_child_operations(session: AsyncSession, registry: None) -> None:
    server = await seed_mcp_server(session, tools_hash="a" * 64)
    second_server = await seed_mcp_server(session, tools_hash="a" * 64)
    second_server.name = "second-mcp"
    await seed_secret(session, "API_KEY")
    await seed_secret(session, "API_KEY_2")
    await session.flush()
    parent_agent = await seed_agent(session, name="Parent Blueprint", slug="parent-blueprint", kind="harness")
    parent_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=parent_agent,
        ad=_published_parent_ad("parent-blueprint", server.id, second_server.id),
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
        secret_use_actor=_SECRET_ACTOR,
    )
    assert parent_version is not None
    child_agent = await seed_agent(session, name="Specialized Child", slug="specialized-child", kind="harness")
    child_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=child_agent,
        ad=_specialized_child_ad("parent-blueprint", server.id, second_server.id),
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
        secret_use_actor=_SECRET_ACTOR,
    )
    assert child_version is not None
    assert child_version.parent_version_id == parent_version.id

    exported = await export_agent_version_fields(session, child_agent, child_version, [], [])
    assert exported["parent_version_id"] == str(parent_version.id)
    assert exported["extends"] == {"agent": "parent-blueprint", "version": 1}
    assert {ref["target_key"] for ref in exported["snippet_refs"]} == {
        "child-role",
        "child-guidance",
        "parent-guidance",
        "child-appended",
        "parent-removable",
    }
    refs_by_target = {ref["target_key"]: ref for ref in exported["snippet_refs"]}
    assert refs_by_target["parent-guidance"]["mode"] == "override"
    assert refs_by_target["child-appended"]["mode"] == "append"
    assert refs_by_target["parent-removable"]["mode"] == "remove"
    assert "parent-role" not in refs_by_target
    files_by_path = {item["path"]: item for item in exported["files"]}
    assert files_by_path["skill/child/SKILL.md"]["mode"] == "include"
    assert files_by_path["skill/parent/SKILL.md"]["mode"] == "override"
    assert files_by_path["skill/removed/SKILL.md"]["mode"] == "remove"
    mcp_by_id = {item["mcp_server_id"]: item for item in exported["mcp_servers"]}
    assert mcp_by_id == {
        str(server.id): {
            "mcp_server_id": str(server.id),
            "mode": "override",
            "tools_hash": "a" * 64,
            "allowed_tools": ["read", "write"],
            "mcp_server_name": server.name,
        },
        str(second_server.id): {
            "mcp_server_id": str(second_server.id),
            "mode": "repin",
            "tools_hash": "a" * 64,
            "allowed_tools": ["write"],
            "mcp_server_name": "second-mcp",
        },
    }
    assert exported["secret_refs"] == [
        {"env_var": "API_KEY", "mode": "override", "secret_key": "secretref://API_KEY", "purpose": "child model"},
        {"env_var": "API_KEY_2", "mode": "remove", "secret_key": None, "purpose": None},
    ]
    exported["parent_version_id"] = str(uuid.uuid4())

    await validate_node_agent_version_bindings(
        session,
        [{"id": str(uuid.uuid4()), "node_type": "sandbox_agent", "agent_version_id": str(child_version.id)}],
        ORG_ID,
    )
    imported_agent = await seed_agent(session, name="Specialized Child Imported", slug="specialized-child-import", kind="harness")
    imported_version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=imported_agent,
        ad=exported,
        resolved_agent_fields={"kind": "harness"},
        secret_use_allowed=True,
        secret_use_actor=_SECRET_ACTOR,
    )
    assert imported_version is not None
    assert imported_version.status == "published"
    assert imported_version.parent_version_id == parent_version.id
    assert imported_agent.is_executable is True
    original_resolved = child_version.resolved_json or {}
    imported_resolved = imported_version.resolved_json or {}
    for key in ("roleSnippets", "guidanceSnippets"):
        original_items = {item["targetKey"]: item["body"] for item in original_resolved[key]}
        imported_items = {item["targetKey"]: item["body"] for item in imported_resolved[key]}
        assert imported_items == original_items
    original_files = {item["path"]: item["content"] for item in original_resolved["files"]}
    imported_files = {item["path"]: item["content"] for item in imported_resolved["files"]}
    assert imported_files == original_files
    original_mcp = {item["mcpServerId"]: item["allowedTools"] for item in original_resolved["mcpServers"]}
    imported_mcp = {item["mcpServerId"]: item["allowedTools"] for item in imported_resolved["mcpServers"]}
    assert imported_mcp == original_mcp
    assert imported_mcp[str(server.id)] == ["read", "write"]
    assert imported_mcp[str(second_server.id)] == ["write"]
    original_secrets = {item["envVar"]: (item["reference"], item["purpose"]) for item in original_resolved["secretRefs"]}
    imported_secrets = {item["envVar"]: (item["reference"], item["purpose"]) for item in imported_resolved["secretRefs"]}
    assert imported_secrets == original_secrets
    assert imported_resolved["permissions"] == original_resolved["permissions"]
    assert imported_resolved["harness"] == original_resolved["harness"]
    assert imported_resolved["model"]["modelClass"] == original_resolved["model"]["modelClass"]

    deleted_snippet = (await session.execute(select(Snippet).where(Snippet.slug == "child-role"))).scalar_one()
    deleted_snippet.deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    await session.flush()
    after_delete = await export_agent_version_fields(session, child_agent, child_version, [], [])
    assert "child-role" not in {ref["target_key"] for ref in after_delete["snippet_refs"]}
    assert "child-guidance" in {ref["target_key"] for ref in after_delete["snippet_refs"]}


def test_agent_entity_fingerprint_tracks_is_executable() -> None:
    from farna.core.library_service.install import agent_entity_fingerprint, legacy_agent_entity_fingerprint

    agent = SimpleNamespace(
        name="Agent",
        description="desc",
        prompt_template="prompt",
        is_executable=True,
        connector_type_refs=[],
        checks=None,
        retry_policy={},
        token_budget=None,
        input_schema_id=None,
        output_schema_id=None,
        input_schema_version=None,
        output_schema_version=None,
    )
    executable_fingerprint = agent_entity_fingerprint(agent)
    legacy_fingerprint = legacy_agent_entity_fingerprint(agent)
    agent.is_executable = False
    assert agent_entity_fingerprint(agent) != executable_fingerprint
    assert legacy_agent_entity_fingerprint(agent) == legacy_fingerprint


async def test_content_drift_accepts_legacy_agent_fingerprint(session: AsyncSession) -> None:
    from farna.core.library_service.install import agent_entity_fingerprint, legacy_agent_entity_fingerprint
    from farna.core.library_service.upgrade import _content_drifted
    from tests.unit.api.farna_agents_db import seed_schema

    agent = await seed_agent(session, name="Installed Agent", slug="installed-agent", kind="harness")
    legacy_stored = legacy_agent_entity_fingerprint(agent)
    agent.is_executable = False
    await session.flush()
    assert await _content_drifted(session, ORG_ID, "agent", str(agent.id), {str(agent.id): legacy_stored}) is False
    current_stored = agent_entity_fingerprint(agent)
    agent.prompt_template = "changed"
    await session.flush()
    assert await _content_drifted(session, ORG_ID, "agent", str(agent.id), {str(agent.id): current_stored}) is True
    missing_id = str(uuid.uuid4())
    assert await _content_drifted(session, ORG_ID, "agent", missing_id, {missing_id: "stored"}) is False
    schema = await seed_schema(session, name="drift-schema")
    assert await _content_drifted(session, ORG_ID, "schema", str(schema.id), {str(schema.id): "stale"}) is True


async def test_preflight_reports_non_executable_blueprint_binding() -> None:
    from farna.core.library_service.preflight import _build_preflight_bundle

    template = LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        source="farna_control",
        primitive_type="pipeline_template",
        name="Blueprint Binding Template",
        slug="blueprint-binding-template",
        description="Template that attempts to bind a non-executable blueprint.",
        author="Farna Control",
        version="1.0",
        tags=[],
        content_json={
            "agents": [
                {
                    "name": "Blueprint Agent",
                    "prompt_template": "Base role.",
                    "kind": "harness",
                    "is_executable": False,
                    "agent_version": 1,
                    "agent_version_status": "draft",
                    "harness": "opencodev1",
                    "model_class": "builder",
                }
            ],
            "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
            "edges": [],
        },
        status="published",
    )
    bundle, issues = await _build_preflight_bundle(MagicMock(), ORG_ID, template)
    assert bundle is None
    assert issues[0].code == "bundle_unbuildable"
    assert "non-executable blueprint agent" in issues[0].detail


async def test_template_agent_entry_threads_parent_link_and_materialises_relationship(session: AsyncSession, registry: None) -> None:
    _base_agent, base_version = await _materialize_blueprint(session, "reviewer-base")
    tmpl_agent = {**_specialization_ad("reviewer-base"), "name": "Template Child", "parent_version_id": str(base_version.id)}
    entry = _template_agent_entry(tmpl_agent, str(uuid.uuid4()), {})
    assert entry["is_executable"] is True
    assert entry["extends"] == {"agent": "reviewer-base", "version": 1}
    assert entry["parent_version_id"] == str(base_version.id)
    child_agent = await seed_agent(session, name="Template Child", slug="template-child", kind="harness")
    version = await materialize_agent_version(
        session,
        org_id=ORG_ID,
        created_by=ACCOUNT_ID,
        agent=child_agent,
        ad=entry,
        resolved_agent_fields={"kind": "harness"},
        secret_use_actor=_SECRET_ACTOR,
    )
    assert version is not None
    assert version.parent_version_id == base_version.id
    assert version.status == "published"


async def test_legacy_bundle_import_preserves_non_executable_agent() -> None:
    engine = await _create_full_import_engine()
    try:
        factory = session_factory(engine)
        async with factory() as session, session.begin():
            export_agent_id = str(uuid.uuid4())
            bundle = {
                "format_version": workflow_import_export.BUNDLE_FORMAT_VERSION,
                "pipeline": {
                    "name": "Legacy Blueprint Import",
                    "description": "d",
                    "graph_nodes_json": [],
                    "retry_policy": {},
                    "node_timeout_seconds": 300,
                    "run_context_defaults": {},
                },
                "agents": [
                    {
                        "id": export_agent_id,
                        "name": "Legacy Blueprint",
                        "prompt_template": "Base role.",
                        "kind": "inline_llm",
                        "is_executable": False,
                    }
                ],
                "schemas": [],
                "model_backends": [],
                "edges": [],
            }
            result = await workflow_import_export.materialize_import(session, ORG_ID, ACCOUNT_ID, bundle)
            agent_id = uuid.UUID(result["agents"][export_agent_id])
            agent = (await session.execute(select(Agent).where(Agent.id == agent_id))).scalar_one()
            assert agent.is_executable is False
    finally:
        await engine.dispose()


async def test_legacy_bundle_import_rejects_non_boolean_is_executable() -> None:
    engine = await _create_full_import_engine()
    try:
        factory = session_factory(engine)
        async with factory() as session, session.begin():
            bundle = {
                "format_version": workflow_import_export.BUNDLE_FORMAT_VERSION,
                "pipeline": {
                    "name": "Invalid Flag Import",
                    "description": "d",
                    "graph_nodes_json": [],
                    "retry_policy": {},
                    "node_timeout_seconds": 300,
                    "run_context_defaults": {},
                },
                "agents": [
                    {
                        "id": str(uuid.uuid4()),
                        "name": "Broken Flag Agent",
                        "prompt_template": "Base role.",
                        "kind": "inline_llm",
                        "is_executable": "no",
                    }
                ],
                "schemas": [],
                "model_backends": [],
                "edges": [],
            }
            with pytest.raises(ValueError, match="is_executable must be a boolean"):
                await workflow_import_export.materialize_import(session, ORG_ID, ACCOUNT_ID, bundle)
    finally:
        await engine.dispose()


async def _create_full_import_engine() -> AsyncEngine:
    from farna.db.models import Base

    engine = await create_test_engine()
    extra_tables = ("pipeline_edges", "library_primitives", "teams", "connector_instances", "workspaces")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Base.metadata.tables[name] for name in extra_tables],
            )
        )
    return engine


async def test_template_companion_agent_preserves_non_executable(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from farna.api.routes import library as library_routes

    backend = await seed_model_backend(session)
    primitive = SimpleNamespace(
        id=uuid.uuid4(),
        name="Legacy Template Blueprint",
        slug="legacy-template-blueprint",
        description="Template blueprint.",
        content_json={
            "kind": "inline_llm",
            "is_executable": False,
            "prompt_template": "Base role.",
        },
    )
    monkeypatch.setattr(library_routes, "get_primitive_by_slug", AsyncMock(return_value=primitive))
    monkeypatch.setattr(library_routes, "get_library_primitive", AsyncMock(return_value=None))
    monkeypatch.setattr(library_routes, "_select_template_agent_model_backend", AsyncMock(return_value=backend.id))
    monkeypatch.setattr(library_routes, "append_audit_event", AsyncMock())
    agent_id = await library_routes._materialise_template_agent(
        session,
        org_id=ORG_ID,
        account_id=ACCOUNT_ID,
        slug="legacy-template-blueprint",
    )
    assert agent_id is not None
    agent = (await session.execute(select(Agent).where(Agent.id == agent_id))).scalar_one()
    assert agent.is_executable is False
