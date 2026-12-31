"""FAR-3777 Starter Factory collection, generic recipes and preflight compatibility."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import jmespath
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.core import agent_version_transfer as transfer
from farna.core.graph_validator import GraphValidator
from farna.core.library_service import _BUILTIN_BY_SLUG, copy_to_adapt
from farna.core.library_service import preflight as preflight_mod
from farna.core.library_service._seed_data import (
    _STARTER_FACTORY_COLLECTION_SLUG,
    _STARTER_FIX_CI_SLUG,
    _STARTER_ISSUE_TO_PR_SLUG,
    _STARTER_PR_REVIEW_SLUG,
    BUILTIN_TRUST_SOURCE,
)
from farna.core.library_service.install import (
    CollectionInstallError,
    _agent_parent_identity,
    _build_bundle_from_pins,
    _build_install_bundle,
    _expand_template_agent_reference_pins,
    _find_reusable_org_agent,
    _order_agent_pins_by_extends,
    _prepare_install_bundle,
    _resolve_agent_chain_primitives,
    _template_agent_refs_in_pin,
    _template_node_entry,
    install_collection,
    install_library_item,
)
from farna.core.library_service.preflight import preflight_bundle
from farna.core.secret_use import SecretUseActor
from farna.db.crud.agent import update_agent
from farna.db.models import Base
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_edge import PipelineEdge
from farna.db.models.snippet import Snippet, SnippetVersion
from farna.settings import get_settings
from tests.unit.api.farna_agents_db import (
    ACCOUNT_ID,
    ORG_ID,
    create_test_engine,
    seed_agent,
    seed_model_backend,
    session_factory,
)

_COLLECTION = ("library_collection", _STARTER_FACTORY_COLLECTION_SLUG)
_RECIPE_SLUGS = (_STARTER_ISSUE_TO_PR_SLUG, _STARTER_PR_REVIEW_SLUG, _STARTER_FIX_CI_SLUG)
_BASE_SLUGS = ("implementer-base", "reviewer-base", "fixer-base")
_ROLE_SLUGS = ("implementer", "reviewer", "fixer")
_SHARED_SNIPPETS = {
    "agent-work-contract",
    "agent-evidence-honesty",
    "agent-scope-discipline",
    "agent-stop-safety",
    "implementer-role",
    "reviewer-role",
    "fixer-role",
    "reviewer-verdict-contract",
    "generic-check-discovery-guidance",
}
_OPTIONAL_STACK_SNIPPETS = {"python-stack-preset", "vue-typescript-stack-preset", "migration-safety-guidance"}
_EXTRA_TABLES = (
    "pipeline_edges",
    "workspaces",
    "library_primitives",
    "teams",
    "connector_instances",
    "collection_install",
    "collection_install_entity",
    "checks",
)


def _sandbox_review_state(decision: str, *, legacy_format: bool) -> dict[str, Any]:
    """Build the real sandbox_agent envelope state a reviewer node emits."""
    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_node_envelope, _SandboxNodeOutput

    output = _SandboxNodeOutput(
        status="completed",
        summary="review complete",
        exit_code=0,
        wall_clock_time_ms=1,
        cost_estimate_usd=0.0,
        output_json={"decision": decision, "summary": "review", "findings": []},
    )
    envelope = _build_sandbox_node_envelope(node_id="review-change", output=output, legacy_format=legacy_format)
    state: dict[str, Any] = {"artifacts": envelope["artifacts"], "output": envelope["output"]}
    if not legacy_format:
        state["telemetry"] = envelope["telemetry"]
    return state


def _sandbox_loop_review_state(*, legacy_format: bool) -> dict[str, Any]:
    """State after a request-changes loop where the latest review approves."""
    from farna.core.pipeline_engine.node_sandbox_commands import _build_sandbox_node_envelope, _SandboxNodeOutput

    def _envelope(node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        output = _SandboxNodeOutput(
            status="completed",
            summary="node complete",
            exit_code=0,
            wall_clock_time_ms=1,
            cost_estimate_usd=0.0,
            output_json=payload,
        )
        return _build_sandbox_node_envelope(node_id=node_id, output=output, legacy_format=legacy_format)

    prior_request = _envelope("review-change", {"decision": "REQUEST_CHANGES", "summary": "changes", "findings": []})
    fix = _envelope("fix-review-findings", {"summary": "fixed"})
    latest_approve = _envelope("review-change", {"decision": "APPROVE", "summary": "ok", "findings": []})
    state: dict[str, Any] = {
        "artifacts": [*prior_request["artifacts"], *fix["artifacts"], *latest_approve["artifacts"]],
        "output": latest_approve["output"],
    }
    if not legacy_format:
        state["telemetry"] = latest_approve["telemetry"]
    return state


def _primitive(key: tuple[str, str]) -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[key]


def _collection() -> LibraryPrimitive:
    return _primitive(_COLLECTION)


def _recipe(slug: str) -> LibraryPrimitive:
    return _primitive(("pipeline_template", slug))


def _admin_actor() -> SecretUseActor:
    return SecretUseActor(organisation_id=ORG_ID, account_id=ACCOUNT_ID, org_role="admin")


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    test_engine = await create_test_engine()
    async with test_engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Base.metadata.tables[name] for name in _EXTRA_TABLES],
            )
        )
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


async def _install_starter_factory(session: AsyncSession) -> Any:
    await seed_model_backend(session)
    return await install_collection(
        session,
        ORG_ID,
        ACCOUNT_ID,
        _collection().id,
        secret_use_allowed=True,
        secret_use_actor=_admin_actor(),
    )


async def _install_recipe(session: AsyncSession, slug: str) -> Any:
    return await install_library_item(
        session,
        ORG_ID,
        ACCOUNT_ID,
        _recipe(slug).id,
        secret_use_allowed=True,
        secret_use_actor=_admin_actor(),
    )


def _pipeline_graph(pipeline: Pipeline, edges: list[PipelineEdge]) -> dict[str, Any]:
    return {
        "nodes": list(pipeline.graph_nodes_json or []),
        "edges": [
            {
                "id": str(edge.id),
                "source": str(edge.source_node_id),
                "target": str(edge.target_node_id),
                "type": edge.edge_type,
                "hitl_review_config": edge.hitl_review_config,
                "condition_expression": edge.condition_expression,
                "source_port": edge.source_port,
                "target_port": edge.target_port,
            }
            for edge in edges
        ],
    }


async def _assert_pipeline_valid(session: AsyncSession, pipeline: Pipeline) -> list[Any]:
    edges = list((await session.execute(select(PipelineEdge).where(PipelineEdge.pipeline_id == pipeline.id))).scalars().all())
    graph = _pipeline_graph(pipeline, edges)
    result = await GraphValidator().validate_definition(
        graph,
        session,
        pipeline_name=pipeline.name,
        org_id=ORG_ID,
    )
    errors = [issue for issue in result.issues if issue.severity == "error"]
    assert not errors, [(issue.code, issue.message) for issue in errors]
    return edges


# ---------------------------------------------------------------------------
# Catalogue seeds
# ---------------------------------------------------------------------------


def _planned_parent(
    *,
    slug: str,
    version_no: int = 1,
    published: bool = True,
    kind: str = "harness",
    ancestor_count: int = 0,
) -> transfer.PlannedParentVersion:
    ancestors = {
        str(uuid.uuid4()): transfer.AgentVersionInput(
            id=str(uuid.uuid4()),
            agent_id=str(uuid.uuid4()),
            organisation_id=str(ORG_ID),
            version_no=1,
            status="published",
            kind="harness",
            harness="opencodev1",
            model_class="builder",
        )
        for _ in range(ancestor_count)
    }
    fields: dict[str, Any] = {
        "harness": "opencodev1",
        "model_class": "builder",
        "permissions_json": {"read": "allow"},
        "required_environment_capabilities": ["harness:opencodev1"],
        "parent_version_id": None,
    }
    return transfer.PlannedParentVersion(
        version_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        slug=slug,
        version_no=version_no,
        kind=kind,
        published=published,
        effective_harness="opencodev1",
        effective_model_class="builder",
        parent_version_id=None,
        version_fields=fields,
        snippet_rows=(),
        snippet_inputs={},
        file_rows=(),
        mcp_rows=(),
        secret_rows=(),
        composition_ancestors=ancestors,
        parent_snippet_inputs={},
    )


class TestStarterFactoryCatalogue:
    def test_collection_metadata_and_pins_put_bases_before_generic_roles(self) -> None:
        collection = _collection()
        content = collection.content_json or {}
        assert collection.name == "Starter Factory"
        assert collection.primitive_type == "library_collection"
        assert collection.status == "published"
        assert str(collection.id) == "00000000-0000-0000-0000-000000000133"
        assert collection.version == "1.0"
        assert {"library_collection", "starter-factory", "starter"} <= set(collection.tags)
        assert content["trust_header"] == {"source": BUILTIN_TRUST_SOURCE, "verified": True}
        assert content["manifest_pins"] == [
            {"slug": "implementer-base", "version": "1.0"},
            {"slug": "reviewer-base", "version": "1.0"},
            {"slug": "fixer-base", "version": "1.0"},
            {"slug": "implementer", "version": "1.0"},
            {"slug": "reviewer", "version": "1.0"},
            {"slug": "fixer", "version": "1.0"},
        ]
        assert content["prerequisites"] == [{"kind": "model_backend", "label": "One model backend"}]
        assert "connector_requirements" not in content
        assert content["shared_snippets"] == [
            "agent-work-contract",
            "agent-evidence-honesty",
            "agent-scope-discipline",
            "agent-stop-safety",
            "implementer-role",
            "reviewer-role",
            "fixer-role",
            "reviewer-verdict-contract",
            "generic-check-discovery-guidance",
        ]

    def test_collection_has_no_stack_specialization_content_and_no_efficacy_claim(self) -> None:
        collection = _collection()
        serialized = json.dumps(collection.content_json, sort_keys=True).lower()
        for forbidden in ("python", "vue", "typescript", "stack-preset", "superior", "benchmark"):
            assert forbidden not in serialized
        assert "optional" in serialized
        assert "no connector" in (collection.description or "").lower()

    def test_collection_base_and_role_metadata(self) -> None:
        content = _collection().content_json or {}
        assert content["base_blueprints"] == [
            {"slug": "implementer-base", "version": 1, "executable": False},
            {"slug": "reviewer-base", "version": 1, "executable": False},
            {"slug": "fixer-base", "version": 1, "executable": False},
        ]
        assert content["roles"] == [
            {"slug": "implementer", "version": 1, "extends": {"agent": "implementer-base", "version": 1}},
            {"slug": "reviewer", "version": 1, "extends": {"agent": "reviewer-base", "version": 1}},
            {"slug": "fixer", "version": 1, "extends": {"agent": "fixer-base", "version": 1}},
        ]
        assert content["recipes"] == [
            {"slug": _STARTER_ISSUE_TO_PR_SLUG, "version": 1},
            {"slug": _STARTER_PR_REVIEW_SLUG, "version": 1},
            {"slug": _STARTER_FIX_CI_SLUG, "version": 1},
        ]

    @pytest.mark.parametrize(
        ("slug", "expected_id", "node_count"),
        [
            (_STARTER_ISSUE_TO_PR_SLUG, "00000000-0000-0000-0000-000000000130", 4),
            (_STARTER_PR_REVIEW_SLUG, "00000000-0000-0000-0000-000000000131", 1),
            (_STARTER_FIX_CI_SLUG, "00000000-0000-0000-0000-000000000132", 1),
        ],
    )
    def test_recipe_metadata_and_generic_agent_references(self, slug: str, expected_id: str, node_count: int) -> None:
        recipe = _recipe(slug)
        content = recipe.content_json or {}
        assert recipe.primitive_type == "pipeline_template"
        assert str(recipe.id) == expected_id
        assert recipe.version == "1.0"
        assert {"pipeline_template", "starter-factory", "starter"} <= set(recipe.tags)
        assert not content["agents"]
        assert len(content["graph_nodes"]) == node_count
        assert "connector_requirements" in content
        assert content["connector_type_refs"] == ["github"]
        for node in content["graph_nodes"]:
            assert "connector_binding" not in node
            if node["node_type"] == "sandbox_agent":
                assert node["agent_slug"] in _ROLE_SLUGS
                assert node["agent_version"] == 1
                assert node["template_id"] == "opencode"
                assert node["timeout_seconds"] == 1200
                assert node["model_class"] == "builder"
                assert node["agent_commands"] == ["opencode run --model {{ model }}"]
                assert "environment_profile_id" not in node
                assert node["agent_prompt"].strip()
        serialized = json.dumps(content, sort_keys=True).lower()
        for forbidden in ("python", "vue", "typescript", "implementer-base", "reviewer-base", "fixer-base"):
            assert forbidden not in serialized

    def test_issue_to_pr_graph_binds_implementer_reviewer_fixer_and_hitl_gate(self) -> None:
        content = _recipe(_STARTER_ISSUE_TO_PR_SLUG).content_json or {}
        nodes = {node["id"]: node for node in content["graph_nodes"]}
        assert nodes["implement-change"]["agent_slug"] == "implementer"
        assert nodes["review-change"]["agent_slug"] == "reviewer"
        assert nodes["review-change"]["read_only"] is True
        assert nodes["fix-review-findings"]["agent_slug"] == "fixer"
        assert nodes["approve-change"]["node_type"] == "hitl"
        assert len(nodes["approve-change"]["hitl_config"]["description"]) >= 20
        edges = content["edges"]
        assert {
            ("implement-change", "review-change", "normal"),
            ("review-change", "fix-review-findings", "conditional"),
            ("review-change", "approve-change", "normal"),
            ("fix-review-findings", "review-change", "normal"),
        } == {(edge["source_node_id"], edge["target_node_id"], edge["edge_type"]) for edge in edges}
        conditional = next(edge for edge in edges if edge["edge_type"] == "conditional")
        expression = conditional["condition_expression"]
        for legacy in (False, True):
            request_state = _sandbox_review_state("REQUEST_CHANGES", legacy_format=legacy)
            approve_state = _sandbox_review_state("APPROVE", legacy_format=legacy)
            assert "decision" not in request_state["artifacts"][0]
            assert jmespath.search(expression, request_state)
            assert not jmespath.search(expression, approve_state)
            looped = _sandbox_loop_review_state(legacy_format=legacy)
            assert not jmespath.search(expression, looped)

    def test_single_node_recipes_bind_their_generic_role(self) -> None:
        review = _recipe(_STARTER_PR_REVIEW_SLUG).content_json or {}
        assert not review["edges"]
        assert review["graph_nodes"][0]["agent_slug"] == "reviewer"
        assert review["graph_nodes"][0]["read_only"] is True
        fix = _recipe(_STARTER_FIX_CI_SLUG).content_json or {}
        assert not fix["edges"]
        assert fix["graph_nodes"][0]["agent_slug"] == "fixer"
        assert not fix["graph_nodes"][0].get("read_only")

    def test_collection_bundle_contains_only_generic_roles_and_shared_snippets(self) -> None:
        bundle = _build_bundle_from_pins([_primitive(("agent", slug)) for slug in _BASE_SLUGS + _ROLE_SLUGS])
        assert [agent["slug"] for agent in bundle["agents"]] == ["implementer-base", "reviewer-base", "fixer-base", "implementer", "reviewer", "fixer"]
        existing = {agent["slug"] for agent in bundle["agents"]}
        assert not existing.intersection({"python-implementer", "python-reviewer", "python-fixer", "vue-typescript-implementer", "vue-typescript-reviewer", "vue-typescript-fixer"})
        snippet_slugs = {snippet["slug"] for agent in bundle["agents"] for snippet in agent.get("snippets", [])}
        assert snippet_slugs == _SHARED_SNIPPETS
        assert not snippet_slugs.intersection(_OPTIONAL_STACK_SNIPPETS)
        graph_agent_ids = {node["agent_id"] for node in bundle["pipeline"]["graph_nodes_json"]}
        base_ids = {agent["id"] for agent in bundle["agents"] if agent["slug"] in _BASE_SLUGS}
        assert not graph_agent_ids.intersection(base_ids)
        assert len(graph_agent_ids) == 3
        assert not bundle["connector_requirements"]


# ---------------------------------------------------------------------------
# Collection preflight and install on a fresh org
# ---------------------------------------------------------------------------


class TestStarterFactoryInstall:
    async def test_preflight_installable_on_fresh_org_with_only_a_model_backend(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_model_backend(session)
        monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)))
        report = await preflight_bundle(session, ORG_ID, _collection(), viewer_team_id=None, role="admin", grants=None)
        assert report.installable, [(issue.code, issue.detail) for issue in report.issues]
        assert not report.issues
        assert report.model_backend is not None
        assert report.model_backend.needs_model_backend
        assert report.model_backend.present
        assert not report.unresolvable_connector_types
        assert not report.pending_connector_requirements
        assert not report.slug_collisions

    async def test_install_materialises_bases_before_generic_children_with_parent_links(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        result = await _install_starter_factory(session)
        assert result.already_installed is False
        assert result.install.status == "installed"
        manifest = result.install.resolved_manifest or {}
        assert not manifest["warnings"]
        assert len(manifest["agents"]) == 6
        assert not result.install.connector_checklist

        agents = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        by_slug = {agent.slug: agent for agent in agents}
        assert set(by_slug) == set(_BASE_SLUGS + _ROLE_SLUGS)
        for slug in _BASE_SLUGS:
            assert by_slug[slug].is_executable is False
        for slug in _ROLE_SLUGS:
            assert by_slug[slug].is_executable is True

        versions = list((await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == ORG_ID))).scalars().all())
        version_by_agent = {version.agent_id: version for version in versions}
        assert len(versions) == 6
        for base_slug, role_slug in zip(_BASE_SLUGS, _ROLE_SLUGS, strict=True):
            base_version = version_by_agent[by_slug[base_slug].id]
            role_version = version_by_agent[by_slug[role_slug].id]
            assert base_version.version_no == 1
            assert base_version.status == "published"
            assert base_version.parent_version_id is None
            assert role_version.version_no == 1
            assert role_version.status == "published"
            assert role_version.parent_version_id == base_version.id
            assert role_version.resolved_json is not None
            assert role_version.resolved_json["provenance"]["parent"]["chain"] == [str(base_version.id)]

        snippet_slugs = list((await session.execute(select(Snippet.slug).where(Snippet.organisation_id == ORG_ID))).scalars().all())
        assert set(snippet_slugs) == _SHARED_SNIPPETS
        assert len(snippet_slugs) == len(set(snippet_slugs))
        snippet_versions = list((await session.execute(select(SnippetVersion).where(SnippetVersion.organisation_id == ORG_ID))).scalars().all())
        assert len(snippet_versions) == len(_SHARED_SNIPPETS)

        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        nodes = pipeline.graph_nodes_json or []
        assert len(nodes) == 3
        bound_ids = {node["agent_id"] for node in nodes}
        role_ids = {by_slug[slug].id for slug in _ROLE_SLUGS}
        base_ids = {by_slug[slug].id for slug in _BASE_SLUGS}
        assert bound_ids == {str(agent_id) for agent_id in role_ids}
        assert not bound_ids.intersection({str(agent_id) for agent_id in base_ids})
        await _assert_pipeline_valid(session, pipeline)

    async def test_install_is_idempotent(self, session: AsyncSession, registry: None) -> None:
        first = await _install_starter_factory(session)
        counts = await _entity_counts(session)
        second = await install_collection(session, ORG_ID, ACCOUNT_ID, _collection().id, secret_use_allowed=True, secret_use_actor=_admin_actor())
        assert second.already_installed is True
        assert second.install.install_id == first.install.install_id
        assert await _entity_counts(session) == counts

    async def test_installed_agents_are_editable_and_catalogue_agents_copyable(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        await _install_starter_factory(session)
        agent = (await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID, Agent.slug == "reviewer"))).scalar_one()
        edited = await update_agent(session, agent.id, {"description": "Customised Reviewer"})
        assert edited is not None
        assert edited.description == "Customised Reviewer"
        copy = await copy_to_adapt(session, ORG_ID, _primitive(("agent", "implementer")).id, created_by=ACCOUNT_ID)
        assert copy.source == "local"
        assert copy.slug == "implementer-copy"
        assert copy.content_json["extends"] == {"agent": "implementer-base", "version": 1}

    async def test_preflight_and_install_agree_when_base_slug_collides(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_agent(session, name="Existing Implementer Base", slug="implementer-base", kind="harness")
        await seed_model_backend(session)
        monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)))
        report = await preflight_bundle(session, ORG_ID, _collection(), viewer_team_id=None, role="admin", grants=None)
        assert not report.installable
        invalid = [issue for issue in report.issues if issue.code == "agent_definition_invalid"]
        assert invalid
        assert "extends parent agent 'implementer-base' version 1" in invalid[0].detail
        assert "not found in this organisation" in invalid[0].detail
        with pytest.raises(ValueError, match="extends parent agent 'implementer-base' version 1"):
            await install_collection(session, ORG_ID, ACCOUNT_ID, _collection().id, secret_use_allowed=True, secret_use_actor=_admin_actor())


async def _entity_counts(session: AsyncSession) -> tuple[int, int, int]:
    agents = len((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
    pipelines = len((await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().all())
    snippets = len((await session.execute(select(Snippet).where(Snippet.organisation_id == ORG_ID))).scalars().all())
    return agents, pipelines, snippets


# ---------------------------------------------------------------------------
# Recipes on a fresh org and after the Starter Factory collection
# ---------------------------------------------------------------------------


class TestStarterRecipes:
    @pytest.mark.parametrize("slug", _RECIPE_SLUGS)
    async def test_recipe_preflight_is_installable_with_only_a_model_backend(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
        slug: str,
    ) -> None:
        await seed_model_backend(session)
        monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)))
        report = await preflight_bundle(session, ORG_ID, _recipe(slug), viewer_team_id=None, role="admin", grants=None)
        assert report.installable, [(issue.code, issue.detail) for issue in report.issues]
        assert not report.issues
        assert report.model_backend is not None
        assert report.model_backend.present
        assert any(entry["connector_type_id"] == "github" for entry in report.pending_connector_requirements)

    async def test_pr_review_recipe_installs_on_a_fresh_org(self, session: AsyncSession, registry: None) -> None:
        await seed_model_backend(session)
        result = await _install_recipe(session, _STARTER_PR_REVIEW_SLUG)
        assert result.already_installed is False
        agents = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        by_slug = {agent.slug: agent for agent in agents}
        assert set(by_slug) == {"reviewer-base", "reviewer"}
        assert by_slug["reviewer-base"].is_executable is False
        assert by_slug["reviewer"].is_executable is True
        versions = list((await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == ORG_ID))).scalars().all())
        version_by_agent = {version.agent_id: version for version in versions}
        assert version_by_agent[by_slug["reviewer"].id].parent_version_id == version_by_agent[by_slug["reviewer-base"].id].id
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        nodes = pipeline.graph_nodes_json or []
        assert len(nodes) == 1
        assert nodes[0]["node_type"] == "sandbox_agent"
        assert nodes[0]["agent_id"] == str(by_slug["reviewer"].id)
        assert nodes[0]["read_only"] is True
        assert "agent_version_id" not in nodes[0]
        await _assert_pipeline_valid(session, pipeline)
        checklist = result.install.connector_checklist or []
        assert any(entry["connector_type_id"] == "github" for entry in checklist)

    async def test_fix_ci_recipe_installs_on_a_fresh_org(self, session: AsyncSession, registry: None) -> None:
        await seed_model_backend(session)
        await _install_recipe(session, _STARTER_FIX_CI_SLUG)
        agents = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        assert {agent.slug for agent in agents} == {"fixer-base", "fixer"}
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        node = (pipeline.graph_nodes_json or [])[0]
        assert node["node_type"] == "sandbox_agent"
        fixer_id = next(agent.id for agent in agents if agent.slug == "fixer")
        assert node["agent_id"] == str(fixer_id)
        assert not node.get("read_only")
        await _assert_pipeline_valid(session, pipeline)

    async def test_issue_to_pr_recipe_installs_on_a_fresh_org(self, session: AsyncSession, registry: None) -> None:
        await seed_model_backend(session)
        await _install_recipe(session, _STARTER_ISSUE_TO_PR_SLUG)
        agents = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        by_slug = {agent.slug: agent for agent in agents}
        assert set(by_slug) == set(_BASE_SLUGS + _ROLE_SLUGS)
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        nodes = pipeline.graph_nodes_json or []
        assert len(nodes) == 4
        edges = await _assert_pipeline_valid(session, pipeline)
        assert len(edges) == 4
        by_label = {node["label"]: node for node in nodes}
        assert by_label["Implement Change"]["agent_id"] == str(by_slug["implementer"].id)
        assert by_label["Review Change"]["agent_id"] == str(by_slug["reviewer"].id)
        assert by_label["Review Change"]["read_only"] is True
        assert by_label["Fix Review Findings"]["agent_id"] == str(by_slug["fixer"].id)
        assert by_label["Approve Change"]["node_type"] == "hitl"
        base_ids = {str(by_slug[slug].id) for slug in _BASE_SLUGS}
        assert not {node.get("agent_id") for node in nodes}.intersection(base_ids)

    async def test_recipes_reuse_collection_generic_agents_without_duplicates(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        await _install_starter_factory(session)
        agents_before = set((await session.execute(select(Agent.slug).where(Agent.organisation_id == ORG_ID))).scalars().all())
        for slug in _RECIPE_SLUGS:
            result = await _install_recipe(session, slug)
            assert result.already_installed is False
        agents_after = list((await session.execute(select(Agent.slug).where(Agent.organisation_id == ORG_ID))).scalars().all())
        assert set(agents_after) == agents_before
        assert len(agents_after) == 6
        agents = {agent.slug: agent for agent in (await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all()}
        versions = list((await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == ORG_ID))).scalars().all())
        version_by_agent = {version.agent_id: version for version in versions}
        pipelines = list((await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().all())
        assert len(pipelines) == 4
        for pipeline in pipelines:
            await _assert_pipeline_valid(session, pipeline)
            if pipeline.name == "Collection: Starter Factory":
                continue
            for node in pipeline.graph_nodes_json or []:
                agent_id = node.get("agent_id")
                if agent_id is None:
                    continue
                agent_uuid = uuid.UUID(str(agent_id))
                version = version_by_agent[agent_uuid]
                assert str(version.id) == node["agent_version_id"]
                assert version.status == "published"
        issue_pipeline = next(pipeline for pipeline in pipelines if pipeline.name == "Starter Issue to Pull Request")
        bound_slugs = {node.get("agent_id") for node in issue_pipeline.graph_nodes_json or [] if node.get("agent_id")}
        assert {str(agents[slug].id) for slug in _ROLE_SLUGS} == bound_slugs

    async def test_recipe_install_is_idempotent(self, session: AsyncSession, registry: None) -> None:
        await seed_model_backend(session)
        first = await _install_recipe(session, _STARTER_PR_REVIEW_SLUG)
        counts = await _entity_counts(session)
        second = await _install_recipe(session, _STARTER_PR_REVIEW_SLUG)
        assert second.already_installed is True
        assert second.install.install_id == first.install.install_id
        assert await _entity_counts(session) == counts

    async def test_recipe_preflight_matches_install_when_base_slug_collides(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_agent(session, name="Existing Reviewer Base", slug="reviewer-base", kind="harness")
        await seed_model_backend(session)
        monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)))
        report = await preflight_bundle(session, ORG_ID, _recipe(_STARTER_PR_REVIEW_SLUG), viewer_team_id=None, role="admin", grants=None)
        assert not report.installable
        assert any(issue.code == "agent_definition_invalid" for issue in report.issues)
        with pytest.raises(ValueError, match="extends parent agent 'reviewer-base' version 1"):
            await _install_recipe(session, _STARTER_PR_REVIEW_SLUG)

    async def test_recipe_install_avoids_reusing_an_incompatible_org_agent(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        await seed_model_backend(session)
        await seed_agent(session, name="Reviewer", slug="reviewer", kind="harness")
        result = await _install_recipe(session, _STARTER_PR_REVIEW_SLUG)
        assert result.already_installed is False
        agents = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        slugs = {agent.slug for agent in agents}
        assert "reviewer-base" in slugs
        assert "reviewer-2" in slugs
        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        node = (pipeline.graph_nodes_json or [])[0]
        new_agent = next(agent for agent in agents if agent.slug == "reviewer-2")
        assert node["agent_id"] == str(new_agent.id)
        await _assert_pipeline_valid(session, pipeline)


# ---------------------------------------------------------------------------
# Template agent-reference helper coverage and preflight slug semantics
# ---------------------------------------------------------------------------


def _agent_pin(slug: str, *, agent_version: int = 1) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        source="farna_control",
        primitive_type="agent",
        name=slug,
        slug=slug,
        description="test agent",
        version="1.0",
        content_json={
            "kind": "harness",
            "agent_version": agent_version,
            "agent_version_status": "published",
            "harness": "opencodev1",
            "model_class": "builder",
            "prompt_template": "Do work.",
            "slug": slug,
        },
    )


def _template_with_refs(slug: str, nodes: list[dict[str, Any]]) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=ORG_ID,
        source="farna_control",
        primitive_type="pipeline_template",
        name=slug,
        slug=slug,
        description="test template",
        version="1.0",
        content_json={"agents": [], "graph_nodes": nodes, "edges": []},
    )


class TestTemplateAgentReferenceHelpers:
    def test_template_agent_refs_ignore_non_templates_and_malformed_nodes(self) -> None:
        agent = _agent_pin("implementer")
        assert not _template_agent_refs_in_pin(agent)
        template = LibraryPrimitive(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            source="farna_control",
            primitive_type="pipeline_template",
            name="Broken",
            slug="broken",
            description="test",
            version="1.0",
            content_json={"graph_nodes": "not-a-list"},
        )
        assert not _template_agent_refs_in_pin(template)
        template.content_json = {"graph_nodes": ["not-a-dict", {"id": "n", "agent_slug": "implementer", "agent_version": 1}]}
        assert _template_agent_refs_in_pin(template) == [("implementer", 1)]

    @pytest.mark.parametrize("bad_version", [0, -1, True, "1"])
    def test_invalid_agent_version_on_template_node_raises(self, bad_version: Any) -> None:
        template = _template_with_refs("bad-version", [{"id": "n", "agent_slug": "implementer", "agent_version": bad_version}])
        with pytest.raises(CollectionInstallError, match="invalid agent_version"):
            _template_agent_refs_in_pin(template)

    def test_bundle_raises_when_a_template_reference_is_unresolved(self) -> None:
        template = _template_with_refs("needs-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "ghost-role", "agent_version": 1}])
        with pytest.raises(CollectionInstallError, match="ghost-role"):
            _build_bundle_from_pins([template])

    def test_bundle_binds_a_pinned_agent_and_suppresses_its_standalone_node(self) -> None:
        implementer = _agent_pin("implementer")
        template = _template_with_refs("uses-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        bundle = _build_bundle_from_pins([implementer, template])
        assert len(bundle["agents"]) == 1
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 1
        assert bundle["pipeline"]["graph_nodes_json"][0]["agent_id"] == str(implementer.id)

    def test_bundle_orders_referenced_pinned_agent_before_template(self) -> None:
        implementer = _agent_pin("implementer")
        template = _template_with_refs("uses-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        bundle = _build_bundle_from_pins([template, implementer])
        assert len(bundle["agents"]) == 1
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 1
        assert bundle["pipeline"]["graph_nodes_json"][0]["agent_id"] == str(implementer.id)

    def test_agent_parent_identity_handles_missing_and_blank_parents(self) -> None:
        assert _agent_parent_identity(_agent_pin("child")) is None
        blank = _agent_pin("blank")
        blank.content_json["extends"] = {"agent": "", "version": 1}
        assert _agent_parent_identity(blank) is None
        parented = _agent_pin("parented", agent_version=2)
        parented.content_json["extends"] = {"agent": "base", "version": 3}
        assert _agent_parent_identity(parented) == ("base", 3)

    def test_order_agent_pins_by_extends_keeps_cycle_members(self) -> None:
        first = _agent_pin("first")
        second = _agent_pin("second")
        first.content_json["extends"] = {"agent": "second", "version": 1}
        second.content_json["extends"] = {"agent": "first", "version": 1}
        assert [pin.slug for pin in _order_agent_pins_by_extends([first, second])] == ["first", "second"]

    def test_bundle_orders_parent_before_pinned_child_before_template(self) -> None:
        template = _recipe(_STARTER_PR_REVIEW_SLUG)
        reviewer = _primitive(("agent", "reviewer"))
        bundle = _build_bundle_from_pins([template, reviewer])
        assert [agent["slug"] for agent in bundle["agents"]] == ["reviewer-base", "reviewer"]
        template_nodes = [node for node in bundle["pipeline"]["graph_nodes_json"] if node.get("node_type") == "sandbox_agent"]
        assert [node["agent_id"] for node in template_nodes] == [bundle["agents"][1]["id"]]

    def test_bundle_emits_resolved_chain_pins_before_template(self) -> None:
        from farna.core.library_service.install import _TemplateAgentResolution

        base = _agent_pin("implementer-base")
        implementer = _agent_pin("implementer")
        template = _template_with_refs("uses-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        resolutions = {
            ("implementer", 1): _TemplateAgentResolution(
                slug="implementer",
                version_no=1,
                chain_pins=(base, implementer),
            )
        }
        bundle = _build_bundle_from_pins([template], template_agent_resolutions=resolutions)
        assert [agent["slug"] for agent in bundle["agents"]] == ["implementer-base", "implementer"]
        template_nodes = [node for node in bundle["pipeline"]["graph_nodes_json"] if node.get("node_type") == "sandbox_agent"]
        assert [node["agent_id"] for node in template_nodes] == [str(implementer.id)]

    def test_bundle_fallback_reuses_pinned_chain_and_dedupes_repeated_refs(self) -> None:
        base = _primitive(("agent", "implementer-base"))
        template_a = _template_with_refs("uses-a", [{"id": "n1", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        template_b = _template_with_refs("uses-b", [{"id": "n2", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        bundle = _build_bundle_from_pins([base, template_a, template_b])
        assert [agent["slug"] for agent in bundle["agents"]] == ["implementer-base", "implementer"]
        implementer_entry = next(agent for agent in bundle["agents"] if agent["slug"] == "implementer")
        assert all(node["agent_id"] == implementer_entry["id"] for node in bundle["pipeline"]["graph_nodes_json"])

    def test_template_node_entry_raises_when_agent_reference_has_no_candidate(self) -> None:
        node = {"id": "n", "node_type": "sandbox_agent", "agent_slug": "ghost-role", "agent_version": 1}
        with pytest.raises(CollectionInstallError, match="not available to this install"):
            _template_node_entry(node, {"n": "local"}, [], {}, agents=[], template_agent_resolutions=None)

    def test_bundle_directly_resolves_a_builtin_recipe_reference(self) -> None:
        bundle = _build_bundle_from_pins([_recipe(_STARTER_PR_REVIEW_SLUG)])
        assert [agent["slug"] for agent in bundle["agents"]] == ["reviewer-base", "reviewer"]
        node = bundle["pipeline"]["graph_nodes_json"][0]
        assert node["agent_id"] == bundle["agents"][1]["id"]
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 1

    @pytest.mark.parametrize(
        ("slug", "version", "match"),
        [("implementer", 2, "does not match"), ("ghost-role", 1, "not available")],
    )
    def test_builtin_chain_fallback_rejections(self, slug: str, version: int, match: str) -> None:
        from farna.core.library_service.install import _builtin_agent_chain_primitives

        with pytest.raises(CollectionInstallError, match=match):
            _builtin_agent_chain_primitives(slug, version)

    def test_builtin_chain_fallback_rejects_bad_extends(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.core.library_service import install as install_mod
        from farna.core.library_service.install import _builtin_agent_chain_primitives

        bad_slug = _agent_pin("bad-slug")
        bad_slug.content_json["extends"] = {"agent": "", "version": 1}
        bad_version = _agent_pin("bad-version")
        bad_version.content_json["extends"] = {"agent": "implementer-base", "version": 0}
        registry = {("agent", "bad-slug"): bad_slug, ("agent", "bad-version"): bad_version}
        monkeypatch.setattr(install_mod, "_BUILTIN_BY_SLUG", registry)
        with pytest.raises(CollectionInstallError, match="without a parent agent slug"):
            _builtin_agent_chain_primitives("bad-slug", 1)
        with pytest.raises(CollectionInstallError, match="invalid version"):
            _builtin_agent_chain_primitives("bad-version", 1)
        with pytest.raises(CollectionInstallError, match="forms a parent cycle"):
            _builtin_agent_chain_primitives("bad-slug", 1, frozenset({("bad-slug", 1)}))

    def test_bundle_keeps_standalone_node_for_unreferenced_agent_pin(self) -> None:
        implementer = _agent_pin("implementer")
        template = _template_with_refs("uses-nothing", [{"id": "n", "node_type": "manual", "label": "Gate"}])
        bundle = _build_bundle_from_pins([implementer, template])
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 2
        assert any(node.get("agent_id") == str(implementer.id) for node in bundle["pipeline"]["graph_nodes_json"])

    def test_bundle_reuses_existing_agent_version_on_template_node(self) -> None:
        agent_id = uuid.uuid4()
        version_id = uuid.uuid4()
        from farna.core.library_service.install import _TemplateAgentResolution

        template = _template_with_refs("uses-existing", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        resolutions = {
            ("implementer", 1): _TemplateAgentResolution(
                slug="implementer",
                version_no=1,
                existing_agent_id=agent_id,
                existing_version_id=version_id,
            )
        }
        bundle = _build_bundle_from_pins([template], template_agent_resolutions=resolutions)
        node = bundle["pipeline"]["graph_nodes_json"][0]
        assert node["agent_id"] == str(agent_id)
        assert node["agent_version_id"] == str(version_id)
        assert not bundle["agents"]

    async def test_expand_refs_reuses_existing_published_harness_version(self, session: AsyncSession) -> None:
        agent = await seed_agent(session, name="Implementer", slug="implementer", kind="harness")
        version = AgentVersion(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            agent_id=agent.id,
            version_no=1,
            status="published",
            kind="harness",
            source="library",
            harness="opencodev1",
            model_class="builder",
            prompt_template="Do work.",
            required_environment_capabilities=[],
            permissions_json={},
            resolved_json={},
            resolved_digest="a" * 64,
            bundle_text="bundle",
            bundle_digest="b" * 64,
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        session.add(version)
        await session.flush()
        assert await _find_reusable_org_agent(session, ORG_ID, "implementer", 1) == (agent.id, version.id)
        assert await _find_reusable_org_agent(session, ORG_ID, "implementer", 2) is None
        assert await _find_reusable_org_agent(session, ORG_ID, "missing", 1) is None

    async def test_find_reusable_agent_rejects_non_executable_and_wrong_kind(self, session: AsyncSession) -> None:
        base = await seed_agent(session, name="Base", slug="base", kind="harness")
        base.is_executable = False
        await session.flush()
        assert await _find_reusable_org_agent(session, ORG_ID, "base", 1) is None
        other = await seed_agent(session, name="Inline", slug="inline", kind="inline_llm")
        version = AgentVersion(
            id=uuid.uuid4(),
            organisation_id=ORG_ID,
            agent_id=other.id,
            version_no=1,
            status="published",
            kind="inline_llm",
            source="library",
            prompt_template="p",
            resolved_json={},
            resolved_digest="a" * 64,
            bundle_text="bundle",
            bundle_digest="b" * 64,
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        session.add(version)
        await session.flush()
        assert await _find_reusable_org_agent(session, ORG_ID, "inline", 1) is None

    async def test_resolve_chain_rejects_missing_version_mismatch_and_cycle(self, session: AsyncSession) -> None:
        with pytest.raises(CollectionInstallError, match="does not resolve"):
            await _resolve_agent_chain_primitives(session, ORG_ID, "ghost-agent", 1)
        with pytest.raises(CollectionInstallError, match="does not match"):
            await _resolve_agent_chain_primitives(session, ORG_ID, "implementer", 2)
        with pytest.raises(CollectionInstallError, match="forms a parent cycle"):
            await _resolve_agent_chain_primitives(session, ORG_ID, "implementer", 1, frozenset({("implementer", 1)}))

    async def test_resolve_chain_rejects_malformed_extends(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        bad_slug = _agent_pin("bad-slug")
        bad_slug.content_json["extends"] = {"agent": "", "version": 1}
        bad_version = _agent_pin("bad-version")
        bad_version.content_json["extends"] = {"agent": "implementer-base", "version": 0}

        async def _resolve(_session: Any, _org_id: Any, _primitive_type: str, slug: str, **_kwargs: Any) -> LibraryPrimitive | None:
            return {"bad-slug": bad_slug, "bad-version": bad_version}.get(slug)

        monkeypatch.setattr("farna.core.library_service.install.get_primitive_by_slug", _resolve)
        with pytest.raises(CollectionInstallError, match="without a parent agent slug"):
            await _resolve_agent_chain_primitives(session, ORG_ID, "bad-slug", 1)
        with pytest.raises(CollectionInstallError, match="invalid version"):
            await _resolve_agent_chain_primitives(session, ORG_ID, "bad-version", 1)

    async def test_expand_orders_pinned_agent_before_referencing_template(self, session: AsyncSession) -> None:
        implementer = _primitive(("agent", "implementer"))
        template = _template_with_refs("uses-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        expanded, resolutions = await _expand_template_agent_reference_pins(session, ORG_ID, [template, implementer])
        assert [primitive.slug for primitive in expanded] == ["implementer-base", "implementer", "uses-agent"]
        assert set(resolutions) == {("implementer", 1)}
        bundle = _build_bundle_from_pins(expanded, template_agent_resolutions=resolutions)
        assert [agent["slug"] for agent in bundle["agents"]] == ["implementer-base", "implementer"]
        template_nodes = [node for node in bundle["pipeline"]["graph_nodes_json"] if node.get("node_type") == "sandbox_agent"]
        assert [node["agent_id"] for node in template_nodes] == [bundle["agents"][1]["id"]]

    async def test_expand_orders_ancestor_before_child_pinned_before_template(self, session: AsyncSession) -> None:
        implementer = _primitive(("agent", "implementer"))
        template = _template_with_refs("uses-agent", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "implementer", "agent_version": 1}])
        expanded, resolutions = await _expand_template_agent_reference_pins(session, ORG_ID, [implementer, template])
        assert [primitive.slug for primitive in expanded] == ["implementer-base", "implementer", "uses-agent"]
        assert set(resolutions) == {("implementer", 1)}

    async def test_expand_dedupes_shared_refs_and_skips_already_pinned_chain(self, session: AsyncSession) -> None:
        implementer_base = _primitive(("agent", "implementer-base"))
        implementer = _primitive(("agent", "implementer"))
        template_a = _template_with_refs("a", [{"id": "n1", "agent_slug": "implementer", "agent_version": 1}])
        template_b = _template_with_refs("b", [{"id": "n2", "agent_slug": "implementer", "agent_version": 1}])
        expanded, resolutions = await _expand_template_agent_reference_pins(session, ORG_ID, [implementer_base, implementer, template_a, template_b])
        assert [primitive.slug for primitive in expanded] == ["implementer-base", "implementer", "a", "b"]
        assert set(resolutions) == {("implementer", 1)}
        expanded_only, _ = await _expand_template_agent_reference_pins(session, ORG_ID, [template_a])
        assert [primitive.slug for primitive in expanded_only] == ["implementer-base", "implementer", "a"]

    async def test_prepare_bundle_returns_expanded_pins_for_collection_and_template(self, session: AsyncSession) -> None:
        import farna.core.library_service.install as install_mod

        original = install_mod._resolve_pin
        assert original is not None
        template = _recipe(_STARTER_PR_REVIEW_SLUG)
        bundle, expanded = await _prepare_install_bundle(session, ORG_ID, template, [template])
        assert [primitive.slug for primitive in expanded] == ["reviewer-base", "reviewer", _STARTER_PR_REVIEW_SLUG]
        assert len(bundle["agents"]) == 2
        wrapped = await _build_install_bundle(session, ORG_ID, template, [template])
        assert [agent["slug"] for agent in wrapped["agents"]] == ["reviewer-base", "reviewer"]

    async def test_recipe_with_unknown_agent_reference_refuses_preflight_and_install(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_model_backend(session)
        broken = _template_with_refs("broken-ref", [{"id": "n", "node_type": "sandbox_agent", "agent_slug": "ghost-role", "agent_version": 1}])
        monkeypatch.setattr(preflight_mod, "get_registry", lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)))
        report = await preflight_bundle(session, ORG_ID, broken, viewer_team_id=None, role="admin", grants=None)
        assert not report.installable
        assert any(issue.code == "bundle_unbuildable" for issue in report.issues)


class TestPlannedParentHelpers:
    def test_derived_slug_matches_install_collision_suffix(self) -> None:
        assert transfer.derive_imported_agent_slug("Named Agent", "good-slug", set()) == "good-slug"
        assert transfer.derive_imported_agent_slug("Named Agent", "Bad Slug", set()) == "named-agent"
        assert transfer.derive_imported_agent_slug("A -- B", None, set()) == "a-b"
        assert transfer.derive_imported_agent_slug("!!!", None, set()) == "agent"
        assert transfer.derive_imported_agent_slug("Reviewer Base", "reviewer-base", {"reviewer-base"}) == "reviewer-base-2"
        assert transfer.derive_imported_agent_slug("Reviewer Base", "reviewer-base", {"reviewer-base", "reviewer-base-2"}) == "reviewer-base-3"

    @pytest.mark.parametrize(
        ("publish", "kind"),
        [(False, "harness"), (True, "inline_llm")],
    )
    async def test_agent_definition_issues_skips_non_eligible_planned_parents(
        self,
        monkeypatch: pytest.MonkeyPatch,
        publish: bool,
        kind: str,
    ) -> None:
        plan = SimpleNamespace(publish=publish, kind=kind)
        monkeypatch.setattr(preflight_mod, "plan_agent_version_import", AsyncMock(return_value=plan))
        monkeypatch.setattr(preflight_mod, "_imported_agent_identity_state", AsyncMock(return_value=(set(), set())))
        issues = await preflight_mod._agent_definition_issues(AsyncMock(), ORG_ID, {"agents": [{"name": "Not A Published Harness"}]})
        assert not issues

    def test_planned_parent_by_id_misses_return_none(self) -> None:
        planned = _planned_parent(slug="other")
        assert transfer._planned_parent_by_id({("other", 1): planned}, uuid.uuid4()) is None
        assert transfer._planned_parent_by_id(None, planned.version_id) is None

    async def test_planned_parent_resolves_by_extends_and_parent_id(self) -> None:
        planned = _planned_parent(slug="bundle-parent")
        planned_parents = {("bundle-parent", 1): planned}
        child_ad = {
            "kind": "harness",
            "agent_version": 1,
            "agent_version_status": "published",
            "harness": "opencodev1",
            "model_class": "builder",
            "prompt_template": "Child.",
            "extends": {"agent": "bundle-parent", "version": 1},
        }
        resolved = await transfer._resolve_parent_version_id(
            AsyncMock(),
            ORG_ID,
            "Child",
            child_ad,
            kind="harness",
            planned_parents=planned_parents,
        )
        assert resolved == planned.version_id
        raw_parent_ad = {key: value for key, value in child_ad.items() if key != "extends"}
        raw_parent_ad["parent_version_id"] = str(planned.version_id)
        by_id = await transfer._resolve_parent_version_id(
            AsyncMock(),
            ORG_ID,
            "Child",
            raw_parent_ad,
            kind="harness",
            planned_parents=planned_parents,
        )
        assert by_id == planned.version_id
        assert await transfer._effective_parent_model_fields(AsyncMock(), ORG_ID, planned.version_id, planned_parents) == (
            "opencodev1",
            "builder",
        )
        ancestors, snippets = await transfer._parent_composition_context(AsyncMock(), ORG_ID, planned.version_id, planned_parents)
        assert set(ancestors) == {str(planned.version_id)}
        assert snippets == {}

    @pytest.mark.parametrize(
        ("planned", "match"),
        [
            (_planned_parent(slug="parent", published=False), "agent_version_unpublished"),
            (_planned_parent(slug="parent", kind="inline_llm"), "agent_kind_mismatch"),
            (_planned_parent(slug="parent", ancestor_count=8), "agent_parent_depth_exceeded"),
        ],
    )
    async def test_planned_parent_rejections(self, planned: transfer.PlannedParentVersion, match: str) -> None:
        child_ad = {
            "kind": "harness",
            "agent_version": 1,
            "agent_version_status": "published",
            "harness": "opencodev1",
            "model_class": "builder",
            "prompt_template": "Child.",
            "extends": {"agent": "parent", "version": 1},
        }
        with pytest.raises(ValueError, match=match):
            await transfer._resolve_parent_version_id(AsyncMock(), ORG_ID, "Child", child_ad, kind="harness", planned_parents={("parent", 1): planned})

    async def test_planned_parent_context_keeps_parent_link_and_inherited_snippets(self) -> None:
        from farna.core.agent_composition import SnippetVersionInput

        ancestor_id = uuid.uuid4()
        parent_id = uuid.uuid4()
        planned = transfer.PlannedParentVersion(
            version_id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            slug="planned-child",
            version_no=2,
            kind="harness",
            published=True,
            effective_harness="opencodev1",
            effective_model_class="builder",
            parent_version_id=parent_id,
            version_fields={
                "harness": "opencodev1",
                "model_class": "builder",
                "permissions_json": {"read": "allow"},
                "required_environment_capabilities": ["harness:opencodev1"],
            },
            snippet_rows=(),
            snippet_inputs={"sv-child": SnippetVersionInput(id="sv-child", snippet_id="snippet-child", slug="child-preset", kind="guidance", version_no=1, body="Child body")},
            file_rows=(),
            mcp_rows=(),
            secret_rows=(),
            composition_ancestors={
                str(ancestor_id): transfer.AgentVersionInput(
                    id=str(ancestor_id),
                    agent_id=str(uuid.uuid4()),
                    organisation_id=str(ORG_ID),
                    version_no=1,
                    status="published",
                    kind="harness",
                    harness="opencodev1",
                    model_class="builder",
                )
            },
            parent_snippet_inputs={"sv-parent": SnippetVersionInput(id="sv-parent", snippet_id="snippet-parent", slug="parent-role", kind="role", version_no=1, body="Parent body")},
        )
        planned_parents = {("planned-child", 2): planned}
        ancestors, snippets = await transfer._parent_composition_context(AsyncMock(), ORG_ID, planned.version_id, planned_parents)
        assert set(ancestors) == {str(ancestor_id), str(planned.version_id)}
        assert ancestors[str(planned.version_id)].parent_version_id == str(parent_id)
        assert ancestors[str(planned.version_id)].version_no == 2
        assert set(snippets) == {"sv-parent", "sv-child"}

    async def test_preflight_validates_a_chained_bundle_parent_without_writing(self, session: AsyncSession, registry: None) -> None:
        agents = [
            {
                "name": "Chain Base",
                "slug": "chain-base",
                "kind": "harness",
                "is_executable": False,
                "agent_version": 1,
                "agent_version_status": "published",
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Base.",
            },
            {
                "name": "Chain Mid",
                "slug": "chain-mid",
                "kind": "harness",
                "is_executable": True,
                "agent_version": 1,
                "agent_version_status": "published",
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Mid.",
                "extends": {"agent": "chain-base", "version": 1},
            },
            {
                "name": "Chain Leaf",
                "slug": "chain-leaf",
                "kind": "harness",
                "is_executable": True,
                "agent_version": 1,
                "agent_version_status": "published",
                "harness": "opencodev1",
                "model_class": "builder",
                "prompt_template": "Leaf.",
                "extends": {"agent": "chain-mid", "version": 1},
            },
        ]
        issues = await preflight_mod._agent_definition_issues(session, ORG_ID, {"agents": agents})
        assert not issues
        created = list((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        assert not created
