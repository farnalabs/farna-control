"""Unit tests for ``install_library_item`` — the onboarding install entry point (FAR-2838).

Pure unit tier: no DB, no Docker. The library resolver, the backing-row persist
and the materialiser are patched at the module boundary, so these tests pin the
decision logic that decides WHAT gets installed:

- the legacy ``workflow`` content shape (``{nodes: [{id, agent}], edges,
  entry}``) becomes a NON-EMPTY bundle graph with the resolved agent id bound to
  each node — the exact defect the ticket fixes (a wizard-created pipeline with
  an empty graph);
- an unresolvable agent slug fails loudly, naming the slug;
- a repeat call for an already-installed version creates nothing, and a
  different installed version points the caller at the upgrade flow.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.library_service import install as install_mod
from farna.core.library_service.install import (
    CollectionInstallError,
    CollectionNotPublishedError,
    LibraryItemInstallResult,
    PinResolutionError,
    _build_bundle_from_legacy_workflow,
    install_library_item,
)
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _prim(
    pid: uuid.UUID,
    *,
    primitive_type: str = "workflow",
    name: str = "Simplest Workflow",
    slug: str = "simplest-workflow",
    version: str = "1.0",
    source: str = "farna_control",
    content_json: dict[str, Any] | None = None,
    deleted_at: str | None = None,
    status: str | None = None,
    organisation_id: uuid.UUID = _ORG_ID,
) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=pid,
        organisation_id=organisation_id,
        source=source,
        primitive_type=primitive_type,
        name=name,
        slug=slug,
        description=f"{name} description",
        author="Farna Control",
        version=version,
        content_json=content_json or {},
        deleted_at=deleted_at,
        status=status,
    )


def _agent_primitive(slug: str, *, name: str | None = None, deleted_at: str | None = None) -> LibraryPrimitive:
    return _prim(
        uuid.uuid4(),
        primitive_type="agent",
        name=name or slug,
        slug=slug,
        content_json={"prompt_template": "do the thing", "connector_type_refs": []},
        deleted_at=deleted_at,
    )


def _legacy_workflow(content_json: dict[str, Any]) -> LibraryPrimitive:
    return _prim(uuid.uuid4(), primitive_type="workflow", content_json=content_json)


class TestBuildBundleFromLegacyWorkflow:
    async def test_produces_a_non_empty_graph_with_the_resolved_agent(self) -> None:
        implementer = _agent_primitive("spec-implementer", name="Spec Implementer")
        verifier = _agent_primitive("verifier", name="Verifier")
        workflow = _legacy_workflow(
            {
                "nodes": [
                    {"id": "implement", "agent": "spec-implementer"},
                    {"id": "verify", "agent": "verifier"},
                ],
                "edges": [{"source": "implement", "target": "verify"}],
                "entry": "implement",
            }
        )

        async def _resolve(_session: Any, _org_id: Any, primitive_type: str, slug: str, **_kwargs: Any) -> LibraryPrimitive | None:
            return {"spec-implementer": implementer, "verifier": verifier}.get(slug)

        with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=_resolve)):
            bundle = await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

        nodes = bundle["pipeline"]["graph_nodes_json"]
        assert len(nodes) == 2
        assert [agent["id"] for agent in bundle["agents"]] == [str(implementer.id), str(verifier.id)]
        assert [node["agent_id"] for node in nodes] == [str(implementer.id), str(verifier.id)]
        assert nodes[0]["node_type"] == "agent"
        assert nodes[0]["label"] == "Spec Implementer"
        # The edge is remapped onto the freshly generated node ids.
        assert len(bundle["edges"]) == 1
        assert bundle["edges"][0]["source_node_id"] == nodes[0]["id"]
        assert bundle["edges"][0]["target_node_id"] == nodes[1]["id"]
        # The import engine derives the entry node from the graph itself, so no
        # dead ``entry_node_id`` key is emitted.
        assert "entry_node_id" not in bundle["pipeline"]

    async def test_one_agent_bound_to_two_nodes_is_materialised_once(self) -> None:
        implementer = _agent_primitive("spec-implementer")
        workflow = _legacy_workflow(
            {
                "nodes": [
                    {"id": "first", "agent": "spec-implementer"},
                    {"id": "second", "agent": "spec-implementer"},
                ],
                "edges": [],
            }
        )

        with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=implementer)):
            bundle = await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

        assert len(bundle["agents"]) == 1
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 2
        assert {node["agent_id"] for node in bundle["pipeline"]["graph_nodes_json"]} == {str(implementer.id)}

    async def test_unresolved_agent_slug_raises_naming_the_slug(self) -> None:
        workflow = _legacy_workflow({"nodes": [{"id": "implement", "agent": "ghost-agent"}], "edges": []})

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=None)),
            pytest.raises(CollectionInstallError, match="ghost-agent"),
        ):
            await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

    async def test_soft_deleted_agent_raises_naming_the_slug(self) -> None:
        workflow = _legacy_workflow({"nodes": [{"id": "implement", "agent": "retired-agent"}], "edges": []})
        retired = _agent_primitive("retired-agent", deleted_at="2026-11-01T00:00:00+00:00")

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=retired)),
            pytest.raises(CollectionInstallError, match="retired-agent"),
        ):
            await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

    async def test_node_without_an_agent_reference_fails_loudly(self) -> None:
        """A node that cannot be materialised must not be dropped silently."""
        workflow = _legacy_workflow({"nodes": [{"id": "decision", "node_type": "manual"}], "edges": []})

        with pytest.raises(CollectionInstallError, match="decision"):
            await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

    async def test_empty_workflow_raises(self) -> None:
        with pytest.raises(CollectionInstallError, match="no nodes"):
            await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, _legacy_workflow({"nodes": [], "edges": []}))

    async def test_bundle_shaped_content_delegates_to_the_pin_walker(self) -> None:
        """Content already shaped as an export bundle keeps the pin-walker path."""
        workflow = _legacy_workflow({"bundle": {"pipeline": {"graph_nodes_json": [{"id": "w0", "node_type": "agent"}]}}})

        with patch.object(install_mod, "_build_bundle_from_pins", new=MagicMock(return_value={"sentinel": True})) as walker:
            bundle = await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

        assert bundle == {"sentinel": True}
        walker.assert_called_once_with([workflow])

    async def test_agent_schema_slugs_are_resolved_and_materialised(self) -> None:
        """A legacy agent's schema slug refs become real schema bundle entries."""
        input_schema = _prim(uuid.uuid4(), primitive_type="schema", name="PRD Input", slug="prd-input", content_json={"fields": [{"name": "title", "type": "string"}]})
        output_schema = _prim(uuid.uuid4(), primitive_type="schema", name="Requirements", slug="requirements-output", content_json={"fields": [{"name": "functional", "type": "array"}]})
        ingestion = _agent_primitive("prd-ingestion")
        # Same schema slug on BOTH sides: resolved once, never listed twice.
        ingestion.content_json = {"prompt_template": "ingest", "input_schema": "prd-input", "output_schema": "prd-input"}
        writer = _agent_primitive("requirements-writer")
        writer.content_json = {"prompt_template": "write", "input_schema": "prd-input", "output_schema": "requirements-output"}
        weird = _agent_primitive("weird")
        # Non-string and absent references are skipped, not crashed on.
        weird.content_json = {"prompt_template": "odd", "input_schema": 123, "output_schema": None}
        workflow = _legacy_workflow(
            {
                "nodes": [
                    {"id": "ingest", "agent": "prd-ingestion"},
                    {"id": "write", "agent": "requirements-writer"},
                    {"id": "odd", "agent": "weird"},
                ],
                "edges": [],
                "entry": "ingest",
            }
        )

        by_type_slug = {
            ("agent", "prd-ingestion"): ingestion,
            ("agent", "requirements-writer"): writer,
            ("agent", "weird"): weird,
            ("schema", "prd-input"): input_schema,
            ("schema", "requirements-output"): output_schema,
        }

        async def _resolve(_session: Any, _org_id: Any, primitive_type: str, slug: str, **_kwargs: Any) -> LibraryPrimitive | None:
            return by_type_slug.get((primitive_type, slug))

        with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=_resolve)):
            bundle = await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)

        assert {schema["name"] for schema in bundle["schemas"]} == {"PRD Input", "Requirements"}
        entries = {agent["name"]: agent for agent in bundle["agents"]}
        assert entries["prd-ingestion"]["input_schema_id"] == str(input_schema.id)
        assert entries["prd-ingestion"]["output_schema_id"] == str(input_schema.id)
        assert entries["requirements-writer"]["input_schema_id"] == str(input_schema.id)
        assert entries["requirements-writer"]["output_schema_id"] == str(output_schema.id)
        assert isinstance(entries["weird"]["input_schema_id"], str)
        assert not entries["weird"]["input_schema_id"]
        assert isinstance(entries["weird"]["output_schema_id"], str)
        assert not entries["weird"]["output_schema_id"]

    async def test_unresolvable_schema_slug_raises_naming_the_slug(self) -> None:
        """A schema reference that cannot be resolved fails loudly, never drops."""
        agent = _agent_primitive("requirements-writer")
        agent.content_json = {"prompt_template": "write", "input_schema": "ghost-schema"}
        workflow = _legacy_workflow({"nodes": [{"id": "write", "agent": "requirements-writer"}], "edges": []})

        async def _resolve(_session: Any, _org_id: Any, primitive_type: str, slug: str, **_kwargs: Any) -> LibraryPrimitive | None:
            return agent if (primitive_type, slug) == ("agent", "requirements-writer") else None

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=_resolve)),
            pytest.raises(CollectionInstallError, match="ghost-schema"),
        ):
            await _build_bundle_from_legacy_workflow(AsyncMock(), _ORG_ID, workflow)


def _session() -> MagicMock:
    """A session double carrying only the write contract the installer uses."""
    session = MagicMock(name="session")
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


async def _install(
    primitive: LibraryPrimitive,
    *,
    existing: MagicMock | None,
    pipeline_name: str | None = None,
    pipeline_description: str | None = None,
) -> LibraryItemInstallResult:
    """Run ``install_library_item`` with the DB-facing seams patched out."""
    session = _session()
    with (
        patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=primitive)),
        patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=primitive.id)),
        patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=existing)),
    ):
        return await install_library_item(
            session,
            _ORG_ID,
            _USER_ID,
            primitive.id,
            pipeline_name=pipeline_name,
            pipeline_description=pipeline_description,
        )


class TestInstallLibraryItemIdempotency:
    async def test_already_installed_same_version_creates_nothing(self) -> None:
        primitive = _legacy_workflow({"nodes": [{"id": "n", "agent": "a"}], "edges": []})
        existing = MagicMock(name="existing_install")
        existing.install_id = uuid.uuid4()
        existing.collection_version = primitive.version

        with patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise:
            result = await _install(primitive, existing=existing)

        assert result.already_installed is True
        assert result.install is existing
        assert result.primitive_type == "workflow"
        materialise.assert_not_awaited()

    async def test_installed_different_version_points_at_the_upgrade_flow(self) -> None:
        primitive = _legacy_workflow({"nodes": [{"id": "n", "agent": "a"}], "edges": []})
        existing = MagicMock(name="existing_install")
        existing.install_id = uuid.uuid4()
        existing.collection_version = "0.9"

        with (
            patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise,
            pytest.raises(CollectionInstallError, match="upgrade flow"),
        ):
            await _install(primitive, existing=existing)

        materialise.assert_not_awaited()


class TestInstallLibraryItemValidation:
    async def test_missing_primitive_raises(self) -> None:
        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=None)),
            pytest.raises(CollectionInstallError, match="not found"),
        ):
            await install_library_item(_session(), _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_unsupported_primitive_type_names_the_accepted_types(self) -> None:
        primitive = _prim(uuid.uuid4(), primitive_type="schema", name="A Schema", slug="a-schema")

        with pytest.raises(CollectionInstallError) as excinfo:
            await _install(primitive, existing=None)

        message = str(excinfo.value)
        assert "schema" in message
        for accepted in ("library_collection", "pipeline_template", "workflow"):
            assert accepted in message


class TestInstallLibraryItemMaterialisation:
    async def test_new_install_uses_the_workflow_graph_and_the_requested_name(self) -> None:
        implementer = _agent_primitive("spec-implementer")
        workflow = _legacy_workflow(
            {
                "nodes": [{"id": "spec-implementer", "agent": "spec-implementer"}],
                "edges": [],
                "entry": "spec-implementer",
            }
        )
        pipeline_id = uuid.uuid4()
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(pipeline_id)})

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=implementer)),
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            result = await _install(
                workflow,
                existing=None,
                pipeline_name="Onboarding Pipeline",
                pipeline_description="Created by the wizard",
            )

        install = result.install
        assert result.already_installed is False
        assert result.primitive_type == "workflow"
        assert install.status == "installed"
        assert install.collection_id == workflow.id
        assert install.collection_version == workflow.version
        assert (install.resolved_manifest or {})["pipeline_id"] == str(pipeline_id)

        kwargs = materialise.await_args.kwargs
        assert kwargs["pipeline_name_override"] == "Onboarding Pipeline"
        bundle = kwargs["bundle"]
        assert bundle["pipeline"]["description"] == "Created by the wizard"
        nodes = bundle["pipeline"]["graph_nodes_json"]
        assert nodes
        assert nodes[0]["agent_id"] == str(implementer.id)

    async def test_pipeline_name_defaults_to_the_primitive_name(self) -> None:
        primitive = _prim(
            uuid.uuid4(),
            primitive_type="workflow",
            name="Simplest Workflow",
            content_json={"nodes": [{"id": "n", "agent": "spec-implementer"}], "edges": []},
        )
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())})
        implementer = _agent_primitive("spec-implementer")

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=implementer)),
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            await _install(primitive, existing=None)

        kwargs = materialise.await_args.kwargs
        assert kwargs["pipeline_name_override"] == "Simplest Workflow"
        # No description supplied → the primitive's own description is used.
        assert kwargs["bundle"]["pipeline"]["description"] == "Simplest Workflow description"

    async def test_pipeline_template_installs_from_the_primitive_itself(self) -> None:
        primitive = _prim(
            uuid.uuid4(),
            primitive_type="pipeline_template",
            name="Review Template",
            slug="review-template",
            content_json={
                "agents": [{"name": "Reviewer", "prompt_template": "review it"}],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
                "edges": [],
            },
        )
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())})

        with (
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            result = await _install(primitive, existing=None)

        assert result.already_installed is False
        assert result.primitive_type == "pipeline_template"
        bundle = materialise.await_args.kwargs["bundle"]
        assert len(bundle["agents"]) == 1
        assert bundle["agents"][0]["name"] == "Reviewer"
        assert bundle["pipeline"]["graph_nodes_json"][0]["agent_id"] == bundle["agents"][0]["id"]
        assert result.install.collection_version == primitive.version

    async def test_pipeline_template_embedded_agent_connector_refs_drive_the_checklist(self) -> None:
        """Finding 1: a template's embedded agent connector refs reach the checklist."""
        primitive = _prim(
            uuid.uuid4(),
            primitive_type="pipeline_template",
            name="Review Template",
            slug="review-template",
            content_json={
                "agents": [{"name": "Reviewer", "prompt_template": "review it", "connector_type_refs": [{"connector_type_id": "github"}]}],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
                "edges": [],
            },
        )
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())})

        with (
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            result = await _install(primitive, existing=None)

        checklist = result.install.connector_checklist or []
        assert [entry["connector_type_id"] for entry in checklist] == ["github"]
        assert checklist[0]["status"] == "pending"


def _collection(
    content_json: dict[str, Any],
    *,
    status: str | None = "published",
    name: str = "Team Review Collection",
    slug: str = "team-review-collection",
) -> LibraryPrimitive:
    return _prim(
        uuid.uuid4(),
        primitive_type="library_collection",
        name=name,
        slug=slug,
        content_json=content_json,
        status=status,
    )


class TestEmptyPipelineGraphGuard:
    """MAJOR A: a bundle that assembles no graph nodes is refused, never installed."""

    async def test_schema_only_collection_is_rejected(self) -> None:
        """A collection that pins only a schema would install an empty pipeline."""
        schema = _prim(uuid.uuid4(), primitive_type="schema", name="A Schema", slug="a-schema")
        collection = _collection({"pins": [{"slug": "a-schema", "version": "1.0"}]})

        with (
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[schema])),
            patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise,
            pytest.raises(CollectionInstallError, match="empty pipeline") as excinfo,
        ):
            await _install(collection, existing=None)

        # The message names the item so the 422 is actionable.
        assert "Team Review Collection" in str(excinfo.value)
        assert "contains a workflow" in str(excinfo.value)
        materialise.assert_not_awaited()

    async def test_pipeline_template_with_no_graph_is_rejected(self) -> None:
        """A template whose content carries no graph nodes installs nothing useful."""
        template = _prim(
            uuid.uuid4(),
            primitive_type="pipeline_template",
            name="Empty Template",
            slug="empty-template",
            content_json={},
        )

        with (
            patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise,
            pytest.raises(CollectionInstallError, match="empty pipeline"),
        ):
            await _install(template, existing=None)

        materialise.assert_not_awaited()

    async def test_non_empty_legacy_graph_is_not_rejected(self) -> None:
        """The guard passes a legacy workflow that resolves to a real graph."""
        implementer = _agent_primitive("spec-implementer")
        workflow = _legacy_workflow({"nodes": [{"id": "n", "agent": "spec-implementer"}], "edges": []})
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())})

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=implementer)),
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            result = await _install(workflow, existing=None)

        assert result.already_installed is False
        assert materialise.await_args.kwargs["bundle"]["pipeline"]["graph_nodes_json"]


class TestCollectionDispatch:
    """MAJOR D: the ``library_collection`` dispatch walks its resolved pins."""

    async def test_collection_dispatches_its_manifest_pins(self) -> None:
        agent = _agent_primitive("spec-implementer", name="Spec Implementer")
        collection = _collection({"pins": [{"slug": "spec-implementer", "version": "1.0"}]})
        materialise = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())})

        with (
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[agent])) as resolve_pins,
            patch.object(install_mod, "materialize_import", new=materialise),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            result = await _install(collection, existing=None, pipeline_name="Pinned Pipeline")

        assert result.primitive_type == "library_collection"
        assert result.already_installed is False
        resolve_pins.assert_awaited_once()
        bundle = materialise.await_args.kwargs["bundle"]
        assert [agent_entry["name"] for agent_entry in bundle["agents"]] == ["Spec Implementer"]
        nodes = bundle["pipeline"]["graph_nodes_json"]
        assert len(nodes) == 1
        assert nodes[0]["agent_id"] == str(agent.id)

    async def test_collection_that_is_not_published_is_refused(self) -> None:
        collection = _collection({"pins": [{"slug": "spec-implementer", "version": "1.0"}]}, status="draft")

        with (
            patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise,
            pytest.raises(CollectionNotPublishedError, match="must be published"),
        ):
            await _install(collection, existing=None)

        materialise.assert_not_awaited()


class TestResolveManifestPins:
    async def test_pin_without_a_version_raises(self) -> None:
        collection = _collection({"pins": [{"slug": "a-schema"}]})

        with pytest.raises(PinResolutionError, match="missing slug or version"):
            await install_mod._resolve_manifest_pins(AsyncMock(), _ORG_ID, collection)

    async def test_collection_with_no_pins_raises(self) -> None:
        with pytest.raises(CollectionInstallError, match="no manifest pins"):
            await install_mod._resolve_manifest_pins(AsyncMock(), _ORG_ID, _collection({}))


class TestResolveVisiblePrimitive:
    """The shared resolver's org-row and visible-everywhere fallback arms."""

    async def test_org_owned_row_wins_without_registry_fallback(self) -> None:
        primitive = _prim(uuid.uuid4())
        session = AsyncMock()
        session.get = AsyncMock(return_value=primitive)
        registry = AsyncMock(return_value=None)

        with patch.object(install_mod, "get_primitive", new=registry):
            resolved = await install_mod._resolve_visible_primitive(session, _ORG_ID, primitive.id)

        assert resolved is primitive
        registry.assert_not_awaited()

    async def test_visible_everywhere_registry_row_is_accepted(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=None)
        builtin = _prim(uuid.uuid4(), source="farna_control")
        builtin.organisation_id = uuid.uuid4()

        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=builtin)):
            resolved = await install_mod._resolve_visible_primitive(session, _ORG_ID, builtin.id)

        assert resolved is builtin

    async def test_cross_org_local_row_stays_invisible(self) -> None:
        session = AsyncMock()
        session.get = AsyncMock(return_value=None)
        foreign = _prim(uuid.uuid4(), source="local")
        foreign.organisation_id = uuid.uuid4()

        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=foreign)):
            resolved = await install_mod._resolve_visible_primitive(session, _ORG_ID, foreign.id)

        assert resolved is None


class TestMaterialiseFailure:
    async def test_failure_is_logged_and_reraised(self, caplog: pytest.LogCaptureFixture) -> None:
        """A materialize_import failure must propagate (all-or-nothing), not be swallowed."""
        implementer = _agent_primitive("spec-implementer")
        workflow = _legacy_workflow({"nodes": [{"id": "n", "agent": "spec-implementer"}], "edges": []})
        materialise = AsyncMock(side_effect=ValueError("invalid bundle"))

        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=implementer)),
            patch.object(install_mod, "materialize_import", new=materialise),
            pytest.raises(ValueError, match="invalid bundle"),
        ):
            await _install(workflow, existing=None)

        assert "materialize_import failed" in caplog.text


class TestInstallCollectionNotFound:
    async def test_missing_collection_raises(self) -> None:
        """The collection entry point refuses an unresolvable primitive (parity guard)."""
        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=None)),
            pytest.raises(CollectionInstallError, match="not found"),
        ):
            await install_mod.install_collection(_session(), _ORG_ID, _USER_ID, uuid.uuid4())


class TestFindLiveInstallForSlug:
    """Finding 5: the live-install lookup keys on the item's slug lineage.

    ``collection_id`` is a per-version row, so an id-only lookup cannot see a
    DIFFERENT version of the same primitive. This inspects the real statement
    the lookup issues — the unit idempotency tests patch the seam, so without
    this the slug keying would be unproven.
    """

    async def test_statement_matches_source_and_slug_not_just_collection_id(self) -> None:
        tenant_org = uuid.uuid4()
        primitive = _prim(
            uuid.uuid4(),
            source="farna_control",
            slug="prd-to-requirements",
            organisation_id=tenant_org,
        )
        session = MagicMock()
        execute_result = MagicMock()
        execute_result.scalars.return_value.all.return_value = [uuid.uuid4()]
        execute_result.scalars.return_value.first.return_value = None
        session.execute = AsyncMock(return_value=execute_result)

        await install_mod._find_live_install_for_slug(session, tenant_org, primitive)

        lineage_statement = session.execute.await_args_list[0].args[0]
        lineage_sql = str(lineage_statement)
        assert "library_primitives.slug" in lineage_sql
        assert "library_primitives.source" in lineage_sql
        assert "library_primitives.organisation_id" in lineage_sql

        install_statement = session.execute.await_args_list[-1].args[0]
        install_sql = str(install_statement)
        assert "collection_install.organisation_id" in install_sql
        assert "collection_install.collection_id" in install_sql

    async def test_builtin_lineage_is_read_under_the_sentinel_rls_context(self) -> None:
        """The built-in primitive rows live under the sentinel org, so the
        lineage id read must switch RLS to it and restore the org afterwards —
        a read under the installing org's context hides them on NOBYPASSRLS."""
        tenant_org = uuid.uuid4()
        primitive = _prim(
            uuid.uuid4(),
            source="farna_control",
            slug="simplest-workflow",
            organisation_id=install_mod.BUILTIN_ORG_ID,
        )
        session = MagicMock()
        execute_result = MagicMock()
        execute_result.scalars.return_value.all.return_value = [uuid.uuid4()]
        execute_result.scalars.return_value.first.return_value = None
        session.execute = AsyncMock(return_value=execute_result)

        with patch.object(install_mod, "set_rls_org", new=AsyncMock()) as set_rls:
            await install_mod._find_live_install_for_slug(session, tenant_org, primitive)

        assert [call.args[1] for call in set_rls.await_args_list] == [
            install_mod.BUILTIN_ORG_ID,
            tenant_org,
        ]

    async def test_returns_none_when_the_lineage_has_no_rows(self) -> None:
        tenant_org = uuid.uuid4()
        primitive = _prim(
            uuid.uuid4(),
            source="farna_control",
            slug="unknown-item",
            organisation_id=tenant_org,
        )
        session = MagicMock()
        execute_result = MagicMock()
        execute_result.scalars.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=execute_result)

        result = await install_mod._find_live_install_for_slug(session, tenant_org, primitive)

        assert result is None
        assert session.execute.await_count == 1
