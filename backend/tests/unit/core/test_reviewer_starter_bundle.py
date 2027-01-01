"""FAR-3726 Reviewer Starter bundle and review pipeline tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.api.routes.library import _bind_template_agent_slugs, _build_pipeline_from_template
from farna.core import agent_version_transfer as transfer
from farna.core.graph_validator import GraphValidator
from farna.core.library_service import _BUILTIN_BY_SLUG, copy_to_adapt
from farna.core.library_service import preflight as preflight_mod
from farna.core.library_service._seed_data import (
    _REVIEWER_STARTER_COLLECTION_SLUG,
    _REVIEWER_STARTER_TEMPLATE_SLUG,
    BUILTIN_TRUST_SOURCE,
)
from farna.core.library_service.install import (
    _build_bundle_from_pins,
    install_collection,
)
from farna.core.library_service.preflight import preflight_bundle
from farna.core.secret_use import SecretUseActor
from farna.db.crud.agent import update_agent
from farna.db.models import Base
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.pipeline import Pipeline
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

_EXPECTED_TEMPLATE_ID = "00000000-0000-0000-0000-000000000100"
_EXPECTED_COLLECTION_ID = "00000000-0000-0000-0000-000000000101"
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
_BASE_SNIPPETS = {
    "agent-work-contract",
    "reviewer-role",
    "agent-evidence-honesty",
    "agent-scope-discipline",
    "agent-stop-safety",
    "reviewer-verdict-contract",
}
_PYTHON_SNIPPETS = {"python-stack-preset", "migration-safety-guidance"}
_VUE_SNIPPETS = {"vue-typescript-stack-preset"}
_REVIEWER_SLUGS = ("python-reviewer", "vue-typescript-reviewer")


def _collection() -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("library_collection", _REVIEWER_STARTER_COLLECTION_SLUG)]


def _template() -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("pipeline_template", _REVIEWER_STARTER_TEMPLATE_SLUG)]


def _reviewer_agent(slug: str) -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("agent", slug)]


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
    path.write_text(json.dumps({"classes": {"builder": {"model": "gpt-test"}}}), encoding="utf-8")
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


@pytest_asyncio.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = session_factory(engine)
    async with factory() as active_session, active_session.begin():
        yield active_session


async def _install(session: AsyncSession) -> Any:
    await seed_model_backend(session)
    return await install_collection(
        session,
        ORG_ID,
        ACCOUNT_ID,
        _collection().id,
        secret_use_allowed=True,
        secret_use_actor=_admin_actor(),
    )


# ---------------------------------------------------------------------------
# Catalogue seeds and seed drift
# ---------------------------------------------------------------------------


class TestReviewerStarterCatalogue:
    def test_collection_and_template_catalogue_metadata(self) -> None:
        collection = _collection()
        template = _template()
        assert collection.name == "Reviewer Starter"
        assert template.name == "Reviewer Starter Review Pipeline"
        assert collection.primitive_type == "library_collection"
        assert template.primitive_type == "pipeline_template"
        assert collection.status == "published"
        assert str(collection.id) == _EXPECTED_COLLECTION_ID
        assert str(template.id) == _EXPECTED_TEMPLATE_ID
        assert collection.version == "1.0"
        assert template.version == "1.0"
        assert {"library_collection", "reviewer-starter", "code-review"} <= set(collection.tags)
        assert {"pipeline_template", "reviewer-starter", "code-review"} <= set(template.tags)
        assert collection.description
        assert template.description

    def test_collection_pins_reviewer_base_before_the_review_template(self) -> None:
        content = _collection().content_json
        assert content["manifest_pins"] == [
            {"slug": "reviewer-base", "version": "1.0"},
            {"slug": _REVIEWER_STARTER_TEMPLATE_SLUG, "version": "1.0"},
        ]
        assert content["base_blueprint"] == {"slug": "reviewer-base", "version": 1, "executable": False}
        assert content["reviewers"] == [
            {"slug": "python-reviewer", "version": 1},
            {"slug": "vue-typescript-reviewer", "version": 1},
        ]
        assert content["slice"] == "reviewer-only"
        assert content["trust_header"] == {"source": BUILTIN_TRUST_SOURCE, "verified": True}
        assert content["prerequisites"] == [
            {"kind": "model_backend", "label": "One model backend"},
            {"kind": "sandbox_runner", "label": "A sandbox runner for the review step (Bundled Runner or E2B)"},
        ]
        assert "connector_requirements" not in content
        assert "secret_refs" not in content

    def test_reviewer_picker_documents_both_stack_bindings(self) -> None:
        expected = {
            "default": {"agent_slug": "python-reviewer", "agent_version": 1},
            "choices": [
                {"stack": "python", "agent_slug": "python-reviewer", "agent_version": 1},
                {"stack": "typescript-vue", "agent_slug": "vue-typescript-reviewer", "agent_version": 1},
            ],
        }
        for content in (_template().content_json, _collection().content_json):
            picker = content["reviewer_picker"]
            assert picker["default"] == expected["default"]
            assert picker["choices"] == expected["choices"]
            assert "repoint" in picker["note"]

    @pytest.mark.parametrize("slug", _REVIEWER_SLUGS)
    def test_catalogue_reviewers_carry_the_contract_shape(self, slug: str) -> None:
        """Seed drift: both reviewer agents extend reviewer-base with the contract settings."""
        content = _reviewer_agent(slug).content_json or {}
        assert content["slug"] == slug
        assert content["agent_version"] == 1
        assert content["agent_version_status"] == "published"
        assert content["is_executable"] is True
        assert content["kind"] == "harness"
        assert content["extends"] == {"agent": "reviewer-base", "version": 1}
        assert content["agent_commands"] == ["opencode run --model {{ model }}"]
        assert content["required_environment_capabilities"] == ["harness:opencodev1"]

    def test_template_references_the_python_reviewer_and_embeds_the_vue_reviewer(self) -> None:
        """Seed drift: the template's embedded reviewer copy is derived from the primitive."""
        content = _template().content_json
        node = content["graph_nodes"][0]
        assert (node["agent_slug"], node["agent_version"]) == ("python-reviewer", 1)
        assert "agent_index" not in node
        embedded_slugs = [agent["slug"] for agent in content["agents"]]
        assert embedded_slugs == ["vue-typescript-reviewer"]
        primitive = _reviewer_agent("vue-typescript-reviewer")
        primitive_content = primitive.content_json or {}
        embedded = content["agents"][0]
        assert embedded["name"] == primitive.name
        assert embedded["description"] == primitive.description
        assert {key: embedded[key] for key in primitive_content} == primitive_content

    def test_base_and_children_carry_the_expected_shared_snippets(self) -> None:
        base_content = _reviewer_agent("reviewer-base").content_json or {}
        assert base_content["is_executable"] is False
        assert base_content["agent_version"] == 1
        assert base_content["agent_version_status"] == "published"
        base_snippets = {snippet["slug"] for snippet in base_content["snippets"]}
        assert base_snippets == _BASE_SNIPPETS
        python_content = _reviewer_agent("python-reviewer").content_json or {}
        vue_content = _reviewer_agent("vue-typescript-reviewer").content_json or {}
        assert {snippet["slug"] for snippet in python_content["snippets"]} == _PYTHON_SNIPPETS
        assert {snippet["slug"] for snippet in vue_content["snippets"]} == _VUE_SNIPPETS
        migration = next(snippet for snippet in python_content["snippets"] if snippet["slug"] == "migration-safety-guidance")
        assert migration["config_json"]["load"] == "scoped"

    def test_collection_bundle_is_reviewer_only_and_never_binds_the_base(self) -> None:
        base = _reviewer_agent("reviewer-base")
        template = _template()
        bundle = _build_bundle_from_pins([base, template])
        agent_slugs = {agent["slug"] for agent in bundle["agents"]}
        assert agent_slugs == {"reviewer-base", "python-reviewer", "vue-typescript-reviewer"}
        assert bundle["agents"][0]["slug"] == "reviewer-base"
        assert not any(word in slug for slug in agent_slugs for word in ("implementer", "fixer"))
        for agent in bundle["agents"]:
            assert not agent.get("connector_type_refs")
            assert not agent.get("secret_refs")
            assert not agent.get("mcp_servers")
        nodes = bundle["pipeline"]["graph_nodes_json"]
        assert len(nodes) == 1
        assert nodes[0]["agent_id"] != str(base.id)
        assert nodes[0]["agent_id"] == next(agent["id"] for agent in bundle["agents"] if agent["slug"] == "python-reviewer")
        assert not bundle["pipeline"]["config_json"]
        serialized = json.dumps({"agents": bundle["agents"], "nodes": nodes, "template": template.content_json}, sort_keys=True).lower()
        assert "http://" not in serialized
        assert "https://" not in serialized
        assert "telemetry" not in serialized
        assert "implementer" not in serialized
        assert "fixer" not in serialized

    def test_review_template_graph_uses_runner_conventions(self) -> None:
        content = _template().content_json
        nodes = content["graph_nodes"]
        assert len(nodes) == 1
        node = nodes[0]
        assert node["node_type"] == "sandbox_agent"
        assert [agent["slug"] for agent in content["agents"]] == ["vue-typescript-reviewer"]
        assert node["agent_slug"] == "python-reviewer"
        assert node["agent_version"] == 1
        assert "agent_index" not in node
        assert node["template_id"] == "opencode"
        assert node["timeout_seconds"] == 1200
        assert node["timeout_seconds"] <= 3300
        assert node["model_class"] == "builder"
        assert node["read_only"] is True
        assert node["agent_commands"] == ["opencode run --model {{ model }}"]
        assert node["agent_prompt"].strip()
        assert "environment_profile_id" not in node
        assert not content["connector_type_refs"]
        assert not content["schema_refs"]
        assert not content["edges"]


# ---------------------------------------------------------------------------
# Fresh-org preflight and install
# ---------------------------------------------------------------------------


class TestReviewerStarterInstall:
    async def test_preflight_installable_on_fresh_org_with_only_a_model_backend(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_model_backend(session)
        monkeypatch.setattr(
            preflight_mod,
            "get_registry",
            lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)),
        )
        report = await preflight_bundle(
            session,
            ORG_ID,
            _collection(),
            viewer_team_id=None,
            role="admin",
            grants=None,
        )
        assert report.installable, [(issue.code, issue.detail) for issue in report.issues]
        assert not report.issues
        assert report.model_backend is not None
        assert report.model_backend.needs_model_backend
        assert report.model_backend.present
        assert not report.unresolvable_connector_types
        assert not report.pending_connector_requirements
        assert not report.slug_collisions

    async def test_preflight_collision_uses_assigned_parent_slug_and_matches_install_refusal(
        self,
        session: AsyncSession,
        registry: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await seed_agent(session, name="Existing Reviewer Base", slug="reviewer-base", kind="harness")
        await seed_model_backend(session)
        monkeypatch.setattr(
            preflight_mod,
            "get_registry",
            lambda: SimpleNamespace(resolve_flag=AsyncMock(return_value=False)),
        )
        report = await preflight_bundle(
            session,
            ORG_ID,
            _collection(),
            viewer_team_id=None,
            role="admin",
            grants=None,
        )
        assert not report.installable
        invalid = [issue for issue in report.issues if issue.code == "agent_definition_invalid"]
        assert invalid
        assert "extends parent agent 'reviewer-base' version 1" in invalid[0].detail
        assert "not found in this organisation" in invalid[0].detail
        with pytest.raises(ValueError, match="extends parent agent 'reviewer-base' version 1"):
            await install_collection(
                session,
                ORG_ID,
                ACCOUNT_ID,
                _collection().id,
                secret_use_allowed=True,
                secret_use_actor=_admin_actor(),
            )

    async def test_standalone_template_create_pipeline_leaves_the_node_unbound(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        """A fresh org creating a pipeline straight from the template must not hit the
        reviewer's base-blueprint parent: the template references the reviewer by
        slug/version (the Starter Factory recipe shape), so create-pipeline leaves the
        node unbound instead of materialising an orphan child whose base is absent."""
        await seed_model_backend(session)
        name, _description, graph_nodes, edges, _agent_count, edge_count = _build_pipeline_from_template(_template(), None, None)
        assert name == "Reviewer Starter Review Pipeline"
        assert not edges
        assert edge_count == 0
        bound = await _bind_template_agent_slugs(session, ORG_ID, graph_nodes, account_id=ACCOUNT_ID)
        assert bound == 0
        node = graph_nodes[0]
        assert node["node_type"] == "sandbox_agent"
        assert not node.get("agent_id")
        assert node["template_id"] == "opencode"
        assert node["read_only"] is True
        validation = await GraphValidator().validate_definition(
            {"nodes": graph_nodes, "edges": []},
            session,
            pipeline_name=name,
            org_id=ORG_ID,
        )
        assert validation.is_valid, [(issue.code, issue.message) for issue in validation.issues if issue.severity == "error"]

    async def test_install_materialises_reviewers_with_parent_links_and_valid_pipeline(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        result = await _install(session)
        assert result.already_installed is False
        assert result.install.status == "installed"
        manifest = result.install.resolved_manifest or {}
        assert not manifest["warnings"]
        assert len(manifest["agents"]) == 3
        assert not result.install.connector_checklist

        agents = (await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all()
        by_slug = {agent.slug: agent for agent in agents}
        assert set(by_slug) == {"reviewer-base", "python-reviewer", "vue-typescript-reviewer"}
        assert by_slug["reviewer-base"].is_executable is False
        assert by_slug["python-reviewer"].is_executable is True
        assert by_slug["vue-typescript-reviewer"].is_executable is True

        versions = (await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == ORG_ID))).scalars().all()
        version_by_agent = {version.agent_id: version for version in versions}
        assert len(versions) == 3
        base_version = version_by_agent[by_slug["reviewer-base"].id]
        assert base_version.version_no == 1
        assert base_version.status == "published"
        assert base_version.kind == "harness"
        assert base_version.parent_version_id is None
        for slug in _REVIEWER_SLUGS:
            child_version = version_by_agent[by_slug[slug].id]
            assert child_version.version_no == 1
            assert child_version.status == "published"
            assert child_version.kind == "harness"
            assert child_version.parent_version_id == base_version.id
            assert child_version.resolved_json is not None
            resolved = child_version.resolved_json
            assert resolved["provenance"]["parent"]["chain"] == [str(base_version.id)]
            assert resolved["permissions"]["edit"] == "deny"
            assert resolved["permissions"]["write"] == "deny"
            assert resolved["model"]["modelClass"] == "builder"
            guidance_targets = {item["targetKey"] for item in resolved["guidanceSnippets"]}
            assert guidance_targets <= set(_BASE_SNIPPETS) | set(_PYTHON_SNIPPETS) | set(_VUE_SNIPPETS)

        base_resolved = base_version.resolved_json or {}
        assert {item["targetKey"] for item in base_resolved["roleSnippets"]} == {"agent-work-contract", "reviewer-role"}
        assert {item["targetKey"] for item in base_resolved["guidanceSnippets"]} == {
            "agent-evidence-honesty",
            "agent-scope-discipline",
            "agent-stop-safety",
            "reviewer-verdict-contract",
        }
        python_targets = {item["targetKey"] for item in (version_by_agent[by_slug["python-reviewer"].id].resolved_json or {})["guidanceSnippets"]}
        vue_targets = {item["targetKey"] for item in (version_by_agent[by_slug["vue-typescript-reviewer"].id].resolved_json or {})["guidanceSnippets"]}
        assert python_targets == {
            "agent-evidence-honesty",
            "agent-scope-discipline",
            "agent-stop-safety",
            "reviewer-verdict-contract",
            "python-stack-preset",
            "migration-safety-guidance",
        }
        assert vue_targets == {
            "agent-evidence-honesty",
            "agent-scope-discipline",
            "agent-stop-safety",
            "reviewer-verdict-contract",
            "vue-typescript-stack-preset",
        }

        snippet_slugs = (await session.execute(select(Snippet.slug).where(Snippet.organisation_id == ORG_ID))).scalars().all()
        assert set(snippet_slugs) == _BASE_SNIPPETS | _PYTHON_SNIPPETS | _VUE_SNIPPETS
        assert len(snippet_slugs) == len(set(snippet_slugs))
        snippet_versions = (await session.execute(select(SnippetVersion).where(SnippetVersion.organisation_id == ORG_ID))).scalars().all()
        assert len(snippet_versions) == len(_BASE_SNIPPETS | _PYTHON_SNIPPETS | _VUE_SNIPPETS)

        pipeline = (await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().one()
        nodes = pipeline.graph_nodes_json or []
        assert len(nodes) == 1
        node = nodes[0]
        assert node["node_type"] == "sandbox_agent"
        assert node["agent_id"] == str(by_slug["python-reviewer"].id)
        assert node["agent_id"] != str(by_slug["reviewer-base"].id)
        assert node["template_id"] == "opencode"
        assert node["model_class"] == "builder"
        assert node["read_only"] is True
        assert "environment_profile_id" not in node

        validation = await GraphValidator().validate_definition(
            {"nodes": nodes, "edges": []},
            session,
            pipeline_name=pipeline.name,
            org_id=ORG_ID,
        )
        errors = [issue for issue in validation.issues if issue.severity == "error"]
        assert not errors, [(issue.code, issue.message) for issue in errors]
        assert validation.is_valid

    async def test_install_is_idempotent(self, session: AsyncSession, registry: None) -> None:
        first = await _install(session)
        agent_count = len((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all())
        pipeline_count = len((await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().all())
        snippet_count = len((await session.execute(select(Snippet).where(Snippet.organisation_id == ORG_ID))).scalars().all())
        second = await install_collection(
            session,
            ORG_ID,
            ACCOUNT_ID,
            _collection().id,
            secret_use_allowed=True,
            secret_use_actor=_admin_actor(),
        )
        assert second.already_installed is True
        assert second.install.install_id == first.install.install_id
        assert len((await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all()) == agent_count
        assert len((await session.execute(select(Pipeline).where(Pipeline.organisation_id == ORG_ID))).scalars().all()) == pipeline_count
        assert len((await session.execute(select(Snippet).where(Snippet.organisation_id == ORG_ID))).scalars().all()) == snippet_count

    async def test_installed_agents_are_editable_and_catalogue_agents_copyable(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        await _install(session)
        agent = (await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID, Agent.slug == "python-reviewer"))).scalar_one()
        edited = await update_agent(session, agent.id, {"description": "Customised Python reviewer"})
        assert edited is not None
        assert edited.description == "Customised Python reviewer"

        copy = await copy_to_adapt(session, ORG_ID, _reviewer_agent("python-reviewer").id, created_by=ACCOUNT_ID)
        assert copy.source == "local"
        assert copy.slug == "python-reviewer-copy"
        assert copy.primitive_type == "agent"
        assert copy.content_json["slug"] == "python-reviewer"
        assert copy.content_json["extends"] == {"agent": "reviewer-base", "version": 1}


# ---------------------------------------------------------------------------
# Planned-parent resolution (bundle-internal parent, preflight without writes)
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


class TestPlannedParentResolution:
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
            await transfer._resolve_parent_version_id(
                AsyncMock(),
                ORG_ID,
                "Child",
                child_ad,
                kind="harness",
                planned_parents={("parent", 1): planned},
            )

    async def test_planned_parent_referenced_by_missing_extends_falls_back_to_db(self) -> None:
        planned = _planned_parent(slug="bundle-parent")
        session = AsyncMock()
        no_row = MagicMock()
        no_row.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=no_row)
        with pytest.raises(ValueError, match="was not found in this organisation"):
            await transfer._resolve_parent_version_id(
                session,
                ORG_ID,
                "Child",
                {
                    "kind": "harness",
                    "agent_version": 1,
                    "agent_version_status": "published",
                    "harness": "opencodev1",
                    "model_class": "builder",
                    "prompt_template": "Child.",
                    "extends": {"agent": "other-parent", "version": 1},
                },
                kind="harness",
                planned_parents={("bundle-parent", 1): planned},
            )


class TestPreflightBundleParentHelpers:
    def test_derived_slug_uses_declared_or_slugified_name(self) -> None:
        assert transfer.derive_imported_agent_slug("Named Agent", "good-slug", set()) == "good-slug"
        assert transfer.derive_imported_agent_slug("Named Agent", "Bad Slug", set()) == "named-agent"
        assert transfer.derive_imported_agent_slug("A -- B", None, set()) == "a-b"
        assert transfer.derive_imported_agent_slug("!!!", None, set()) == "agent"
        assert transfer.derive_imported_agent_slug("Reviewer Base", "reviewer-base", {"reviewer-base"}) == "reviewer-base-2"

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
        issues = await preflight_mod._agent_definition_issues(
            AsyncMock(),
            ORG_ID,
            {"agents": [{"name": "Not A Published Harness"}]},
        )
        assert not issues


class TestPlannedParentComposition:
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
            snippet_inputs={
                "sv-child": SnippetVersionInput(
                    id="sv-child",
                    snippet_id="snippet-child",
                    slug="child-preset",
                    kind="guidance",
                    version_no=1,
                    body="Child body",
                )
            },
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
            parent_snippet_inputs={
                "sv-parent": SnippetVersionInput(
                    id="sv-parent",
                    snippet_id="snippet-parent",
                    slug="parent-role",
                    kind="role",
                    version_no=1,
                    body="Parent body",
                )
            },
        )
        planned_parents = {("planned-child", 2): planned}
        ancestors, snippets = await transfer._parent_composition_context(
            AsyncMock(),
            ORG_ID,
            planned.version_id,
            planned_parents,
        )
        assert set(ancestors) == {str(ancestor_id), str(planned.version_id)}
        assert ancestors[str(planned.version_id)].parent_version_id == str(parent_id)
        assert ancestors[str(planned.version_id)].version_no == 2
        assert set(snippets) == {"sv-parent", "sv-child"}

    async def test_planned_lookup_falls_through_unknown_id_to_db(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
        planned = _planned_parent(slug="some-parent")
        with pytest.raises(ValueError, match="does not resolve to an agent version"):
            await transfer._effective_parent_model_fields(
                session,
                ORG_ID,
                uuid.uuid4(),
                {("some-parent", 1): planned},
            )

    async def test_preflight_validates_a_chained_bundle_parent_without_writing(
        self,
        session: AsyncSession,
        registry: None,
    ) -> None:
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
        created = (await session.execute(select(Agent).where(Agent.organisation_id == ORG_ID))).scalars().all()
        assert not created
