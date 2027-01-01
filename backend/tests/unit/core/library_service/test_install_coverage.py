"""Unit tests lifting new-code coverage on farna.core.library_service.install.

The backend unit suite (pytest tests/unit/ --cov=src/farna) is what feeds
backend/coverage.xml to SonarCloud, and SonarCloud's new-code quality gate is
computed from exactly those lines.  The installed-collection install path is
integration-tested (tests/integration/test_library_collection_lifecycle.py) but
integration suites are excluded from the SonarCloud coverage denominator, so the
bundle-building / pin-resolution / persist helpers in install.py were otherwise
uncovered on the PR's new lines.

These tests exercise the pure helpers and the DB-touching service functions with
contract-correct AsyncMock sessions (no live DB), mirroring the style of the
existing TestInstallCollectionService tests.
"""

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.routes.pipelines import PipelineGraphEdge, PipelineGraphNode
from farna.core import workflow_import_export as wix
from farna.core.library_service import install as install_mod
from farna.core.library_service._seed_data import BUILTIN_ORG_ID
from farna.core.library_service.install import (
    TEMPLATE_GRAPH_EDGE_FIELDS,
    TEMPLATE_GRAPH_NODE_FIELDS,
    CollectionInstallError,
    CollectionNotPublishedError,
    ConnectorBindingUnresolvedError,
    PinResolutionError,
    _append_agent_pin,
    _append_pipeline_template_pin,
    _build_bundle_from_pins,
    _build_connector_checklist,
    _clone_builtin,
    _definition_from_field_spec,
    _definition_from_fields,
    _persist_collection_row,
    _resolve_collection,
    _resolve_pin,
    _schema_definition_from_content,
    _template_node_entry,
    _transient_primitives,
    apply_resolved_connector_bindings,
    connector_binding_type_id,
    install_collection,
    remap_template_node_references,
    resolve_connector_types_for_nodes,
    template_declares_triggers,
)
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.pipeline_edge import PipelineEdge

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _prim(
    pid: uuid.UUID,
    *,
    source: str = "modulo",
    primitive_type: str = "schema",
    name: str = "n",
    slug: str = "s",
    author: str = "a",
    version: str = "1.0",
    content_json: dict[str, Any] | None = None,
    deleted_at: str | None = None,
    **kw: Any,
) -> LibraryPrimitive:
    kw.setdefault("organisation_id", _ORG_ID)
    return LibraryPrimitive(
        id=pid,
        source=source,
        primitive_type=primitive_type,
        name=name,
        slug=slug,
        author=author,
        version=version,
        content_json=content_json or {},
        deleted_at=deleted_at,
        **kw,
    )


# ---------------------------------------------------------------------------
# Pure schema-definition helpers
# ---------------------------------------------------------------------------


class TestFieldSpecToSchema:
    def test_string_spec(self) -> None:
        assert _definition_from_field_spec("string") == {"type": "string"}

    def test_named_type_maps_and_enum(self) -> None:
        out = _definition_from_field_spec({"type": "integer", "enum": [1, 2, 3]})
        assert out == {"type": "integer", "enum": [1, 2, 3]}

    def test_unknown_type_defaults_to_string(self) -> None:
        assert _definition_from_field_spec({"type": "banana"}) == {"type": "string"}

    def test_non_dict_non_str_falls_back(self) -> None:
        assert _definition_from_field_spec(42) == {"type": "string"}
        assert _definition_from_field_spec(None) == {"type": "string"}

    def test_named_subfield_map_becomes_object(self) -> None:
        out = _definition_from_field_spec({"findings": {"severity": {"type": "string"}}})
        assert out["type"] == "object"
        assert out["properties"]["findings"]["type"] == "object"
        assert out["properties"]["findings"]["properties"]["severity"] == {"type": "string"}

    def test_subfield_required_is_skipped(self) -> None:
        out = _definition_from_field_spec({"findings": {"required": True, "severity": {"type": "string"}}})
        props = out["properties"]["findings"]["properties"]
        assert "required" not in props


class TestFieldsToSchema:
    def test_full_fields(self) -> None:
        fields: list[dict[str, Any]] = [
            {"name": "title", "type": "string", "required": True},
            {"name": "count", "type": "integer"},
            {"name": "notes", "type": "text"},
            {"name": "", "type": "string"},  # empty name skipped
        ]
        definition = _definition_from_fields(fields)
        assert definition["type"] == "object"
        assert definition["required"] == ["title"]
        assert definition["properties"]["title"] == {"type": "string"}
        assert definition["properties"]["count"] == {"type": "integer"}
        assert definition["properties"]["notes"] == {"type": "string"}
        assert set(definition["properties"]) == {"title", "count", "notes"}

    def test_empty_fields(self) -> None:
        definition = _definition_from_fields([])
        assert definition == {"type": "object", "properties": {}}


class TestSchemaDefinitionFromContent:
    def test_definition_json_wins(self) -> None:
        content = {"definition_json": {"type": "object", "properties": {}}}
        out = _schema_definition_from_content(content)
        assert isinstance(out, dict)
        assert out == content["definition_json"]

    def test_fields_fallback(self) -> None:
        content = {"fields": [{"name": "x", "type": "string"}]}
        out = _schema_definition_from_content(content)
        assert isinstance(out, dict)
        assert out["type"] == "object"
        assert out["properties"]["x"] == {"type": "string"}

    def test_neither_returns_none(self) -> None:
        assert _schema_definition_from_content({}) is None
        assert _schema_definition_from_content({"definition_json": {}}) is None


# ---------------------------------------------------------------------------
# Connector checklist helpers
# ---------------------------------------------------------------------------


class TestConnectorChecklist:
    def test_dedupes_by_type(self) -> None:
        bundle = {
            "agents": [
                {"connector_type_refs": ["github", {"connector_type_id": "slack"}]},
                {"connector_type_refs": ["github"]},
            ]
        }
        checklist = _build_connector_checklist(bundle)
        ids = [c["connector_type_id"] for c in checklist]
        assert ids == ["github", "slack"]
        for c in checklist:
            assert c["status"] == "pending"

    def test_no_agents_means_empty(self) -> None:
        assert not _build_connector_checklist({"agents": []})

    def test_ignores_non_dict_entries_and_agents_without_refs(self) -> None:
        bundle = {
            "agents": [
                "not-a-dict",
                {"name": "no refs"},
                {"name": "empty refs", "connector_type_refs": None},
                {"name": "whitespace ref", "connector_type_refs": [""]},
            ]
        }
        assert not _build_connector_checklist(bundle)


# ---------------------------------------------------------------------------
# _transient_primitives / _clone_builtin
# ---------------------------------------------------------------------------


class TestTransientPrimitives:
    def test_filters_to_transient_only(self) -> None:
        transient = _prim(uuid.uuid4())
        persistent = _prim(uuid.uuid4())
        with patch.object(install_mod, "sa_inspect") as mock_inspect:

            def _inspect(p: Any) -> Any:
                m = MagicMock()
                m.transient = p is transient
                return m

            mock_inspect.side_effect = _inspect
            result = _transient_primitives([transient, persistent])
        assert result == [transient]


class TestCloneBuiltin:
    def test_clone_copies_fields(self) -> None:
        src = _prim(
            uuid.uuid4(),
            primitive_type="agent",
            name="Agent",
            slug="agent",
            content_json={"prompt_template": "do"},
            source="farna_control",
            tags=["x"],
            description="d",
            verified=True,
            checksum="c",
            ed25519_signature="sig",
            download_count=5,
            average_rating=None,
            review_count=2,
            owner_team_id=None,
            visibility="org",
            tier="native",
            account_id=_USER_ID,
            auto_update=True,
            contribution_status="published",
            status="published",
            manifest_pins=[{"slug": "a", "version": "1.0"}],
        )
        clone = _clone_builtin(src)
        assert clone.id == src.id
        assert clone.source == "farna_control"
        assert clone.content_json == {"prompt_template": "do"}
        assert clone.tags == ["x"]
        assert clone.verified is True
        assert clone.download_count == 5
        assert clone.manifest_pins == [{"slug": "a", "version": "1.0"}]


# ---------------------------------------------------------------------------
# _resolve_collection / _resolve_pin
# ---------------------------------------------------------------------------


class TestResolveCollection:
    async def test_org_owned_row_wins(self) -> None:
        coll = _prim(uuid.uuid4(), primitive_type="library_collection", organisation_id=_ORG_ID)
        session = MagicMock()
        session.get = AsyncMock(return_value=coll)
        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=None)):
            assert await _resolve_collection(session, _ORG_ID, coll.id) is coll

    async def test_resolver_fallback_visible_everywhere(self) -> None:
        coll = _prim(uuid.uuid4(), primitive_type="library_collection", organisation_id=uuid.uuid4())
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        resolved = _prim(coll.id, primitive_type="library_collection", source="farna_control", organisation_id=uuid.uuid4())
        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=resolved)):
            assert await _resolve_collection(session, _ORG_ID, coll.id) is resolved

    async def test_resolver_fallback_org_owned(self) -> None:
        coll = _prim(uuid.uuid4(), primitive_type="library_collection", organisation_id=uuid.uuid4())
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        resolved = _prim(coll.id, primitive_type="library_collection", organisation_id=_ORG_ID)
        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=resolved)):
            assert await _resolve_collection(session, _ORG_ID, coll.id) is resolved

    async def test_resolver_fallback_cross_org_invisible(self) -> None:
        coll = _prim(uuid.uuid4(), primitive_type="library_collection", organisation_id=uuid.uuid4())
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        resolved = _prim(coll.id, primitive_type="library_collection", source="local", organisation_id=uuid.uuid4())
        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=resolved)):
            assert await _resolve_collection(session, _ORG_ID, coll.id) is None

    async def test_resolver_none(self) -> None:
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        with patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=None)):
            assert await _resolve_collection(session, _ORG_ID, uuid.uuid4()) is None


class TestResolvePin:
    async def test_resolves_first_matching_type(self) -> None:
        session = MagicMock()
        prim = _prim(uuid.uuid4(), primitive_type="schema", slug="s", version="1.0")
        with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=prim)):
            assert await _resolve_pin(session, _ORG_ID, "s", "1.0") is prim

    async def test_version_mismatch_raises(self) -> None:
        session = MagicMock()
        prim = _prim(uuid.uuid4(), primitive_type="schema", slug="s", version="2.0")
        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(return_value=prim)),
            pytest.raises(PinResolutionError, match="does not match"),
        ):
            await _resolve_pin(session, _ORG_ID, "s", "1.0")

    async def test_deleted_pin_skipped_then_not_found(self) -> None:
        session = MagicMock()
        deleted = _prim(uuid.uuid4(), primitive_type="schema", slug="s", version="1.0", deleted_at="2020-01-01")
        with (
            patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=[deleted, None, None, None, None])),
            pytest.raises(PinResolutionError, match="does not resolve"),
        ):
            await _resolve_pin(session, _ORG_ID, "s", "1.0")

    async def test_agent_type_resolves(self) -> None:
        session = MagicMock()
        agent = _prim(uuid.uuid4(), primitive_type="agent", slug="a", version="3.0")
        with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=[None, agent])):
            assert await _resolve_pin(session, _ORG_ID, "a", "3.0") is agent


# ---------------------------------------------------------------------------
# _persist_collection_row
# ---------------------------------------------------------------------------


def _session_with_get_dispatch(**gets: Any) -> MagicMock:
    """AsyncMock session whose ``get`` dispatches on the model class name."""
    session = MagicMock(name="session")
    session.add = MagicMock()
    session.flush = AsyncMock()

    async def _get(model: Any, key: Any) -> Any:
        return gets.get(model.__name__)

    session.get = AsyncMock(side_effect=_get)
    return session


def _execute_returning(value: Any) -> AsyncMock:
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=value)
    return AsyncMock(return_value=result)


class TestPersistCollectionRow:
    async def test_persistent_row_returned_untouched(self) -> None:
        coll = _prim(uuid.uuid4(), primitive_type="library_collection")
        session = MagicMock(name="session")
        with (
            patch.object(install_mod, "_transient_primitives", new=MagicMock(return_value=[])),
            patch.object(install_mod, "set_rls_org", new=AsyncMock()) as rls,
        ):
            result = await _persist_collection_row(session, _ORG_ID, coll)
        assert result == coll.id
        rls.assert_not_called()
        session.add.assert_not_called()

    async def test_missing_sentinel_org_raises_actionable(self) -> None:
        coll = _collection()
        session = _session_with_get_dispatch(Organisation=None)
        with (
            patch.object(install_mod, "set_rls_org", new=AsyncMock()),
            pytest.raises(CollectionInstallError, match="alembic upgrade head"),
        ):
            await _persist_collection_row(session, _ORG_ID, coll)

    async def test_rls_context_restored_even_on_error(self) -> None:
        coll = _collection()
        session = _session_with_get_dispatch(Organisation=None)
        with (
            patch.object(install_mod, "set_rls_org", new=AsyncMock()) as rls,
            pytest.raises(CollectionInstallError),
        ):
            await _persist_collection_row(session, _ORG_ID, coll)
        assert [call.args[1] for call in rls.call_args_list] == [BUILTIN_ORG_ID, _ORG_ID]

    async def test_tuple_hit_same_content_reuses_row(self) -> None:
        coll = _collection()
        existing = _prim(
            coll.id,
            primitive_type="library_collection",
            name="My Collection",
            slug="my-collection",
            source="local",
            version="1.0",
            manifest_pins=[],
        )
        session = _session_with_get_dispatch(Organisation=MagicMock())
        session.execute = _execute_returning(existing)
        with patch.object(install_mod, "set_rls_org", new=AsyncMock()):
            result = await _persist_collection_row(session, _ORG_ID, coll)
        assert result == existing.id
        session.add.assert_not_called()
        session.flush.assert_not_awaited()

    async def test_tuple_hit_stale_content_resyncs(self) -> None:
        coll = _collection()
        existing = _prim(
            coll.id,
            primitive_type="library_collection",
            name="My Collection",
            slug="my-collection",
            source="local",
            version="1.0",
            manifest_pins=[],
        )
        existing.checksum = "stale-checksum"
        session = _session_with_get_dispatch(Organisation=MagicMock())
        session.execute = _execute_returning(existing)
        with patch.object(install_mod, "set_rls_org", new=AsyncMock()):
            result = await _persist_collection_row(session, _ORG_ID, coll)
        assert result == existing.id
        assert existing.checksum == coll.checksum
        assert existing.manifest_pins == coll.manifest_pins
        session.add.assert_not_called()
        session.flush.assert_awaited_once()

    async def test_tuple_miss_soft_deleted_pk_holder_reused(self) -> None:
        coll = _collection()
        holder = _prim(coll.id, primitive_type="library_collection", deleted_at="2020-01-01")
        session = _session_with_get_dispatch(Organisation=MagicMock(), LibraryPrimitive=holder)
        session.execute = _execute_returning(None)
        with patch.object(install_mod, "set_rls_org", new=AsyncMock()):
            result = await _persist_collection_row(session, _ORG_ID, coll)
        assert result == coll.id
        session.add.assert_not_called()

    async def test_tuple_and_pk_miss_inserts_clone(self) -> None:
        coll = _collection()
        session = _session_with_get_dispatch(Organisation=MagicMock(), LibraryPrimitive=None)
        session.execute = _execute_returning(None)
        with patch.object(install_mod, "set_rls_org", new=AsyncMock()):
            result = await _persist_collection_row(session, _ORG_ID, coll)
        added = [call.args[0] for call in session.add.call_args_list]
        assert len(added) == 1
        assert added[0].id == coll.id
        assert result == coll.id
        session.flush.assert_awaited_once()


# ---------------------------------------------------------------------------
# Bundle building
# ---------------------------------------------------------------------------


def _make_schema_pin(pid: uuid.UUID, *, fields: list[dict[str, Any]] | None = None, definition_json: dict[str, Any] | None = None) -> LibraryPrimitive:
    content: dict[str, Any] = {}
    if definition_json is not None:
        content["definition_json"] = definition_json
    if fields is not None:
        content["fields"] = fields
    return _prim(pid, primitive_type="schema", name="Schema", slug="schema", content_json=content)


def _make_agent_pin(
    pid: uuid.UUID,
    *,
    input_schema: str | None = None,
    output_schema: str | None = None,
    connector_refs: list[Any] | None = None,
) -> LibraryPrimitive:
    content = {
        "prompt_template": "do the thing",
        "input_schema": input_schema,
        "output_schema": output_schema,
        "connector_type_refs": connector_refs or [],
        "checks": {"foo": "bar"},
        "retry_policy": {"max": 1},
        "token_budget": 100,
    }
    return _prim(pid, primitive_type="agent", name="Agent", slug="agent", content_json=content)


def _make_pipeline_template_pin(pid: uuid.UUID) -> LibraryPrimitive:
    content = {
        "agents": [
            {"name": "Tpl Agent", "prompt_template": "go", "input_schema": "ctx", "output_schema": "out"},
        ],
        "graph_nodes": [
            {"id": "n0", "node_type": "agent", "agent_index": 0, "position": {"x": 1, "y": 2}},
        ],
        "edges": [
            {"source_node_id": "n0", "target_node_id": "n1", "edge_type": "normal", "hitl_review_config": {"k": "v"}},
        ],
    }
    return _prim(pid, primitive_type="pipeline_template", name="Tpl", slug="tpl", content_json=content)


def _make_workflow_pin(pid: uuid.UUID) -> LibraryPrimitive:
    content = {
        "bundle": {
            "pipeline": {
                "graph_nodes_json": [{"id": "w0", "node_type": "agent"}],
            },
            "agents": [{"id": "a0", "name": "Wf Agent", "prompt_template": "x"}],
            "schemas": [{"id": "s0", "name": "Wf Schema", "definition_json": {"type": "object"}}],
            "edges": [{"source": "w0", "target": "w1"}],
        }
    }
    return _prim(pid, primitive_type="workflow", name="Wf", slug="wf", content_json=content)


# What ``strip_graph_node_credentials`` records when a v1 export removes node
# credentials (FAR-1181) — the shape ``_warn_redacted_credentials`` renders.
_REDACTED_RECORD: list[dict[str, Any]] = [
    {
        "node_id": "4c7e9a10-8f3a-4d61-9b2c-4a5e6f809012",
        "field": "env_vars",
        "path": "GITHUB_TOKEN",
        "reason": "key-classified credential",
    },
    {
        "node_id": "4c7e9a10-8f3a-4d61-9b2c-4a5e6f809012",
        "field": "parameter_overrides",
        "path": "nested.password",
        "reason": "key-classified credential",
    },
]


def _workflow_pin_with_record(redacted: list[dict[str, Any]] | None) -> LibraryPrimitive:
    """A collection workflow pin whose embedded bundle is a v1 export bundle.

    ``redacted`` is the export's credential-redaction record; ``None`` models a
    bundle with nothing stripped (or one exported before FAR-1181). The bundle
    carries no agents / schemas / edges so the collection-install test below can
    drive the REAL ``materialize_import`` without any DB write beyond the
    pipeline itself.
    """
    bundle: dict[str, Any] = {
        "pipeline": {
            "name": "Shipped",
            "description": "shipped workflow",
            "graph_nodes_json": [{"id": "w0", "node_type": "agent", "position": {"x": 0, "y": 0}}],
        },
        "agents": [],
        "schemas": [],
        "edges": [],
    }
    if redacted is not None:
        bundle["redacted_credentials"] = redacted
    return _prim(
        uuid.uuid4(),
        primitive_type="workflow",
        name="Shipped WF",
        slug="shipped-wf",
        version="1.0",
        content_json={"bundle": bundle},
    )


class TestBuildBundleFromPins:
    def test_schema_pin(self) -> None:
        pid = uuid.uuid4()
        pin = _make_schema_pin(pid, fields=[{"name": "x", "type": "string", "required": True}])
        bundle = _build_bundle_from_pins([pin])
        assert bundle["schemas"][0]["id"] == str(pid)
        assert bundle["schemas"][0]["definition_json"]["type"] == "object"
        assert bundle["pipeline"]["name"] == "Collection Install"

    def test_schema_pin_with_definition_json(self) -> None:
        pid = uuid.uuid4()
        pin = _make_schema_pin(pid, definition_json={"type": "object", "properties": {}})
        bundle = _build_bundle_from_pins([pin])
        assert bundle["schemas"][0]["definition_json"] == {"type": "object", "properties": {}}

    def test_agent_pin_resolves_schema_refs(self) -> None:
        schema_pid = uuid.uuid4()
        agent_pid = uuid.uuid4()
        schema_pin = _make_schema_pin(schema_pid)
        agent_pin = _make_agent_pin(agent_pid, input_schema="schema", output_schema="schema")
        bundle = _build_bundle_from_pins([schema_pin, agent_pin])
        agent = bundle["agents"][0]
        assert agent["input_schema_id"] == str(schema_pid)
        assert agent["output_schema_id"] == str(schema_pid)
        assert agent["prompt_template"] == "do the thing"
        assert bundle["pipeline"]["graph_nodes_json"][0]["agent_id"] == str(agent_pid)

    def test_pipeline_template_pin(self) -> None:
        pid = uuid.uuid4()
        pin = _make_pipeline_template_pin(pid)
        bundle = _build_bundle_from_pins([pin])
        assert len(bundle["agents"]) == 1
        assert bundle["agents"][0]["name"] == "Tpl Agent"
        node = bundle["pipeline"]["graph_nodes_json"][0]
        assert node["agent_id"] == bundle["agents"][0]["id"]
        assert node["position"] == {"x": 1, "y": 2}
        assert bundle["edges"][0]["hitl_review_config"] == {"k": "v"}

    def test_pipeline_template_pin_edge_without_hitl_review_config(self) -> None:
        """An edge carrying no gate config must be cloned without the key.

        The clone only copies ``hitl_review_config`` when it is truthy, so the
        gate-less edge keeps its existing shape (no ``null`` injected).
        """
        pid = uuid.uuid4()
        pin = _prim(
            pid,
            primitive_type="pipeline_template",
            name="Tpl",
            slug="tpl",
            content_json={
                "agents": [],
                "graph_nodes": [
                    {"id": "n0", "node_type": "agent", "position": {"x": 0, "y": 0}},
                    {"id": "n1", "node_type": "agent", "position": {"x": 1, "y": 0}},
                ],
                "edges": [{"source_node_id": "n0", "target_node_id": "n1", "edge_type": "normal"}],
            },
        )
        bundle = _build_bundle_from_pins([pin])
        assert len(bundle["edges"]) == 1
        assert "hitl_review_config" not in bundle["edges"][0]

    def test_workflow_pin_merges_bundle(self) -> None:
        pid = uuid.uuid4()
        pin = _make_workflow_pin(pid)
        bundle = _build_bundle_from_pins([pin])
        assert len(bundle["agents"]) == 1
        assert len(bundle["schemas"]) == 1
        assert len(bundle["pipeline"]["graph_nodes_json"]) == 1
        assert len(bundle["edges"]) == 1

    def test_unknown_pin_type_raises(self) -> None:
        pin = _prim(uuid.uuid4(), primitive_type="composite", name="X", slug="x")
        with pytest.raises(CollectionInstallError, match="unsupported primitive"):
            _build_bundle_from_pins([pin])

    def test_workflow_pin_propagates_redaction_record(self) -> None:
        """FAR-1181: the embedded workflow bundle's redaction record survives.

        The v1 export STRIPS node credentials and records what it removed. A
        workflow pin that was exported → imported → shipped into a collection
        carries that record inside its embedded bundle; the synthetic bundle
        must carry it too, or ``materialize_import`` has nothing to warn from.
        """
        bundle = _build_bundle_from_pins([_workflow_pin_with_record(list(_REDACTED_RECORD))])
        paths = [entry["path"] for entry in bundle["redacted_credentials"]]
        assert paths == ["GITHUB_TOKEN", "nested.password"]

    def test_workflow_pin_without_record_carries_none(self) -> None:
        """A bundle with nothing stripped must not fabricate a record."""
        for redacted in (None, []):
            bundle = _build_bundle_from_pins([_workflow_pin_with_record(redacted)])
            assert not bundle["redacted_credentials"]


class TestAppendAgentPin:
    def test_builds_entry_and_node(self) -> None:
        agents: list[dict[str, Any]] = []
        graph_nodes: list[dict[str, Any]] = []
        schema_ids: dict[str, str] = {"schema": str(uuid.uuid4())}
        pin = _make_agent_pin(uuid.uuid4(), input_schema="schema")
        _append_agent_pin(pin, agents, graph_nodes, schema_ids)
        assert agents[0]["input_schema_id"] == schema_ids["schema"]
        assert graph_nodes[0]["node_type"] == "agent"


class TestAppendPipelineTemplatePin:
    def test_builds_entries_nodes_edges(self) -> None:
        agents: list[dict[str, Any]] = []
        graph_nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        schema_ids: dict[str, str] = {"ctx": str(uuid.uuid4()), "out": str(uuid.uuid4())}
        pin = _make_pipeline_template_pin(uuid.uuid4())
        _append_pipeline_template_pin(pin, pin.content_json, agents, graph_nodes, edges, schema_ids)
        assert agents[0]["input_schema_id"] == schema_ids["ctx"]
        assert agents[0]["output_schema_id"] == schema_ids["out"]
        assert graph_nodes[0]["agent_id"] == agents[0]["id"]
        assert edges[0]["hitl_review_config"] == {"k": "v"}

    def test_template_node_output_schema_remapped(self) -> None:
        """A template node's output_schema_id is remapped to the installed schema id."""
        agents: list[dict[str, Any]] = []
        graph_nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        schema_ids: dict[str, str] = {"out": str(uuid.uuid4())}
        pin = _prim(
            uuid.uuid4(),
            primitive_type="pipeline_template",
            name="Tpl",
            slug="tpl",
            content_json={
                "agents": [],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "output_schema_id": "out"}],
                "edges": [],
            },
        )
        _append_pipeline_template_pin(pin, pin.content_json, agents, graph_nodes, edges, schema_ids)
        assert graph_nodes[0]["output_schema_id"] == schema_ids["out"]


# ---------------------------------------------------------------------------
# install_collection error + success paths (covers install.py body)
# ---------------------------------------------------------------------------


def _mock_session(
    collection: LibraryPrimitive,
    *,
    tuple_row: Any = None,
    pk_row: Any = None,
) -> MagicMock:
    """Contract-correct session mock for the install_collection flow.

    ``get`` dispatches on the model class: the Organisation lookup in
    _persist_collection_row finds the sentinel, the LibraryPrimitive lookups
    (collection resolution + PK guard) find ``collection`` / ``pk_row``.
    ``execute`` serves the library_primitives tuple lookup in
    _persist_collection_row from ``tuple_row``. The slug-lineage existing-install
    lookup returns no rows (a fresh install); a test that needs an existing
    install patches ``_find_live_install_for_slug`` directly.
    """
    session = MagicMock(name="session")
    no_autoflush = MagicMock()
    no_autoflush.__enter__ = MagicMock(return_value=None)
    no_autoflush.__exit__ = MagicMock(return_value=False)
    session.no_autoflush = no_autoflush
    session.add = MagicMock()
    session.flush = AsyncMock()

    async def _get(model: Any, key: Any) -> Any:
        if model.__name__ == "Organisation":
            return MagicMock(name="sentinel-org")
        if model.__name__ == "LibraryPrimitive":
            return collection if pk_row is None else pk_row
        return None

    session.get = AsyncMock(side_effect=_get)

    async def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=tuple_row)
        return result

    session.execute = AsyncMock(side_effect=_execute)
    return session


def _collection(
    *,
    status: str = "published",
    primitive_type: str = "library_collection",
    manifest_pins: list[dict[str, Any]] | None = None,
    source: str = "local",
) -> LibraryPrimitive:
    return _prim(
        uuid.uuid4(),
        primitive_type=primitive_type,
        name="My Collection",
        slug="my-collection",
        status=status,
        source=source,
        version="1.0",
        manifest_pins=manifest_pins or [],
    )


class TestInstallCollectionPaths:
    async def test_collection_not_found(self) -> None:
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        with (
            patch.object(install_mod, "get_primitive", new=AsyncMock(return_value=None)),
            pytest.raises(CollectionInstallError, match="not found"),
        ):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_not_a_collection(self) -> None:
        session = _mock_session(collection=_collection(primitive_type="workflow"))
        with pytest.raises(CollectionInstallError, match="not a collection"):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_not_published(self) -> None:
        session = _mock_session(collection=_collection(status="draft"))
        with pytest.raises(CollectionNotPublishedError):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_pin_missing_slug(self) -> None:
        session = _mock_session(collection=_collection(manifest_pins=[{"slug": "", "version": "1.0"}]))
        with pytest.raises(PinResolutionError, match="missing slug or version"):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_no_pins(self) -> None:
        session = _mock_session(collection=_collection(manifest_pins=[]))
        with pytest.raises(CollectionInstallError, match="no manifest pins"):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

    async def test_already_installed(self) -> None:
        # FAR-2883: a repeat of the SAME version is idempotent, not an error.
        existing = MagicMock()
        existing.collection_version = "1.0"
        coll = _collection(manifest_pins=[{"slug": "my-schema", "version": "1.0"}])
        session = _mock_session(collection=coll)
        pin = _prim(uuid.uuid4(), primitive_type="schema", slug="my-schema", version="1.0")
        with (
            patch.object(install_mod, "_resolve_pin", new=AsyncMock(return_value=pin)),
            # Idempotency is keyed on the slug lineage, so the lookup returns
            # the live install of the same slug/version.
            patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=existing)),
        ):
            result = await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())
        assert result.already_installed is True
        assert result.install is existing

    async def test_success_with_mixed_pins(self) -> None:
        schema_pid = uuid.uuid4()
        agent_pid = uuid.uuid4()
        tpl_pid = uuid.uuid4()
        coll = _collection(
            manifest_pins=[
                {"slug": "my-schema", "version": "1.0"},
                {"slug": "my-agent", "version": "1.0"},
                {"slug": "my-tpl", "version": "1.0"},
            ]
        )
        session = _mock_session(collection=coll)

        async def _resolve(s: Any, org: Any, slug: str, version: str) -> LibraryPrimitive:
            if slug == "my-schema":
                return _make_schema_pin(schema_pid, fields=[{"name": "x", "type": "string"}])
            if slug == "my-agent":
                return _make_agent_pin(agent_pid, input_schema="my-schema")
            return _make_pipeline_template_pin(tpl_pid)

        with (
            patch.object(install_mod, "_resolve_pin", new=AsyncMock(side_effect=_resolve)),
            patch.object(install_mod, "set_rls_org", new=AsyncMock()),
            patch.object(
                install_mod,
                "materialize_import",
                new=AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())}),
            ),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
        ):
            result = await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

        assert result.already_installed is False
        install = result.install
        assert install.status == "installed"
        assert install.organisation_id == _ORG_ID
        assert install.collection_id == coll.id
        manifest = install.resolved_manifest
        assert isinstance(manifest, dict)
        assert not manifest["warnings"]
        assert "schemas" in manifest


# ---------------------------------------------------------------------------
# FAR-1181: a collection install must re-surface the export's credential
# redaction record as a warning (the stripped nodes arrive with no value to
# restore, so the warning naming them is the ONLY actionable signal).
# ---------------------------------------------------------------------------


class _AsyncNoopContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


async def _install_workflow_collection(pin: LibraryPrimitive) -> Any:
    """Run ``install_collection`` end-to-end with the REAL ``materialize_import``.

    Only the DB edges are faked: the pin resolution, the synthetic bundle build,
    and the whole import engine (including the warning mechanism) run for real,
    so the assertion below observes what an operator would actually get back.
    """
    coll = _collection(manifest_pins=[{"slug": pin.slug, "version": pin.version}])
    session = _mock_session(collection=coll)
    session.begin_nested = MagicMock(return_value=_AsyncNoopContext())

    with (
        patch.object(install_mod, "_resolve_pin", new=AsyncMock(return_value=pin)),
        patch.object(install_mod, "set_rls_org", new=AsyncMock()),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
        # The import engine's only DB reads/writes: names lookups + creates.
        patch.object(wix, "get_existing_agent_names", new=AsyncMock(return_value=set())),
        patch.object(wix, "get_existing_pipeline_names", new=AsyncMock(return_value=set())),
        patch.object(wix, "create_pipeline", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))),
        patch.object(wix, "create_library_primitive", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))),
    ):
        return (await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())).install


class TestInstallCollectionRedactionWarning:
    async def test_install_warns_naming_stripped_keys(self) -> None:
        """A stripped bundle shipped in a collection still warns on install."""
        install = await _install_workflow_collection(_workflow_pin_with_record(list(_REDACTED_RECORD)))
        warnings_text = " | ".join(install.resolved_manifest["warnings"])
        assert "GITHUB_TOKEN" in warnings_text
        assert "nested.password" in warnings_text
        assert "re-provision" in warnings_text

    @pytest.mark.parametrize("redacted", [None, []], ids=["absent-record", "empty-record"])
    async def test_install_without_stripped_credentials_is_silent(self, redacted: list[dict[str, Any]] | None) -> None:
        """Nothing stripped → no warning (the record, not the install, drives it)."""
        install = await _install_workflow_collection(_workflow_pin_with_record(redacted))
        warnings_text = " | ".join(install.resolved_manifest["warnings"])
        assert "re-provision" not in warnings_text


# ---------------------------------------------------------------------------
# FAR-2887: template materialisation must carry the live graph contract
# ---------------------------------------------------------------------------


def _node_by_type(nodes: list[dict[str, Any]], node_type: str) -> dict[str, Any]:
    matches = [node for node in nodes if node.get("node_type") == node_type]
    assert len(matches) == 1, f"expected one {node_type} node, got {len(matches)}"
    return matches[0]


def _live_field_template() -> LibraryPrimitive:
    """A pipeline template carrying every live graph feature under test."""
    content: dict[str, Any] = {
        "agents": [],
        "graph_nodes": [
            {
                "id": "connector",
                "node_type": "connector",
                "label": "GitHub",
                "position": {"x": 0, "y": 0},
                "connector_binding": {
                    "connector_type_id": "github",
                    "instance_id": "inst-1",
                    "operation": "query",
                    "resource": "issues",
                },
            },
            {
                "id": "router",
                "node_type": "router",
                "label": "Route",
                "position": {"x": 100, "y": 0},
                "router_config": {"mode": "classifier", "rules": [{"guard": "ok == `true`", "target": "hitl"}]},
            },
            {
                "id": "hitl",
                "node_type": "hitl",
                "label": "Approve",
                "position": {"x": 200, "y": 0},
                "hitl_config": {"mode": "manual", "human_only": True, "label": "Approve"},
            },
            {
                "id": "sandbox",
                "node_type": "sandbox_agent",
                "label": "Code",
                "position": {"x": 300, "y": 0},
                "template_id": "opencode",
                "agent_commands": ["echo hi"],
                "agent_prompt": "Do the work",
                "env_vars": {"FOO": "bar"},
                "read_only": True,
                "timeout_seconds": 120,
                "wallclock_budget_seconds": 300,
                "model_class": "builder",
            },
        ],
        "edges": [
            {
                "source_node_id": "connector",
                "target_node_id": "router",
                "edge_type": "conditional",
                "condition_expression": "status == 'ok'",
            },
            {"source_node_id": "router", "target_node_id": "hitl", "edge_type": "normal"},
            {
                "source_node_id": "hitl",
                "target_node_id": "sandbox",
                "edge_type": "normal",
                "hitl_review_config": {"label": "Approve", "human_only": True},
                # A compensation target names another TEMPLATE node ("router");
                # materialisation must remap it like the edge endpoints.
                "on_failure_target": "router",
            },
            {
                "source_node_id": "sandbox",
                "target_node_id": "hitl",
                "edge_type": "loop",
                "max_iterations": 4,
                "default_target": "router",
            },
        ],
    }
    return _prim(uuid.uuid4(), primitive_type="pipeline_template", name="Live Fields", slug="live-fields", version="1.0", content_json=content)


async def _install_live_field_template(pin: LibraryPrimitive, *, connector_instance_id: uuid.UUID | None = None) -> tuple[Any, list[Any], Any, uuid.UUID]:
    """Install ``pin`` through the REAL materialize_import engine.

    Only the DB edges are faked: pin resolution, the connector-type resolution
    (the resolver seam is stubbed at its ``resolve_connector_type`` boundary, so
    the install still drives the real resolve-and-rewrite path), the bundle build
    and the whole import engine run for real, so the assertions observe the
    persisted graph an operator would actually get back.

    Returns the created pipeline, its persisted edges, the install row and the
    local connector instance id the binding resolved to.
    """
    instance_id = connector_instance_id or uuid.uuid4()
    coll = _collection(manifest_pins=[{"slug": pin.slug, "version": pin.version}])
    session = _mock_session(collection=coll)
    session.begin_nested = MagicMock(return_value=_AsyncNoopContext())
    created = MagicMock()
    created.id = uuid.uuid4()
    created.owner_team_id = None
    created.organisation_id = _ORG_ID
    created.name = pin.name

    with (
        patch.object(install_mod, "_resolve_pin", new=AsyncMock(return_value=pin)),
        patch.object(install_mod, "set_rls_org", new=AsyncMock()),
        patch.object(
            install_mod,
            "resolve_connector_type",
            new=AsyncMock(return_value={"instance_id": str(instance_id), "instance_name": "GitHub", "warning": None}),
        ),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
        patch.object(wix, "get_existing_agent_names", new=AsyncMock(return_value=set())),
        patch.object(wix, "get_existing_pipeline_names", new=AsyncMock(return_value=set())),
        patch.object(wix, "create_pipeline", new=AsyncMock(return_value=created)),
        patch.object(wix, "create_library_primitive", new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))),
    ):
        install = (await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())).install

    edges = [call.args[0] for call in session.add.call_args_list if call.args and isinstance(call.args[0], PipelineEdge)]
    return created, edges, install, instance_id


# A template binds agents by position and its node ids/schema ids are
# instance-scoped, so the materialisers synthesise those three rather than
# copying them. Every other live node field must be carried via
# ``TEMPLATE_GRAPH_NODE_FIELDS``.
_TEMPLATE_SYNTHESISED_NODE_FIELDS = frozenset({"id", "agent_id", "output_schema_id"})


class TestTemplateGraphFieldCoverage:
    """A new live graph field must be deliberately handled by template install."""

    def test_every_live_graph_node_field_is_accounted_for(self) -> None:
        live = frozenset(PipelineGraphNode.model_fields)
        missing = live - (TEMPLATE_GRAPH_NODE_FIELDS | _TEMPLATE_SYNTHESISED_NODE_FIELDS)
        assert not missing, f"live graph node field(s) not handled by library template materialisation: {sorted(missing)} — add each to TEMPLATE_GRAPH_NODE_FIELDS in farna.core.library_service.install"

    def test_every_live_graph_edge_field_is_carried(self) -> None:
        live = frozenset(PipelineGraphEdge.model_fields)
        handled = TEMPLATE_GRAPH_EDGE_FIELDS | {"id", "source_node_id", "target_node_id"}
        missing = live - handled
        assert not missing, f"live graph edge field(s) not carried by template materialisation: {sorted(missing)}"
        assert {"retry", "on_failure_target", "max_iterations", "default_target"} <= TEMPLATE_GRAPH_EDGE_FIELDS

    def test_synthesised_fields_are_not_also_copied(self) -> None:
        assert not (TEMPLATE_GRAPH_NODE_FIELDS & _TEMPLATE_SYNTHESISED_NODE_FIELDS)

    def test_policy_gate_is_carried_so_the_engine_strips_it(self) -> None:
        # FAR-1666: the import engine owns the strip + warning/audit; template
        # install must not drop the declaration before the engine sees it.
        assert "policy_gate" in TEMPLATE_GRAPH_NODE_FIELDS


class TestTemplateNodeReferenceRemap:
    """Router/HITL node-id references survive node-id regeneration."""

    def test_remaps_every_node_reference_and_leaves_unknown_values(self) -> None:
        node: dict[str, Any] = {
            "id": "router",
            "router_config": {
                "mode": "classifier",
                "rules": [
                    {"guard": "ok == `true`", "target": "hitl"},
                    {"guard": "ok == `false`", "target_port": "sandbox"},
                    {"default": True, "target": "done"},
                    {"guard": "keep", "target": "not-a-template-node"},
                    "not-a-rule-dict",
                ],
            },
            "hitl_config": {
                "mode": "manual",
                "reject_target": "sandbox",
                "correction_target": "hitl",
            },
        }
        node_id_map = {"router": "r-uuid", "hitl": "h-uuid", "sandbox": "s-uuid", "done": "d-uuid"}

        remap_template_node_references(node, node_id_map)

        rules = node["router_config"]["rules"]
        assert rules[0]["target"] == "h-uuid"
        assert rules[1]["target_port"] == "s-uuid"
        assert rules[2]["target"] == "d-uuid"
        # A value that is not a known template node id is left untouched.
        assert rules[3]["target"] == "not-a-template-node"
        # A non-dict rule is skipped rather than guessed at.
        assert rules[4] == "not-a-rule-dict"
        assert node["hitl_config"]["reject_target"] == "s-uuid"
        assert node["hitl_config"]["correction_target"] == "h-uuid"

    def test_ignores_non_dict_configs_and_absent_targets(self) -> None:
        node: dict[str, Any] = {"id": "x", "router_config": "not-a-dict", "hitl_config": ["nope"]}
        remap_template_node_references(node, {"x": "y"})
        assert node["router_config"] == "not-a-dict"
        assert node["hitl_config"] == ["nope"]

        # A dict config with no rules list and a HITL config with no targets
        # are valid shapes that must pass through untouched.
        no_targets: dict[str, Any] = {"id": "y", "router_config": {"mode": "classifier"}, "hitl_config": {"mode": "manual"}}
        remap_template_node_references(no_targets, {"x": "y"})
        assert no_targets["router_config"] == {"mode": "classifier"}
        assert no_targets["hitl_config"] == {"mode": "manual"}

    def test_router_rules_must_be_a_list_to_be_remapped(self) -> None:
        # The extracted router-rule helper only walks a ``rules`` LIST; a
        # mapping (or any other malformed shape) is passed through untouched
        # rather than guessed at.
        node: dict[str, Any] = {
            "id": "router",
            "router_config": {"mode": "classifier", "rules": {"target": "hitl"}},
        }
        remap_template_node_references(node, {"hitl": "h-uuid"})
        assert node["router_config"]["rules"] == {"target": "hitl"}


class TestTemplateGraphFieldPreservation:
    async def test_seeded_template_materialisation_preserves_live_graph_fields(self) -> None:
        created, edges, _install, instance_id = await _install_live_field_template(_live_field_template())
        nodes: list[dict[str, Any]] = created.graph_nodes_json

        connector = _node_by_type(nodes, "connector")
        # The template's portable binding is rewritten to the LIVE shape: the
        # type name plus THIS org's instance id, never the export-time id.
        assert connector["connector_binding"]["type"] == "github"
        assert connector["connector_binding"]["instance_id"] == str(instance_id)
        assert "connector_type_id" not in connector["connector_binding"]
        assert connector["connector_binding"]["operation"] == "query"
        assert connector["connector_binding"]["resource"] == "issues"

        router = _node_by_type(nodes, "router")
        hitl = _node_by_type(nodes, "hitl")
        # Router rule targets are node-id references. Materialisation regenerates
        # every node id, so the target must be remapped onto the materialised
        # HITL node, never left dangling at the template's pre-remap id.
        assert router["router_config"]["rules"][0]["target"] == hitl["id"]
        assert hitl["hitl_config"]["human_only"] is True

        sandbox = _node_by_type(nodes, "sandbox_agent")
        assert sandbox["template_id"] == "opencode"
        assert sandbox["agent_commands"] == ["echo hi"]
        assert sandbox["agent_prompt"] == "Do the work"
        assert sandbox["env_vars"] == {"FOO": "bar"}
        assert sandbox["read_only"] is True
        assert sandbox["timeout_seconds"] == 120
        assert sandbox["wallclock_budget_seconds"] == 300
        assert sandbox["model_class"] == "builder"

        # The proof the resulting graph is USABLE, not merely equal to the
        # template: every materialised node validates against the live graph
        # write model, and every persisted edge against the live edge model.
        for node in nodes:
            PipelineGraphNode.model_validate(node)

        conditional = next(edge for edge in edges if edge.edge_type == "conditional")
        assert conditional.condition_expression == "status == 'ok'"
        gated = next(edge for edge in edges if edge.hitl_review_config)
        assert gated.hitl_review_config == {"label": "Approve", "human_only": True}
        # The compensation target is a NODE reference: it must point at the
        # materialised router node, never the template's pre-remap "router" id.
        assert gated.on_failure_target == router["id"]
        assert gated.on_failure_target != "router"
        loop_edge = next(edge for edge in edges if edge.edge_type == "loop")
        assert loop_edge.max_iterations == 4
        assert loop_edge.default_target == router["id"]
        assert loop_edge.default_target != "router"

    async def test_declared_policy_gate_is_stripped_with_a_warning(self) -> None:
        pin = _live_field_template()
        pin.content_json["graph_nodes"][0]["policy_gate"] = {"check_id": str(uuid.uuid4()), "action": "block"}
        created, _edges, install, _instance_id = await _install_live_field_template(pin)

        assert all("policy_gate" not in node for node in created.graph_nodes_json)
        assert "policy_gate" in " ".join(install.resolved_manifest["warnings"])

    async def test_unresolvable_connector_type_refuses_the_install(self) -> None:
        """No ACTIVE local instance of the type refuses the install, loudly."""
        coll = _collection(manifest_pins=[{"slug": "live-fields", "version": "1.0"}])
        session = _mock_session(collection=coll)
        with (
            patch.object(install_mod, "_resolve_pin", new=AsyncMock(return_value=_live_field_template())),
            patch.object(
                install_mod,
                "resolve_connector_type",
                new=AsyncMock(return_value={"instance_id": None, "instance_name": None, "warning": "missing"}),
            ),
            patch.object(install_mod, "materialize_import", new=AsyncMock()) as materialise,
            pytest.raises(CollectionInstallError, match="no active connector instance") as excinfo,
        ):
            await install_collection(session, _ORG_ID, _USER_ID, uuid.uuid4())

        # The message names the connector type AND the node, so the 422 is
        # actionable, and nothing was materialised with the bad binding.
        assert "github" in str(excinfo.value)
        assert "GitHub" in str(excinfo.value)
        materialise.assert_not_awaited()


def _trigger_template_pin() -> LibraryPrimitive:
    """A pipeline template whose content declares a cron trigger."""
    pin = _live_field_template()
    pin.content_json["triggers"] = [{"trigger_type": "cron", "cron_expression": "0 * * * *"}]
    return pin


class TestBundleTriggerCollection:
    """FAR-2931: a bundle's triggers are COLLECTED for installation, not refused."""

    def test_template_declaring_triggers_is_collected(self) -> None:
        pin = _live_field_template()
        pin.content_json["triggers"] = [{"name": "Hourly", "trigger_type": "cron", "cron_expression": "0 * * * *"}]
        bundle = _build_bundle_from_pins([pin])
        assert bundle["triggers"] == [{"name": "Hourly", "trigger_type": "cron", "cron_expression": "0 * * * *"}]

    def test_empty_trigger_list_yields_no_declarations(self) -> None:
        pin = _live_field_template()
        pin.content_json["triggers"] = []
        bundle = _build_bundle_from_pins([pin])
        assert not bundle["triggers"]
        assert bundle["pipeline"]["graph_nodes_json"]

    def test_template_declares_triggers_helper(self) -> None:
        assert template_declares_triggers({"triggers": [{"trigger_type": "cron"}]})
        assert template_declares_triggers({"triggers": {"trigger_type": "cron"}})
        assert not template_declares_triggers({"triggers": []})
        assert not template_declares_triggers({})

    def test_template_declares_triggers_sees_a_nested_bundle(self) -> None:
        """A workflow export bundle nests its triggers; the collector must see them."""
        assert template_declares_triggers({"bundle": {"triggers": [{"trigger_type": "cron"}]}})
        assert template_declares_triggers({"bundle": {"pipeline": {"triggers": [{"trigger_type": "cron"}]}}})
        assert not template_declares_triggers({"bundle": {"pipeline": {"triggers": []}}})
        assert not template_declares_triggers({"bundle": {"agents": []}})

    def test_malformed_trigger_declaration_is_refused(self) -> None:
        """A truthy non-list ``triggers`` value refuses rather than being ignored."""
        with pytest.raises(CollectionInstallError, match="malformed shape"):
            install_mod.collect_trigger_declarations({"triggers": {"trigger_type": "cron"}}, owner="X")

    def test_workflow_bundle_triggers_are_collected(self) -> None:
        """A ``workflow`` whose content is a bundle carries its triggers into the bundle."""
        workflow = _prim(
            uuid.uuid4(),
            primitive_type="workflow",
            name="Bundled WF",
            slug="bundled-wf",
            content_json={
                "bundle": {
                    "pipeline": {"graph_nodes_json": [{"id": "n0", "node_type": "agent"}]},
                    "triggers": [{"name": "Nightly", "trigger_type": "cron", "cron_expression": "0 2 * * *", "active": False}],
                }
            },
        )
        bundle = _build_bundle_from_pins([workflow])
        assert bundle["triggers"] == [{"name": "Nightly", "trigger_type": "cron", "cron_expression": "0 2 * * *", "active": False}]


# ---------------------------------------------------------------------------
# FAR-2887: template connector bindings must be resolved to a LOCAL instance
# ---------------------------------------------------------------------------


class TestTemplateNodeOutputSchemaId:
    def test_mapped_output_schema_slug_becomes_the_local_id(self) -> None:
        node = {"id": "n", "node_type": "manual", "output_schema_id": "my-schema"}
        entry = _template_node_entry(node, {"n": "n-local"}, [], {"my-schema": "local-schema-id"})
        assert entry["output_schema_id"] == "local-schema-id"

    def test_unmapped_output_schema_id_is_omitted(self) -> None:
        """A raw slug/UUID the install did not materialise is dropped, not copied."""
        node = {"id": "n", "node_type": "manual", "output_schema_id": "unresolved-slug"}
        entry = _template_node_entry(node, {"n": "n-local"}, [], {"my-schema": "local-schema-id"})
        assert "output_schema_id" not in entry


class TestConnectorBindingResolution:
    def test_type_id_prefers_portable_then_live_key(self) -> None:
        assert connector_binding_type_id({"connector_type_id": "github", "type": "gitlab"}) == "github"
        assert connector_binding_type_id({"type": "github"}) == "github"
        assert connector_binding_type_id({"instance_id": "x"}) is None

    def test_apply_rewrites_to_the_live_shape_and_preserves_inputs(self) -> None:
        node = {
            "id": "c",
            "node_type": "connector",
            "connector_binding": {
                "connector_type_id": "github",
                "instance_id": "export-inst",
                "operation": "dispatch",
                "dispatch_action": "trigger_run",
                "resource": "workflow",
                "filters": {"a": 1},
                "data": {"b": 2},
            },
        }
        apply_resolved_connector_bindings([node], {"github": "local-instance"})
        binding = node["connector_binding"]
        assert binding["type"] == "github"
        assert binding["instance_id"] == "local-instance"
        assert "connector_type_id" not in binding
        assert binding["operation"] == "dispatch"
        assert binding["dispatch_action"] == "trigger_run"
        assert binding["resource"] == "workflow"
        assert binding["filters"] == {"a": 1}
        assert binding["data"] == {"b": 2}

    def test_apply_leaves_a_non_binding_node_untouched(self) -> None:
        node = {"id": "a", "node_type": "agent"}
        apply_resolved_connector_bindings([node], {"github": "local-instance"})
        assert node == {"id": "a", "node_type": "agent"}

    async def test_resolver_queries_the_org_and_returns_the_instance_ids(self) -> None:
        session = MagicMock()
        nodes = [{"id": "c", "node_type": "connector", "connector_binding": {"connector_type_id": "github", "instance_id": "remote"}}]
        with patch.object(
            install_mod,
            "resolve_connector_type",
            new=AsyncMock(return_value={"instance_id": "local-instance", "instance_name": "GH", "warning": None}),
        ) as resolver:
            resolved = await resolve_connector_types_for_nodes(session, _ORG_ID, nodes, item_name="T")

        resolver.assert_awaited_once_with(session, _ORG_ID, "github", prefer_org_visibility=True)
        assert resolved == {"github": "local-instance"}

    async def test_resolver_refuses_a_binding_with_no_type(self) -> None:
        session = MagicMock()
        nodes = [{"id": "c", "label": "Mystery", "node_type": "connector", "connector_binding": {"instance_id": "remote"}}]
        with pytest.raises(ConnectorBindingUnresolvedError, match="no connector type") as excinfo:
            await resolve_connector_types_for_nodes(session, _ORG_ID, nodes, item_name="T")
        assert "Mystery" in str(excinfo.value)


class TestAgentVersionLibraryBundleEntries:
    def test_agent_bundle_entry_includes_version_snippets_and_files(self) -> None:
        pid = uuid.uuid4()
        schema_id = str(uuid.uuid4())
        pin = _prim(
            pid,
            primitive_type="agent",
            name="Versioned",
            slug="versioned",
            source="registry",
            content_json={
                "input_schema": "in",
                "output_schema": "out",
                "input_schema_version": "2.0",
                "output_schema_version": "3.0",
                "prompt_template": "pt",
                "kind": "harness",
                "agent_version": 2,
                "agent_version_source": "library",
                "agent_version_status": "draft",
                "harness": "opencodev1",
                "model_class": "builder",
                "agent_commands": ["opencode run"],
                "schema_profile": "verbatim",
                "required_environment_capabilities": ["harness:opencodev1"],
                "permissions_json": {"read": "allow"},
                "snippet_refs": [{"slug": "role", "version": 1, "mode": "include", "target_key": "role", "ordinal": 0}],
                "snippets": [{"slug": "role", "kind": "role", "version": 1, "body": "b\n", "config_json": {}}],
                "files": [{"path": "skill/x/SKILL.md", "mode": "include", "content": "---\n---\n"}],
                "mcp_servers": [{"mcp_server_name": "m", "mode": "include"}],
                "secret_refs": [{"env_var": "API_KEY", "mode": "include", "secret_key": "secretref://API_KEY"}],
            },
        )
        entry = install_mod._agent_bundle_entry(pin, {"in": schema_id, "out": schema_id})
        assert entry["kind"] == "harness"
        assert entry["agent_version"] == 2
        assert entry["agent_version_source"] == "library"
        assert entry["agent_version_status"] == "draft"
        assert entry["harness"] == "opencodev1"
        assert entry["model_class"] == "builder"
        assert entry["agent_commands"] == ["opencode run"]
        assert entry["schema_profile"] == "verbatim"
        assert entry["required_environment_capabilities"] == ["harness:opencodev1"]
        assert entry["permissions_json"] == {"read": "allow"}
        assert entry["snippets"][0]["slug"] == "role"
        assert entry["files"][0]["path"] == "skill/x/SKILL.md"
        assert entry["mcp_servers"][0]["mcp_server_name"] == "m"
        assert entry["secret_refs"][0]["secret_key"] == "secretref://API_KEY"
        assert entry["input_schema_id"] == schema_id
        assert entry["output_schema_id"] == schema_id
        assert entry["input_schema_version"] == "2.0"
        assert entry["output_schema_version"] == "3.0"

    def test_agent_bundle_entry_rejects_invalid_agent_version(self) -> None:
        pin = _prim(
            uuid.uuid4(),
            primitive_type="agent",
            name="Bad",
            slug="bad",
            content_json={"agent_version": "one"},
        )
        with pytest.raises(CollectionInstallError, match="invalid agent_version"):
            install_mod._agent_bundle_entry(pin, {})

    def test_template_agent_entry_preserves_version_fields(self) -> None:
        pid = uuid.uuid4()
        pin = _prim(
            pid,
            primitive_type="pipeline_template",
            name="Tpl",
            slug="tpl",
            content_json={
                "agents": [
                    {
                        "name": "Harness Template Agent",
                        "prompt_template": "pt",
                        "kind": "harness",
                        "agent_version": 1,
                        "agent_version_source": "library",
                        "agent_version_status": "draft",
                        "harness": "opencodev1",
                        "model_class": "builder",
                        "agent_commands": ["opencode run"],
                        "schema_profile": "verbatim",
                        "required_environment_capabilities": ["harness:opencodev1"],
                        "permissions_json": {"read": "allow"},
                        "snippet_refs": [{"slug": "role", "version": 1, "mode": "include", "target_key": "role", "ordinal": 0}],
                        "snippets": [{"slug": "role", "kind": "role", "version": 1, "body": "b\n", "config_json": {}}],
                        "files": [{"path": "skill/x/SKILL.md", "mode": "include", "content": "x"}],
                        "mcp_servers": [],
                        "secret_refs": [],
                        "slug": "harness-template-agent",
                    }
                ],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
                "edges": [],
            },
        )
        bundle = install_mod._build_bundle_from_pins([pin])
        entry = bundle["agents"][0]
        assert entry["kind"] == "harness"
        assert entry["agent_version"] == 1
        assert entry["agent_version_status"] == "draft"
        assert entry["harness"] == "opencodev1"
        assert entry["model_class"] == "builder"
        assert entry["agent_commands"] == ["opencode run"]
        assert entry["schema_profile"] == "verbatim"
        assert entry["required_environment_capabilities"] == ["harness:opencodev1"]
        assert entry["permissions_json"] == {"read": "allow"}
        assert entry["snippet_refs"][0]["slug"] == "role"
        assert entry["snippets"][0]["slug"] == "role"
        assert entry["files"][0]["path"] == "skill/x/SKILL.md"
        assert entry["slug"] == "harness-template-agent"


class TestTemplateAgentInvalidVersionLabel:
    def test_template_agent_invalid_version_raises_collection_error_not_attribute_error(self) -> None:
        pid = uuid.uuid4()
        pin = _prim(
            pid,
            primitive_type="pipeline_template",
            name="Tpl",
            slug="tpl",
            content_json={
                "agents": [{"name": "Bad Template Agent", "prompt_template": "pt", "agent_version": "one"}],
                "graph_nodes": [{"id": "n0", "node_type": "agent", "agent_index": 0}],
                "edges": [],
            },
        )
        with pytest.raises(CollectionInstallError, match="invalid agent_version") as excinfo:
            install_mod._build_bundle_from_pins([pin])
        assert "Bad Template Agent" in str(excinfo.value)
        assert "Tpl" not in str(excinfo.value)
        for bad_version in (True, False, 0, -1):
            bad_pin = _prim(
                uuid.uuid4(),
                primitive_type="agent",
                name="Bad Bool",
                slug="bad-bool",
                content_json={"agent_version": bad_version},
            )
            with pytest.raises(CollectionInstallError, match="invalid agent_version"):
                install_mod._agent_bundle_entry(bad_pin, {})
