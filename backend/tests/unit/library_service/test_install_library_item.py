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
) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=pid,
        organisation_id=_ORG_ID,
        source=source,
        primitive_type=primitive_type,
        name=name,
        slug=slug,
        description=f"{name} description",
        author="Farna Control",
        version=version,
        content_json=content_json or {},
        deleted_at=deleted_at,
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
        # The declared entry node is carried, remapped to the new node id.
        assert bundle["pipeline"]["entry_node_id"] == nodes[0]["id"]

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
) -> tuple[Any, bool]:
    """Run ``install_library_item`` with the DB-facing seams patched out."""
    session = _session()
    with (
        patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=primitive)),
        patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=primitive.id)),
        patch.object(install_mod, "_find_live_install", new=AsyncMock(return_value=existing)),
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
            install, already_installed = await _install(primitive, existing=existing)

        assert already_installed is True
        assert install is existing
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
            install, already_installed = await _install(
                workflow,
                existing=None,
                pipeline_name="Onboarding Pipeline",
                pipeline_description="Created by the wizard",
            )

        assert already_installed is False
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
            install, already_installed = await _install(primitive, existing=None)

        assert already_installed is False
        bundle = materialise.await_args.kwargs["bundle"]
        assert len(bundle["agents"]) == 1
        assert bundle["agents"][0]["name"] == "Reviewer"
        assert bundle["pipeline"]["graph_nodes_json"][0]["agent_id"] == bundle["agents"][0]["id"]
        assert install.collection_version == primitive.version
