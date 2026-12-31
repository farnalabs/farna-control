"""FAR-3519 - snapshot agent version pinning unit contracts."""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.api.routes.composite_templates import _validate_sub_graph_agent_versions
from farna.api.routes.pipelines import (
    PipelineGraphNode,
    PipelineGraphNodePatch,
    SnapshotDetailResponse,
    _build_node_patch_graph,
    _resolve_graph_references,
    _snapshot_to_detail_response,
    _validate_node_agent_version_bindings,
)
from farna.cli.apply.models import ApplyGraphNode
from farna.core.agent_resolution import (
    agent_version_node_compatible,
    load_agent_versions,
    validate_node_agent_version_bindings,
)
from farna.core.environment_profile_pinning import AgentVersionBindingError, EnvironmentProfileBindingError
from farna.core.graph_validator import GraphValidator, ValidationResult
from farna.core.library_service.install import TEMPLATE_GRAPH_NODE_FIELDS, copy_template_node_fields
from farna.core.pipeline_engine.graph_cache import _reject_unknown_graph_fields
from farna.core.workflow_import_export import _strip_unknown_node_fields
from farna.db.crud.pipeline_snapshot import (
    _add_snapshot_agent_pins,
    _apply_agent_fields,
    _build_agent_pin_entries,
    _build_environment_profile_pins,
    _build_prompt_and_backend_pins,
    _build_schema_pins,
    _load_pinned_agent_versions,
    _materialize_agent_fields,
    _SnapshotSource,
    _validate_agent_version_for_node,
)
from farna.db.crud.pipeline_snapshot_versioning import (
    _compute_node_changes,
    _rebuild_graph,
    _strip_snapshot_internal_node_fields,
)
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.snapshot_agent_pin import (
    AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT,
    AGENT_VERSION_AGENT_MISMATCH,
    AGENT_VERSION_CAPABILITY_MISMATCH,
    AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING,
    AGENT_VERSION_HARNESS_UNSUPPORTED,
    AGENT_VERSION_KIND_MISMATCH,
    AGENT_VERSION_MODEL_CLASS_MISMATCH,
    AGENT_VERSION_MODEL_CLASS_MISSING,
    AGENT_VERSION_NOT_FOUND,
    AGENT_VERSION_NOT_PUBLISHED,
    AGENT_VERSION_PIN_MISMATCH,
    AGENT_VERSION_PIN_MISSING,
    NODE_AGENT_VERSION_INVALID,
    RESOLVED_AGENT_VERSION_FIELD,
    SnapshotAgentPin,
    agent_pin_for_node,
    agent_version_required_capabilities,
    build_agent_pins_summary,
    parse_agent_pins,
)

ORG = uuid.uuid4()
NODE_ID = "11111111-1111-4111-8111-111111111111"
VERSION_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
BACKEND_ID = uuid.uuid4()
SCHEMA_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _model_class_registry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    path = tmp_path / "model-management.json"
    path.write_text(
        json.dumps({"classes": {"builder": {"model": "gpt-4o-mini"}, "reviewer": {"model": "gpt-4o-mini"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(
        self,
        *,
        versions: list[Any] | None = None,
        agents: list[Any] | None = None,
        templates: list[Any] | None = None,
    ) -> None:
        self.versions = list(versions or [])
        self.agents = list(agents or [])
        self.templates = list(templates or [])
        self.statements: list[str] = []
        self.added: list[Any] = []

    async def execute(self, statement: Any) -> _Rows:
        sql = str(statement)
        self.statements.append(sql)
        if "composite_templates" in sql:
            return _Rows(self.templates)
        if "agent_versions" in sql:
            return _Rows(self.versions)
        if "FROM agents" in sql:
            return _Rows(self.agents)
        return _Rows([])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _version(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": VERSION_ID,
        "organisation_id": ORG,
        "agent_id": AGENT_ID,
        "version_no": 2,
        "status": "published",
        "kind": "harness",
        "parent_version_id": None,
        "harness": "opencodev1",
        "model_class": "builder",
        "model_backend_id": None,
        "prompt_template": None,
        "agent_commands": ["opencode run"],
        "token_budget": 1200,
        "parameter_schema_id": None,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "schema_profile": "verbatim",
        "required_environment_capabilities": ["harness:opencodev1"],
        "resolved_json": {
            "requiredEnvironmentCapabilities": ["harness:opencodev1"],
            "roleSnippets": [
                {
                    "targetKey": "role-1",
                    "snippetId": "snip-1",
                    "snippetVersionId": "sv-1",
                    "kind": "role",
                    "slug": "reviewer",
                    "bodySha256": "a" * 64,
                    "origin": "version",
                    "versionId": str(VERSION_ID),
                }
            ],
            "guidanceSnippets": [],
            "files": [{"path": "skill/review/SKILL.md", "sha256": "b" * 64, "origin": "version", "versionId": str(VERSION_ID)}],
            "mcpServers": [
                {
                    "mcpServerId": "mcp-1",
                    "toolsHash": "c" * 64,
                    "allowedTools": ["read"],
                    "transport": "stdio",
                    "origin": "version",
                    "versionId": str(VERSION_ID),
                }
            ],
        },
        "resolved_digest": "d" * 64,
        "bundle_text": '{"schemaVersion":1}',
        "bundle_digest": "e" * 64,
        "published_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _node(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": NODE_ID,
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "agent_prompt": "do work",
        "agent_commands": ["opencode run"],
    }
    base.update(overrides)
    return base


def _profile(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "profile",
        "capabilities_json": ["harness:opencodev1", "harness:opencode"],
        "max_node_seconds": 3300,
        "visibility": "org",
        "owner_team_id": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _pipeline(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": ORG,
        "environment_profile_id": None,
        "owner_team_id": None,
        "name": "pipeline",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_agent_version_binding_error_subclasses_environment_binding_error() -> None:
    error = AgentVersionBindingError("boom", error_code=AGENT_VERSION_NOT_FOUND)
    assert isinstance(error, EnvironmentProfileBindingError)
    assert error.error_code == AGENT_VERSION_NOT_FOUND
    assert str(error).startswith(f"{AGENT_VERSION_NOT_FOUND}: ")


def test_node_models_accept_agent_version_id_only_on_compatible_node_types() -> None:
    sandbox = PipelineGraphNode.model_validate(_node(agent_version_id=str(VERSION_ID)))
    assert str(sandbox.agent_version_id) == str(VERSION_ID)
    agent = PipelineGraphNode.model_validate(
        {
            "id": NODE_ID,
            "node_type": "agent",
            "position": {"x": 0, "y": 0},
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(VERSION_ID),
        }
    )
    assert str(agent.agent_version_id) == str(VERSION_ID)
    with pytest.raises(ValueError, match="agent_version_id is only allowed"):
        PipelineGraphNode.model_validate({"id": NODE_ID, "node_type": "manual", "position": {"x": 0, "y": 0}, "label": "m", "agent_version_id": str(VERSION_ID)})
    with pytest.raises(ValueError, match="_resolved_agent_version_id is server-reserved"):
        PipelineGraphNode.model_validate(_node(agent_version_id=str(VERSION_ID), _resolved_agent_version_id=str(VERSION_ID)))

    apply_sandbox = ApplyGraphNode.model_validate({"id": NODE_ID, "node_type": "sandbox_agent", "position": {"x": 0, "y": 0}, "agent_version_id": str(VERSION_ID)})
    assert str(apply_sandbox.agent_version_id) == str(VERSION_ID)
    assert "agent_version_id" in apply_sandbox.api_node_payload()
    with pytest.raises(ValueError, match="agent_version_id is only allowed"):
        ApplyGraphNode.model_validate({"id": NODE_ID, "node_type": "manual", "position": {"x": 0, "y": 0}, "agent_version_id": str(VERSION_ID)})


def test_agent_version_node_compatibility_mapping() -> None:
    assert agent_version_node_compatible("sandbox_agent", "harness")
    assert agent_version_node_compatible("agent", "inline_llm")
    assert not agent_version_node_compatible("agent", "harness")
    assert not agent_version_node_compatible("manual", "inline_llm")
    assert not agent_version_node_compatible(None, "harness")


async def test_load_agent_versions_empty_skips_query() -> None:
    session = _FakeSession(versions=[_version()])
    result = await load_agent_versions(session, ORG, set())
    assert not result
    assert not session.statements


async def test_validate_node_agent_version_bindings_accepts_published_versions() -> None:
    harness = _version()
    inline = _version(id=uuid.uuid4(), kind="inline_llm", harness=None, model_class=None)
    session = _FakeSession(versions=[harness, inline])
    nodes = [
        _node(agent_version_id=str(harness.id)),
        _node(id="99999999-9999-4999-8999-999999999999", agent_version_id=str(harness.id), model_class="builder"),
        {"id": "22222222-2222-4222-8222-222222222222", "node_type": "agent", "agent_id": str(AGENT_ID), "agent_version_id": str(inline.id)},
    ]
    await validate_node_agent_version_bindings(session, nodes, ORG)
    assert len(session.statements) == 2


async def test_validate_node_agent_version_bindings_no_declared_skips_query() -> None:
    session = _FakeSession(versions=[_version()])
    await validate_node_agent_version_bindings(session, [_node()], ORG)
    assert not session.statements


async def test_validate_node_agent_version_bindings_handles_versions_without_agent_id() -> None:
    valid = _version()
    missing_agent = _version(id=uuid.uuid4(), agent_id=None)
    session = _FakeSession(versions=[valid, missing_agent])
    nodes = [
        _node(agent_version_id=str(valid.id)),
        _node(id="55555555-5555-4555-8555-555555555555", agent_version_id=str(missing_agent.id)),
    ]
    await validate_node_agent_version_bindings(session, nodes, ORG)
    assert any("FROM agents" in sql for sql in session.statements)
    only_missing = _FakeSession(versions=[missing_agent])
    await validate_node_agent_version_bindings(only_missing, [_node(agent_version_id=str(missing_agent.id))], ORG)
    assert not any("FROM agents" in sql for sql in only_missing.statements)


@pytest.mark.parametrize(
    ("node_overrides", "version_overrides", "expected_code"),
    [
        ({"node_type": "manual"}, {}, NODE_AGENT_VERSION_INVALID),
        ({"agent_version_id": "not-a-uuid"}, {}, NODE_AGENT_VERSION_INVALID),
        ({}, {"status": "draft"}, AGENT_VERSION_NOT_PUBLISHED),
        ({}, {"status": "archived"}, AGENT_VERSION_NOT_PUBLISHED),
        ({"node_type": "agent"}, {}, AGENT_VERSION_KIND_MISMATCH),
        ({"agent_id": str(uuid.uuid4())}, {}, AGENT_VERSION_AGENT_MISMATCH),
        ({}, {"harness": None}, AGENT_VERSION_HARNESS_UNSUPPORTED),
        ({}, {"model_class": None}, AGENT_VERSION_MODEL_CLASS_MISSING),
        ({"model_class": "reviewer"}, {}, AGENT_VERSION_MODEL_CLASS_MISMATCH),
    ],
    ids=[
        "manual-node",
        "invalid-uuid",
        "draft-status",
        "archived-status",
        "kind-mismatch",
        "agent-mismatch",
        "harness-missing",
        "model-class-missing",
        "model-class-conflict",
    ],
)
async def test_validate_node_agent_version_bindings_rejects_invalid(
    node_overrides: dict[str, Any],
    version_overrides: dict[str, Any],
    expected_code: str,
) -> None:
    version = _version(**version_overrides)
    session = _FakeSession(versions=[version])
    node = _node(**{"agent_version_id": str(version.id), **node_overrides})
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(session, [node], ORG)
    assert exc_info.value.error_code == expected_code


async def test_validate_node_agent_version_bindings_rejects_missing_version() -> None:
    session = _FakeSession(versions=[])
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(session, [_node(agent_version_id=str(VERSION_ID))], ORG)
    assert exc_info.value.error_code == AGENT_VERSION_NOT_FOUND


async def test_validate_node_agent_version_bindings_walks_composite_templates() -> None:
    template_id = uuid.uuid4()
    sub_node = {"id": "33333333-3333-4333-8333-333333333333", "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}
    template = SimpleNamespace(id=template_id, sub_pipeline_graph_json={"nodes": [sub_node], "edges": []})
    session = _FakeSession(versions=[_version()], templates=[template])
    nodes = [{"id": "44444444-4444-4444-8444-444444444444", "node_type": "composite", "composite_ref": str(template_id)}]
    await validate_node_agent_version_bindings(session, nodes, ORG)
    assert any("composite_templates" in sql for sql in session.statements)
    assert any("agent_versions" in sql for sql in session.statements)


def test_apply_agent_version_fields_copies_frozen_fields_and_stamps() -> None:
    version = _version(
        model_backend_id=BACKEND_ID,
        prompt_template="frozen prompt",
        input_schema_id=SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=SCHEMA_ID,
        output_schema_version="2.0",
        parameter_schema_id=uuid.uuid4(),
    )
    node = _node()
    node.pop("agent_commands")
    schema_id = _apply_agent_fields(node, version=version)
    assert schema_id == version.parameter_schema_id
    assert node["prompt_template"] == "frozen prompt"
    assert node["model_backend_id"] == str(BACKEND_ID)
    assert node["agent_commands"] == ["opencode run"]
    assert node["token_budget"] == 1200
    assert node["schema_profile"] == "verbatim"
    assert node["input_schema_pin"] == {"schema_id": str(SCHEMA_ID), "schema_version": "1.0"}
    assert node["output_schema_pin"] == {"schema_id": str(SCHEMA_ID), "schema_version": "2.0"}
    assert node["agent_id"] == str(AGENT_ID)
    assert node["model_class"] == "builder"
    assert node[RESOLVED_AGENT_VERSION_FIELD] == str(VERSION_ID)


def test_apply_agent_fields_requires_agent_or_version() -> None:
    with pytest.raises(ValueError, match="requires an agent row or a pinned version"):
        _apply_agent_fields(_node())


def test_apply_agent_fields_legacy_path_still_overlays_agent() -> None:
    agent = SimpleNamespace(
        token_budget=10,
        prompt_template="live prompt",
        model_backend_id=None,
        agent_commands=["cmd"],
        parameter_schema_id=None,
        schema_profile=None,
    )
    node = _node()
    _apply_agent_fields(node, agent)
    assert node["prompt_template"] == "live prompt"
    assert node["agent_commands"] == ["cmd"]
    assert node["token_budget"] == 10


@pytest.mark.parametrize(
    ("node_overrides", "version_overrides", "expected_code"),
    [
        ({"node_type": "manual"}, {}, NODE_AGENT_VERSION_INVALID),
        ({}, {"status": "draft"}, AGENT_VERSION_NOT_PUBLISHED),
        ({"node_type": "agent"}, {}, AGENT_VERSION_KIND_MISMATCH),
        ({"agent_id": str(uuid.uuid4())}, {}, AGENT_VERSION_AGENT_MISMATCH),
        ({}, {"harness": None}, AGENT_VERSION_HARNESS_UNSUPPORTED),
        ({}, {"model_class": None}, AGENT_VERSION_MODEL_CLASS_MISSING),
        ({"model_class": "reviewer"}, {}, AGENT_VERSION_MODEL_CLASS_MISMATCH),
    ],
    ids=[
        "manual-node",
        "draft-status",
        "kind-mismatch",
        "agent-mismatch",
        "harness-missing",
        "model-class-missing",
        "model-class-conflict",
    ],
)
def test_validate_agent_version_for_node_rejects_mismatch(
    node_overrides: dict[str, Any],
    version_overrides: dict[str, Any],
    expected_code: str,
) -> None:
    version = _version(**version_overrides)
    node = _node(**node_overrides)
    with pytest.raises(AgentVersionBindingError) as exc_info:
        _validate_agent_version_for_node(node, version)
    assert exc_info.value.error_code == expected_code


def test_validate_agent_version_for_node_accepts_valid_harness_and_inline() -> None:
    assert _validate_agent_version_for_node(_node(), _version()) is None
    inline = _version(kind="inline_llm", harness=None, model_class=None)
    assert _validate_agent_version_for_node({"id": NODE_ID, "node_type": "agent", "agent_id": str(AGENT_ID)}, inline) is None


async def test_materialize_agent_fields_uses_frozen_version_not_live_agent() -> None:
    version = _version(prompt_template="frozen")
    live_agent = SimpleNamespace(
        id=AGENT_ID,
        token_budget=1,
        prompt_template="live",
        model_backend_id=None,
        agent_commands=["live-cmd"],
        parameter_schema_id=None,
        schema_profile=None,
    )
    session = _FakeSession(versions=[version], agents=[live_agent])
    nodes = [_node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID))]
    agents, agents_by_id, parameter_schema_ids, versions, version_by_node = await _materialize_agent_fields(session, nodes, organisation_id=ORG)
    assert not agents
    assert not agents_by_id
    assert not parameter_schema_ids
    assert versions == [version]
    assert version_by_node[NODE_ID] is version
    assert nodes[0]["prompt_template"] == "frozen"
    assert nodes[0]["agent_commands"] == ["opencode run"]


async def test_materialize_agent_fields_rejects_unknown_and_invalid_version_ids() -> None:
    session = _FakeSession(versions=[])
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _materialize_agent_fields(session, [_node(agent_version_id=str(VERSION_ID))], organisation_id=ORG)
    assert exc_info.value.error_code == AGENT_VERSION_NOT_FOUND
    with pytest.raises(AgentVersionBindingError) as invalid_exc:
        await _materialize_agent_fields(session, [_node(agent_version_id="not-a-uuid")], organisation_id=ORG)
    assert invalid_exc.value.error_code == NODE_AGENT_VERSION_INVALID


async def test_materialize_agent_fields_keeps_legacy_path() -> None:
    live_agent = SimpleNamespace(
        id=AGENT_ID,
        token_budget=5,
        prompt_template="live",
        model_backend_id=None,
        agent_commands=["live-cmd"],
        parameter_schema_id=None,
        schema_profile=None,
    )
    session = _FakeSession(agents=[live_agent])
    nodes = [_node(agent_id=str(AGENT_ID))]
    agents, agents_by_id, _parameter_schema_ids, versions, version_by_node = await _materialize_agent_fields(session, nodes, organisation_id=ORG)
    assert len(agents) == 1
    assert agents_by_id[AGENT_ID] is live_agent
    assert not versions
    assert not version_by_node
    assert nodes[0]["prompt_template"] == "live"


async def test_materialize_agent_fields_dedupes_pinned_versions() -> None:
    version = _version()
    session = _FakeSession(versions=[version])
    nodes = [
        _node(agent_version_id=str(VERSION_ID)),
        _node(id="55555555-5555-4555-8555-555555555555", agent_version_id=str(VERSION_ID)),
    ]
    _agents, _agents_by_id, _schema_ids, versions, version_by_node = await _materialize_agent_fields(session, nodes, organisation_id=ORG)
    assert versions == [version]
    assert len(version_by_node) == 2


def test_build_agent_pin_entries_extracts_frozen_metadata() -> None:
    harness_version = _version(parent_version_id=uuid.uuid4())
    harness_version.resolved_json["agent"] = {"displayName": "PR Reviewer"}
    inline_version = _version(
        id=uuid.uuid4(),
        kind="inline_llm",
        harness=None,
        model_class=None,
        model_backend_id=BACKEND_ID,
        parent_version_id=None,
    )
    harness_node = _node(agent_version_id=str(harness_version.id), agent_prompt="addendum")
    harness_node["_resolved_model"] = "gpt-4o-mini"
    inline_node = {
        "id": "66666666-6666-4666-8666-666666666666",
        "node_type": "agent",
        "agent_version_id": str(inline_version.id),
        "agent_prompt": "ignored addendum",
    }
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[harness_node, inline_node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={BACKEND_ID: SimpleNamespace(id=BACKEND_ID, model_id="backend-model")},
        agent_versions=[harness_version, inline_version],
        agent_version_by_node={NODE_ID: harness_version, inline_node["id"]: inline_version},
    )
    entries = _build_agent_pin_entries(source)
    harness_entry = entries[NODE_ID]
    assert harness_entry["agent_id"] == str(AGENT_ID)
    assert harness_entry["agent_name"] == "PR Reviewer"
    assert harness_entry["agent_version_id"] == str(harness_version.id)
    assert harness_entry["agent_version_no"] == 2
    assert harness_entry["resolved_digest"] == "d" * 64
    assert harness_entry["bundle_digest"] == "e" * 64
    assert harness_entry["parent_version_id"] == str(harness_version.parent_version_id)
    assert harness_entry["kind"] == "harness"
    assert harness_entry["harness"] == "opencodev1"
    assert harness_entry["model_class"] == "builder"
    assert harness_entry["model_id"] == "gpt-4o-mini"
    assert harness_entry["bootstrap_version_requirement"] == AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT
    assert harness_entry["capabilities"] == ["harness:opencodev1"]
    assert harness_entry["snippets"][0]["snippetVersionId"] == "sv-1"
    assert harness_entry["snippets"][0]["bodySha256"] == "a" * 64
    assert harness_entry["files"][0]["sha256"] == "b" * 64
    assert harness_entry["mcp_servers"][0]["toolsHash"] == "c" * 64
    assert harness_entry["node_addendum_hash"] == hashlib.sha256(b"addendum").hexdigest()
    inline_entry = entries[inline_node["id"]]
    assert inline_entry["agent_name"] is None
    assert inline_entry["model_id"] == "backend-model"
    assert inline_entry["bootstrap_version_requirement"] is None
    assert inline_entry["node_addendum_hash"] is None


@pytest.mark.parametrize(
    "resolved",
    [
        {"agent": "not-a-mapping"},
        {"agent": {"displayName": ""}},
        {"agent": {"displayName": 7}},
        {},
    ],
)
def test_version_agent_name_ignores_malformed_resolved_identity(resolved: dict[str, Any]) -> None:
    version = _version(resolved_json=resolved)
    node = _node(agent_version_id=str(version.id))
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE_ID: version},
    )
    entries = _build_agent_pin_entries(source)
    assert entries[NODE_ID]["agent_name"] is None


def test_build_agent_pin_entries_handles_missing_resolved_json_and_empty_addendum() -> None:
    version = _version(resolved_json=None, required_environment_capabilities=["gpu"])
    node = _node(agent_prompt="")
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE_ID: version},
    )
    entries = _build_agent_pin_entries(source)
    assert entries[NODE_ID]["agent_name"] is None
    assert entries[NODE_ID]["capabilities"] == ["gpu"]
    assert not entries[NODE_ID]["snippets"]
    assert not entries[NODE_ID]["files"]
    assert not entries[NODE_ID]["mcp_servers"]
    assert entries[NODE_ID]["node_addendum_hash"] is None


def test_build_schema_and_backend_pins_extend_for_versions() -> None:
    version = _version(
        model_backend_id=BACKEND_ID,
        input_schema_id=SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=SCHEMA_ID,
        output_schema_version="2.0",
    )
    schema_models = {SCHEMA_ID: SimpleNamespace(id=SCHEMA_ID, abstract_name="abstract")}
    backends = {BACKEND_ID: SimpleNamespace(id=BACKEND_ID, model_id="backend-model")}
    schema_pins = _build_schema_pins([], schema_models, [version])
    assert schema_pins == [
        {"schema_id": str(SCHEMA_ID), "version": "1.0", "abstract_name": "abstract"},
        {"schema_id": str(SCHEMA_ID), "version": "2.0", "abstract_name": "abstract"},
    ]
    prompt_pins, backend_pins = _build_prompt_and_backend_pins([], backends, [version])
    assert prompt_pins[0]["agent_version_id"] == str(version.id)
    assert prompt_pins[0]["prompt_version_hash"] == version.bundle_digest
    assert backend_pins == [
        {
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(version.id),
            "model_backend_id": str(BACKEND_ID),
            "model_id": "backend-model",
        }
    ]


def test_agent_pins_summary_helpers() -> None:
    entry = {"node_id": NODE_ID, "agent_version_id": str(VERSION_ID)}
    summary = build_agent_pins_summary({NODE_ID: entry})
    assert summary["schemaVersion"] == 1
    assert parse_agent_pins(summary) is summary
    assert agent_pin_for_node(summary, NODE_ID) == entry
    assert agent_pin_for_node(summary, "missing") is None
    assert agent_pin_for_node(None, NODE_ID) is None
    assert agent_pin_for_node({"schemaVersion": 1, "nodes": {NODE_ID: "bad"}}, NODE_ID) is None
    assert parse_agent_pins(None) is None
    assert parse_agent_pins({"nodes": []}) is None


async def test_build_environment_profile_pins_validates_version_capabilities_and_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile.id)
    node = _node(agent_version_id=str(VERSION_ID))
    node["_resolved_environment_profile_id"] = str(profile.id)
    node["_environment_profile_scope_source"] = "pipeline_default"
    version = _version()
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile.id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))

    pins = await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: version})
    assert pins is not None
    assert pins["leaves"][NODE_ID]["effective_profile_id"] == str(profile.id)

    bad_profile = _profile(capabilities_json=["docker"])
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(bad_profile.id): bad_profile}))
    bad_pipeline = _pipeline(environment_profile_id=bad_profile.id)
    bad_node = _node(agent_version_id=str(VERSION_ID))
    bad_node["_resolved_environment_profile_id"] = str(bad_profile.id)
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(_FakeSession(), bad_pipeline, [bad_node], agent_version_by_node={NODE_ID: version})
    assert exc_info.value.error_code == AGENT_VERSION_HARNESS_UNSUPPORTED


async def test_build_environment_profile_pins_requires_effective_profile_for_versioned_leaf(monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = _pipeline(environment_profile_id=None)
    node = _node(agent_version_id=str(VERSION_ID))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={}))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: _version()})
    assert exc_info.value.error_code == AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING


async def test_build_environment_profile_pins_flag_off_rejects_versioned_leaf_without_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = _pipeline(environment_profile_id=None)
    node = _node(agent_version_id=str(VERSION_ID))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=False))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={}))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: _version()})
    assert exc_info.value.error_code == AGENT_VERSION_ENVIRONMENT_PROFILE_MISSING


async def test_build_environment_profile_pins_version_capability_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile.id)
    node = _node(agent_version_id=str(VERSION_ID))
    node["_resolved_environment_profile_id"] = str(profile.id)
    version = _version(
        required_environment_capabilities=["harness:opencodev1", "gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile.id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: version})
    assert exc_info.value.error_code == AGENT_VERSION_CAPABILITY_MISMATCH


async def test_graph_validator_checks_live_version_pins() -> None:
    valid_version = _version()
    session = _FakeSession(versions=[valid_version])
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []}
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(graph, session, result)
    assert result.is_valid
    assert not result.issues

    matching_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID), model_class="builder")], "edges": []},
        session,
        matching_result,
    )
    assert matching_result.is_valid

    draft_version = _version(status="draft", harness=None, model_class=None, kind="inline_llm")
    session = _FakeSession(versions=[draft_version])
    graph = {"nodes": [{"id": NODE_ID, "node_type": "agent", "agent_version_id": str(VERSION_ID)}], "edges": []}
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(graph, session, result)
    assert AGENT_VERSION_NOT_PUBLISHED in {issue.code for issue in result.issues}

    session = _FakeSession(versions=[])
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins({"nodes": [_node(agent_version_id=str(VERSION_ID))]}, session, result)
    assert AGENT_VERSION_NOT_FOUND in {issue.code for issue in result.issues}

    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id="bad", node_type="manual")]},
        _FakeSession(),
        result,
    )
    assert NODE_AGENT_VERSION_INVALID in {issue.code for issue in result.issues}


async def test_graph_validator_snapshot_pin_checks() -> None:
    pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt-4o-mini",
                "capabilities": ["harness:opencodev1"],
            }
        }
    )
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID))]},
        _FakeSession(),
        result,
        agent_pins_json=pins,
    )
    assert result.is_valid

    missing = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID))]},
        _FakeSession(),
        missing,
        agent_pins_json=build_agent_pins_summary({}),
    )
    assert AGENT_VERSION_PIN_MISSING in {issue.code for issue in missing.issues}

    mismatch_pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(uuid.uuid4()),
                "kind": "inline_llm",
                "capabilities": [],
            }
        }
    )
    mismatch = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID))]},
        _FakeSession(),
        mismatch,
        agent_pins_json=mismatch_pins,
    )
    codes = {issue.code for issue in mismatch.issues}
    assert AGENT_VERSION_PIN_MISMATCH in codes
    assert AGENT_VERSION_KIND_MISMATCH in codes


async def test_graph_validator_environment_capabilities_use_agent_pins() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pins_env = {
        "schemaVersion": 1,
        "leaves": {NODE_ID: {"effective_profile_id": str(profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64}},
    }
    agent_pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "capabilities": ["harness:opencodev1"],
            }
        }
    )
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID))], "edges": []}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,
        result,
        environment_profile_pins_json=pins_env,
        agent_pins_json=agent_pins,
    )
    assert result.is_valid

    missing_pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "capabilities": ["harness:opencodev1", "gpu"],
            }
        }
    )
    bad_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,
        bad_result,
        environment_profile_pins_json=pins_env,
        agent_pins_json=missing_pins,
    )
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in bad_result.issues}


async def test_graph_validator_environment_capabilities_use_live_version_row() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    version = _version(required_environment_capabilities=["harness:opencodev1"])
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    scalars = MagicMock()
    scalars.all.return_value = [version]
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=execute_result)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    assert result.is_valid

    failing_version = _version(
        required_environment_capabilities=["harness:opencodev1", "gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    scalars.all.return_value = [failing_version]
    bad_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, bad_result)
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in bad_result.issues}


def test_strip_and_diff_handle_agent_version_stamp_and_field() -> None:
    node = _node(agent_version_id=str(VERSION_ID), _resolved_agent_version_id=str(VERSION_ID))
    stripped = _strip_snapshot_internal_node_fields([node])
    assert "_resolved_agent_version_id" not in stripped[0]
    assert stripped[0]["agent_version_id"] == str(VERSION_ID)
    changes = _compute_node_changes({"agent_version_id": "a"}, {"agent_version_id": "b"})
    assert changes["agent_version_id"] == {"old": "a", "new": "b"}
    snapshot = PipelineSnapshot(graph_json={"nodes": [node], "edges": []})
    rebuilt = _rebuild_graph(snapshot)
    assert rebuilt["nodes"][0]["agent_version_id"] == str(VERSION_ID)


def test_allowlists_keep_agent_version_id_and_reject_reserved_stamp() -> None:
    cleaned = _strip_unknown_node_fields([_node(agent_version_id=str(VERSION_ID))], [])
    assert cleaned[0]["agent_version_id"] == str(VERSION_ID)
    with pytest.raises(ValueError, match="_resolved_agent_version_id is server-reserved"):
        _strip_unknown_node_fields([_node(_resolved_agent_version_id=str(VERSION_ID))], [])
    _reject_unknown_graph_fields({"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []})
    assert "agent_version_id" in TEMPLATE_GRAPH_NODE_FIELDS
    copied = copy_template_node_fields(_node(agent_version_id=str(VERSION_ID)))
    assert copied["agent_version_id"] == str(VERSION_ID)


async def test_load_pinned_agent_versions_without_org_and_with_empty_ids() -> None:
    session = _FakeSession(versions=[_version()])
    assert not await _load_pinned_agent_versions(session, set(), ORG)
    loaded = await _load_pinned_agent_versions(session, {VERSION_ID}, None)
    assert loaded[VERSION_ID].id == VERSION_ID


async def test_load_agent_versions_without_org_filter() -> None:
    session = _FakeSession(versions=[_version()])
    loaded = await load_agent_versions(session, None, {VERSION_ID})
    assert VERSION_ID in loaded


def test_add_snapshot_agent_pins_builds_rows_with_and_without_parent() -> None:
    session = _FakeSession()
    entries = {
        NODE_ID: {
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(VERSION_ID),
            "agent_version_no": 2,
            "parent_version_id": str(uuid.uuid4()),
            "kind": "harness",
            "harness": "opencodev1",
            "model_class": "builder",
            "model_id": "gpt-4o-mini",
            "resolved_digest": "a" * 64,
            "bundle_digest": "b" * 64,
            "bootstrap_version_requirement": AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT,
            "capabilities": ["harness:opencodev1"],
            "snippets": [],
            "files": [],
            "mcp_servers": [],
            "node_addendum_hash": None,
        },
        "77777777-7777-4777-8777-777777777777": {
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(VERSION_ID),
            "agent_version_no": 1,
            "parent_version_id": None,
            "kind": "inline_llm",
            "harness": None,
            "model_class": None,
            "model_id": None,
            "resolved_digest": "c" * 64,
            "bundle_digest": "d" * 64,
            "bootstrap_version_requirement": None,
            "capabilities": [],
            "snippets": [],
            "files": [],
            "mcp_servers": [],
            "node_addendum_hash": None,
        },
    }
    _add_snapshot_agent_pins(session, ORG, uuid.uuid4(), entries)
    assert len(session.added) == 2
    rows = {str(row.node_id): row for row in session.added}
    assert rows[NODE_ID].parent_version_id is not None
    assert rows["77777777-7777-4777-8777-777777777777"].parent_version_id is None
    assert all(isinstance(row, SnapshotAgentPin) for row in session.added)


def test_version_pin_helpers_handle_missing_and_malformed_resolved_json() -> None:
    version = _version(
        resolved_json={
            "requiredEnvironmentCapabilities": "bad",
            "roleSnippets": ["bad", {"targetKey": "role-1"}],
            "guidanceSnippets": "bad",
            "files": ["bad", {"path": "a.md"}],
            "mcpServers": ["bad", {"mcpServerId": "mcp-1", "allowedTools": None}],
        },
        model_backend_id=BACKEND_ID,
        required_environment_capabilities=["gpu"],
    )
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[_node(agent_prompt=None)],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE_ID: version},
    )
    entries = _build_agent_pin_entries(source)
    entry = entries[NODE_ID]
    assert entry["capabilities"] == ["gpu"]
    assert entry["model_id"] is None
    assert len(entry["snippets"]) == 1
    assert len(entry["files"]) == 1
    assert not entry["mcp_servers"][0]["allowedTools"]
    assert entry["node_addendum_hash"] is None


def test_build_agent_pin_entries_skips_nodes_without_version_and_inline_without_backend() -> None:
    inline = _version(kind="inline_llm", harness=None, model_class=None, model_backend_id=None)
    inline_node = {"id": "88888888-8888-4888-8888-888888888888", "node_type": "agent"}
    source = _SnapshotSource(
        pipeline=_pipeline(),
        nodes=[_node(), inline_node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[inline],
        agent_version_by_node={inline_node["id"]: inline},
    )
    entries = _build_agent_pin_entries(source)
    assert NODE_ID not in entries
    assert entries[inline_node["id"]]["model_id"] is None


def test_build_prompt_and_backend_pins_skips_versions_without_backend() -> None:
    version = _version(model_backend_id=None)
    prompt_pins, backend_pins = _build_prompt_and_backend_pins([], {}, [version])
    assert len(prompt_pins) == 1
    assert not backend_pins
    missing_backend_version = _version(model_backend_id=BACKEND_ID)
    _prompt, missing_backend_pins = _build_prompt_and_backend_pins([], {}, [missing_backend_version])
    assert not missing_backend_pins


def test_apply_agent_version_fields_handles_all_none_optional_fields() -> None:
    version = _version(
        token_budget=None,
        prompt_template=None,
        model_backend_id=None,
        agent_commands=None,
        parameter_schema_id=None,
        schema_profile=None,
        input_schema_id=None,
        input_schema_version=None,
        output_schema_id=None,
        output_schema_version=None,
        kind="inline_llm",
        harness=None,
        model_class=None,
    )
    node = {"id": NODE_ID, "node_type": "agent"}
    schema_id = _apply_agent_fields(node, version=version)
    assert schema_id is None
    assert "prompt_template" not in node
    assert "model_backend_id" not in node
    assert "agent_commands" not in node
    assert "input_schema_pin" not in node
    assert node["agent_id"] == str(AGENT_ID)


async def test_materialize_agent_fields_legacy_agent_missing_and_parameter_schema() -> None:
    session = _FakeSession(agents=[])
    nodes = [_node(agent_id=str(AGENT_ID))]
    _agents, _agents_by_id, schema_ids, _versions, _by_node = await _materialize_agent_fields(session, nodes, organisation_id=ORG)
    assert not schema_ids
    assert nodes[0].get("prompt_template") is None


async def test_build_environment_profile_pins_rejects_harness_missing_harness_or_model_class(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile.id)
    node = _node(agent_version_id=str(VERSION_ID))
    node["_resolved_environment_profile_id"] = str(profile.id)
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile.id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    with pytest.raises(AgentVersionBindingError) as no_harness:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: _version(harness=None)})
    assert no_harness.value.error_code == AGENT_VERSION_HARNESS_UNSUPPORTED
    with pytest.raises(AgentVersionBindingError) as no_model:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: _version(model_class=None)})
    assert no_model.value.error_code == AGENT_VERSION_MODEL_CLASS_MISSING


async def test_graph_validator_live_pin_mismatch_branches() -> None:
    cases = [
        (_version(kind="inline_llm", harness=None, model_class=None), _node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID)), AGENT_VERSION_KIND_MISMATCH),
        (_version(agent_id=uuid.uuid4()), _node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID)), AGENT_VERSION_AGENT_MISMATCH),
        (_version(harness=None), _node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID)), AGENT_VERSION_HARNESS_UNSUPPORTED),
        (_version(model_class=None), _node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID)), AGENT_VERSION_MODEL_CLASS_MISSING),
    ]
    for version, node, expected_code in cases:
        session = _FakeSession(versions=[version])
        result = ValidationResult()
        await GraphValidator()._check_agent_version_pins({"nodes": [node]}, session, result)
        assert any(issue.code == expected_code for issue in result.issues)


async def test_graph_validator_snapshot_pin_agent_mismatch_and_invalid_node() -> None:
    pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(uuid.uuid4()),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "capabilities": [],
            }
        }
    )
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID), agent_id=str(AGENT_ID))]},
        _FakeSession(),
        result,
        agent_pins_json=pins,
    )
    assert AGENT_VERSION_AGENT_MISMATCH in {issue.code for issue in result.issues}

    bad_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id="bad"), {"id": "9", "node_type": "manual", "agent_version_id": str(VERSION_ID)}]},
        _FakeSession(),
        bad_result,
    )
    assert NODE_AGENT_VERSION_INVALID in {issue.code for issue in bad_result.issues}


async def test_graph_validator_legacy_environment_profile_uses_version_pin_capabilities() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "capabilities": ["harness:opencodev1", "gpu"],
            }
        }
    )
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    session.execute = AsyncMock()
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result, agent_pins_json=pins)
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in result.issues}

    harness_missing_pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": None,
                "capabilities": [],
            }
        }
    )
    ok_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, ok_result, agent_pins_json=harness_missing_pins)
    assert ok_result.is_valid


async def test_api_adapters_raise_422_for_invalid_agent_version_bindings() -> None:
    from fastapi import HTTPException

    session = _FakeSession(versions=[_version(status="draft")])
    with pytest.raises(HTTPException) as adapter_exc:
        await _validate_node_agent_version_bindings(session, [_node(agent_version_id=str(VERSION_ID))], ORG)
    assert adapter_exc.value.status_code == 422

    with pytest.raises(HTTPException) as template_exc:
        await _validate_sub_graph_agent_versions(session, org_id=ORG, graph={"nodes": [_node(agent_version_id=str(VERSION_ID))]})
    assert template_exc.value.status_code == 422

    with pytest.raises(HTTPException) as reserved_exc:
        await _validate_sub_graph_agent_versions(session, org_id=ORG, graph={"nodes": [_node(_resolved_agent_version_id=str(VERSION_ID))]})
    assert "_resolved_agent_version_id is server-reserved" in str(reserved_exc.value.detail)

    with pytest.raises(HTTPException) as node_type_exc:
        await _validate_sub_graph_agent_versions(session, org_id=ORG, graph={"nodes": [{"id": NODE_ID, "node_type": "manual", "agent_version_id": str(VERSION_ID)}]})
    assert "agent_version_id is only allowed" in str(node_type_exc.value.detail)

    await _validate_sub_graph_agent_versions(session, org_id=ORG, graph={"nodes": ["not-a-dict", _node()]})


async def test_resolve_graph_references_validates_agent_version_bindings() -> None:
    from fastapi import HTTPException

    valid_version = _version()
    valid_node = PipelineGraphNode.model_validate(_node(agent_version_id=str(VERSION_ID)))
    session = _FakeSession(versions=[valid_version])
    schema_pins, backend_pins = await _resolve_graph_references(session, [valid_node], ORG)
    assert not schema_pins
    assert not backend_pins
    assert any("agent_versions" in sql for sql in session.statements)

    draft_version = _version(status="draft")
    rejected_session = _FakeSession(versions=[draft_version])
    with pytest.raises(HTTPException) as exc_info:
        await _resolve_graph_references(rejected_session, [valid_node], ORG)
    assert exc_info.value.status_code == 422
    assert "agent_version_not_published" in str(exc_info.value.detail)


async def test_validate_node_agent_version_bindings_skips_non_dict_and_missing_template() -> None:
    template_id = uuid.uuid4()
    empty_template_id = uuid.uuid4()
    empty_template = SimpleNamespace(id=empty_template_id, sub_pipeline_graph_json=None)
    session = _FakeSession(versions=[], templates=[empty_template])
    nodes = [
        "not-a-node",
        {"id": "composite", "node_type": "composite", "composite_ref": str(template_id)},
        {"id": "composite-bad", "node_type": "composite", "composite_ref": "bad"},
        {"id": "composite-empty", "node_type": "composite", "composite_ref": str(empty_template_id)},
    ]
    await validate_node_agent_version_bindings(session, nodes, ORG)
    assert any("composite_templates" in sql for sql in session.statements)


def test_apply_graph_node_accepts_agent_version_for_agent_node() -> None:
    node = ApplyGraphNode.model_validate({"id": NODE_ID, "node_type": "agent", "position": {"x": 0, "y": 0}, "agent_version_id": str(VERSION_ID)})
    assert str(node.agent_version_id) == str(VERSION_ID)
    assert node.node_type == "agent"


def test_snapshot_agent_pin_to_dict_and_snapshot_to_dict_carry_agent_pins() -> None:
    from farna.db.crud.pipeline import _snapshot_agent_pin_to_dict, _snapshot_to_dict

    row = SnapshotAgentPin(
        organisation_id=ORG,
        snapshot_id=uuid.uuid4(),
        node_id=uuid.UUID(NODE_ID),
        agent_id=AGENT_ID,
        agent_version_id=VERSION_ID,
        agent_version_no=1,
        parent_version_id=None,
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        model_id="gpt",
        resolved_digest="a" * 64,
        bundle_digest="b" * 64,
        bootstrap_version_requirement=AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT,
        capabilities_json=["harness:opencodev1"],
        snippet_pins_json=[],
        file_pins_json=[],
        mcp_pins_json=[],
        node_addendum_hash=None,
    )
    plain = _snapshot_agent_pin_to_dict(row)
    assert plain["agent_version_id"] == VERSION_ID
    assert plain["capabilities_json"] == ["harness:opencodev1"]

    snap = MagicMock()
    snap.graph_json = {"nodes": [], "edges": []}
    snap.agent_pins_json = {"schemaVersion": 1, "nodes": {}}
    snap.environment_profile_pins_json = None
    snap.connector_bindings_json = []
    snap.schema_pins_json = []
    snap.prompt_pins_json = []
    snap.model_backend_pins_json = []
    snap.composite_bindings_json = None
    snap.parameter_bindings_json = None
    snap.guardrail_pins_json = []
    snap.guardrail_pins_fingerprint = None
    snap.policy_gate_pins_json = None
    snap.policy_gate_pins_fingerprint = None
    snap.tag = None
    snap.notes = None
    snap.default_autonomy_level = "manual_approval"
    snap.max_autonomy_level = None
    snap.config_json = {}
    snap.run_context_defaults = {}
    snap.stdout_retention_config = None
    snap.snapshot_version = 1
    snap.account_id = None
    snap.environment_profile_id = None
    snap.pipeline_id = uuid.uuid4()
    result = _snapshot_to_dict(snap, [], [plain])
    assert result["agent_pins_json"] == snap.agent_pins_json
    assert result["agent_pins"][0]["agent_version_id"] == VERSION_ID


async def test_agent_resolution_edge_branches() -> None:
    from farna.core.agent_resolution import _parse_uuid_text

    assert _parse_uuid_text(VERSION_ID) == VERSION_ID
    assert _parse_uuid_text(None) is None
    template = SimpleNamespace(id=uuid.uuid4(), sub_pipeline_graph_json={"nodes": "bad"})
    session = _FakeSession(versions=[], templates=[template])
    nodes = [
        None,
        {"id": "composite-null-ref", "node_type": "composite", "composite_ref": None},
        {"id": "composite-bad-nodes", "node_type": "composite", "composite_ref": str(template.id)},
        {"id": str(uuid.uuid4()), "node_type": "sandbox_agent", "agent_version_id": VERSION_ID},
    ]
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(session, nodes, ORG)
    assert exc_info.value.error_code == AGENT_VERSION_NOT_FOUND


async def test_build_environment_profile_pins_inline_version_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(capabilities_json=["docker"])
    pipeline = _pipeline(environment_profile_id=profile.id)
    node = _node(agent_version_id=str(VERSION_ID))
    node["_resolved_environment_profile_id"] = str(profile.id)
    version = _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=[], resolved_json={"requiredEnvironmentCapabilities": []})
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile.id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    pins = await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: version})
    assert pins is not None


def test_build_schema_pins_skips_missing_and_duplicate_versions() -> None:
    agent = SimpleNamespace(input_schema_id=None, input_schema_version=None, output_schema_id=SCHEMA_ID, output_schema_version="1.0")
    version = _version(input_schema_id=SCHEMA_ID, input_schema_version="1.0", output_schema_id=None, output_schema_version=None)
    pins = _build_schema_pins([agent], {SCHEMA_ID: SimpleNamespace(abstract_name="abstract")}, [version])
    assert len(pins) == 1


async def test_materialize_agent_fields_version_parameter_schema() -> None:
    schema_id = uuid.uuid4()
    version = _version(parameter_schema_id=schema_id)
    session = _FakeSession(versions=[version])
    nodes = [_node(agent_version_id=str(VERSION_ID))]
    _agents, _agents_by_id, schema_ids, _versions, _by_node = await _materialize_agent_fields(session, nodes, organisation_id=ORG)
    assert schema_ids == {schema_id}


async def test_clone_snapshots_copies_agent_pin_rows() -> None:
    from farna.db.crud.pipeline import _clone_snapshots

    added: list[Any] = []

    class _Session:
        def add(self, row: Any) -> None:
            added.append(row)

        async def flush(self) -> None:
            for row in added:
                if getattr(row, "id", None) is None and hasattr(row, "id"):
                    row.id = uuid.uuid4()

    snap = {
        "graph_json": {"nodes": [], "edges": []},
        "snapshot_version": 1,
        "policy_gate_pins_json": None,
        "account_id": None,
        "environment_profile_id": None,
        "environment_profile_pins_json": None,
        "agent_pins_json": {"schemaVersion": 1, "nodes": {}},
        "connector_bindings_json": [],
        "schema_pins_json": [],
        "prompt_pins_json": [],
        "model_backend_pins_json": [],
        "composite_bindings_json": None,
        "parameter_bindings_json": None,
        "guardrail_pins_json": [],
        "guardrail_pins_fingerprint": None,
        "tag": None,
        "notes": None,
        "default_autonomy_level": "manual_approval",
        "max_autonomy_level": None,
        "config_json": {},
        "run_context_defaults": {},
        "stdout_retention_config": None,
        "pins": [],
        "agent_pins": [
            {
                "node_id": uuid.UUID(NODE_ID),
                "agent_id": AGENT_ID,
                "agent_version_id": VERSION_ID,
                "agent_version_no": 1,
                "parent_version_id": None,
                "kind": "harness",
                "harness": "opencodev1",
                "model_class": "builder",
                "model_id": "gpt",
                "resolved_digest": "a" * 64,
                "bundle_digest": "b" * 64,
                "bootstrap_version_requirement": AGENT_BOOTSTRAPPER_VERSION_REQUIREMENT,
                "capabilities_json": ["harness:opencodev1"],
                "snippet_pins_json": [],
                "file_pins_json": [],
                "mcp_pins_json": [],
                "node_addendum_hash": None,
            }
        ],
    }
    count = await _clone_snapshots(_Session(), [snap], source_id=uuid.uuid4(), cloned_id=uuid.uuid4(), org_id=ORG)
    assert count == 1
    copied = [row for row in added if isinstance(row, SnapshotAgentPin)]
    assert len(copied) == 1
    assert copied[0].agent_version_id == VERSION_ID


async def test_graph_validator_validation_helpers_cover_empty_and_none_branches() -> None:
    from farna.core.graph_validator import _load_agent_versions_for_validation, _version_required_capabilities

    assert not await _load_agent_versions_for_validation(_FakeSession(), ORG, set())
    loaded = await _load_agent_versions_for_validation(_FakeSession(versions=[_version()]), None, {VERSION_ID})
    assert VERSION_ID in loaded
    loaded_with_org = await _load_agent_versions_for_validation(_FakeSession(versions=[_version()]), ORG, {VERSION_ID})
    assert VERSION_ID in loaded_with_org
    label, caps = _version_required_capabilities(None, None)
    assert label == "Agent version"
    assert not caps
    inline = _version(kind="inline_llm", harness=None, model_class=None, required_environment_capabilities=[], resolved_json={"requiredEnvironmentCapabilities": []})
    label2, caps2 = _version_required_capabilities(inline, None)
    assert label2 == f"Agent version '{VERSION_ID}'"
    assert not caps2
    pin_label, pin_caps = _version_required_capabilities(None, {"agent_version_id": str(VERSION_ID), "kind": "harness", "harness": None, "capabilities": []})
    assert pin_label == f"Agent version '{VERSION_ID}'"
    assert not pin_caps


async def test_graph_validator_agent_version_pins_handles_bad_shapes() -> None:
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins({"nodes": "bad"}, _FakeSession(), result)
    assert result.is_valid
    result2 = ValidationResult()
    await GraphValidator()._check_agent_version_pins({"nodes": ["not-a-dict", _node()]}, _FakeSession(), result2)
    assert result2.is_valid


async def test_graph_validator_effective_environment_profile_loads_live_versions_and_skips_missing() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    version = _version()
    pins_env = {
        "schemaVersion": 1,
        "leaves": {NODE_ID: {"effective_profile_id": str(profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64}},
    }
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    scalars = MagicMock()
    scalars.all.return_value = [version]
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=execute_result)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,
        result,
        environment_profile_pins_json=pins_env,
    )
    assert result.is_valid

    scalars.all.return_value = []
    missing_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        graph,
        session,
        missing_result,
        environment_profile_pins_json=pins_env,
    )
    assert missing_result.is_valid

    invalid_version_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        {"nodes": [_node(agent_version_id="bad")], "edges": []},
        session,
        invalid_version_result,
        environment_profile_pins_json=pins_env,
    )
    assert invalid_version_result.is_valid


async def test_graph_validator_effective_environment_profile_checks_live_agent_capabilities() -> None:
    profile = _profile(capabilities_json=[])
    pins_env = {
        "schemaVersion": 1,
        "leaves": {NODE_ID: {"effective_profile_id": str(profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64}},
    }
    agent = SimpleNamespace(id=AGENT_ID, name="Agent", required_environment_capabilities=["gpu"])
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    scalars = MagicMock()
    scalars.all.return_value = [agent]
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=execute_result)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        {"nodes": [{"id": NODE_ID, "node_type": "sandbox_agent", "agent_id": str(AGENT_ID)}], "edges": []},
        session,
        result,
        environment_profile_pins_json=pins_env,
    )
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in result.issues}


async def test_graph_validator_legacy_environment_profile_skips_missing_versions_and_agents() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    graph = {"nodes": [_node(agent_version_id=str(VERSION_ID))], "edges": []}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    scalars = MagicMock()
    scalars.all.return_value = []
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalars
    session.execute = AsyncMock(return_value=execute_result)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    assert result.is_valid

    agent_graph = {"nodes": [{"id": NODE_ID, "agent_id": str(uuid.uuid4())}], "edges": []}
    agent_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, agent_graph, session, agent_result)
    assert agent_result.is_valid

    invalid_version_graph = {"nodes": [_node(agent_version_id="bad")], "edges": []}
    invalid_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, invalid_version_graph, session, invalid_result)
    assert invalid_result.is_valid


async def test_graph_validator_frozen_environment_profile_checks_version_pin_capabilities() -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    profile = _profile(capabilities_json=["harness:opencodev1"])
    graph = {
        "nodes": [
            _node(agent_version_id=str(VERSION_ID)),
            {"id": "99999999-9999-4999-8999-999999999999", "node_type": "manual", "label": "other"},
        ],
        "edges": [],
    }
    pins = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "capabilities": ["harness:opencodev1", "gpu"],
            }
        }
    )
    snapshots = build_slot_snapshots(graph_json=graph, environment_profile=profile, conformance_agents=())
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile.id, graph, AsyncMock(), result, agent_pins_json=pins)
    finally:
        clear_run_binding_snapshot()
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in result.issues}


async def test_agent_version_pin_requires_uuid_node_id() -> None:
    session = _FakeSession(versions=[_version()])
    with pytest.raises(AgentVersionBindingError) as binding_exc:
        await validate_node_agent_version_bindings(session, [{"id": "not-a-uuid", "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}], ORG)
    assert binding_exc.value.error_code == NODE_AGENT_VERSION_INVALID
    with pytest.raises(AgentVersionBindingError) as mint_exc:
        _validate_agent_version_for_node({"id": "not-a-uuid", "node_type": "sandbox_agent"}, _version())
    assert mint_exc.value.error_code == NODE_AGENT_VERSION_INVALID
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [{"id": "not-a-uuid", "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}]},
        _FakeSession(),
        result,
    )
    assert NODE_AGENT_VERSION_INVALID in {issue.code for issue in result.issues}


async def test_template_subgraph_allows_schematic_node_ids() -> None:
    template_id = uuid.uuid4()
    sub_node = {"id": "n1", "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}
    template = SimpleNamespace(id=template_id, sub_pipeline_graph_json={"nodes": [sub_node], "edges": []})
    session = _FakeSession(versions=[_version()], templates=[template])
    live_nodes = [{"id": "22222222-2222-4222-8222-222222222222", "node_type": "composite", "composite_ref": str(template_id)}]
    await validate_node_agent_version_bindings(session, live_nodes, ORG)

    template_session = _FakeSession(versions=[_version()])
    await _validate_sub_graph_agent_versions(template_session, org_id=ORG, graph={"nodes": [sub_node], "edges": []})

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await _validate_sub_graph_agent_versions(
            _FakeSession(versions=[_version(status="draft")]),
            org_id=ORG,
            graph={"nodes": [sub_node], "edges": []},
        )
    assert "agent_version_not_published" in str(exc_info.value.detail)


async def test_validate_node_agent_version_bindings_accepts_pydantic_nodes() -> None:
    node = PipelineGraphNode.model_validate(_node(agent_version_id=str(VERSION_ID)))
    await validate_node_agent_version_bindings(_FakeSession(versions=[_version()]), [node], ORG)
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(_FakeSession(versions=[_version(status="draft")]), [node], ORG)
    assert exc_info.value.error_code == AGENT_VERSION_NOT_PUBLISHED


async def test_validate_node_agent_version_bindings_rejects_pydantic_node_type() -> None:
    agent_node = PipelineGraphNode.model_validate(
        {
            "id": NODE_ID,
            "node_type": "agent",
            "position": {"x": 0, "y": 0},
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(VERSION_ID),
        }
    )
    with pytest.raises(AgentVersionBindingError) as exc_info:
        await validate_node_agent_version_bindings(_FakeSession(versions=[_version()]), [agent_node], ORG)
    assert exc_info.value.error_code == AGENT_VERSION_KIND_MISMATCH


def test_agent_version_required_capabilities_prefers_resolved_model() -> None:
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    assert agent_version_required_capabilities(version) == ["harness:opencodev1", "gpu"]
    fallback = _version(resolved_json=None, required_environment_capabilities=["gpu"])
    assert agent_version_required_capabilities(fallback) == ["gpu"]
    empty = _version(resolved_json={}, required_environment_capabilities=None)
    assert not agent_version_required_capabilities(empty)


async def test_inherited_capability_blocks_mint_and_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    pipeline = _pipeline(environment_profile_id=profile.id)
    node = _node(agent_version_id=str(VERSION_ID))
    node["_resolved_environment_profile_id"] = str(profile.id)
    version = _version(
        required_environment_capabilities=["harness:opencodev1"],
        resolved_json={"requiredEnvironmentCapabilities": ["harness:opencodev1", "gpu"]},
    )
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.resolve_node_environment_profile_binding_for_mint", AsyncMock(return_value=True))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot._load_profiles_for_pins", AsyncMock(return_value={str(profile.id): profile}))
    monkeypatch.setattr("farna.db.crud.pipeline_snapshot.get_settings", lambda: SimpleNamespace(saq_run_timeout=3300))
    with pytest.raises(AgentVersionBindingError) as mint_exc:
        await _build_environment_profile_pins(_FakeSession(), pipeline, [node], agent_version_by_node={NODE_ID: version})
    assert mint_exc.value.error_code == AGENT_VERSION_CAPABILITY_MISMATCH

    pin = build_agent_pins_summary(
        {
            NODE_ID: {
                "node_id": NODE_ID,
                "agent_id": str(AGENT_ID),
                "agent_version_id": str(VERSION_ID),
                "kind": "harness",
                "harness": "opencodev1",
                "capabilities": ["harness:opencodev1", "gpu"],
            }
        }
    )
    env_pins = {"schemaVersion": 1, "leaves": {NODE_ID: {"effective_profile_id": str(profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64}}}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        {"nodes": [node], "edges": []},
        session,
        result,
        environment_profile_pins_json=env_pins,
        agent_pins_json=pin,
    )
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in result.issues}

    live_result = ValidationResult()
    live_session = AsyncMock()
    live_session.get = AsyncMock(return_value=profile)
    scalars = MagicMock()
    scalars.all.return_value = [version]
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalars
    live_session.execute = AsyncMock(return_value=execute_result)
    await GraphValidator()._check_environment_capabilities(profile.id, {"nodes": [node], "edges": []}, live_session, live_result)
    assert "ENV_MISSING_CAPABILITIES" in {issue.code for issue in live_result.issues}


def test_snapshot_detail_response_includes_agent_pins_json() -> None:
    snap = MagicMock()
    snap.id = uuid.uuid4()
    snap.pipeline_id = uuid.uuid4()
    snap.snapshot_version = 1
    snap.tag = None
    snap.notes = None
    snap.created_at = None
    snap.account_id = None
    snap.version_kind = "run"
    snap.created_kind = "run"
    snap.draft = False
    snap.channel = "none"
    snap.graph_json = {"nodes": [], "edges": []}
    snap.connector_bindings_json = []
    snap.schema_pins_json = []
    snap.prompt_pins_json = []
    snap.model_backend_pins_json = []
    snap.environment_profile_pins_json = None
    snap.agent_pins_json = {"schemaVersion": 1, "nodes": {NODE_ID: {"agent_version_id": str(VERSION_ID)}}}
    snap.default_autonomy_level = "manual_approval"
    snap.max_autonomy_level = None
    snap.run_context_defaults = {}
    snap.environment_profile_id = None
    detail = _snapshot_to_detail_response(snap)
    assert detail.agent_pins_json == snap.agent_pins_json

    legacy = MagicMock()
    for attr in (
        "id",
        "pipeline_id",
        "snapshot_version",
        "tag",
        "notes",
        "created_at",
        "account_id",
        "version_kind",
        "created_kind",
        "draft",
        "channel",
        "graph_json",
        "connector_bindings_json",
        "schema_pins_json",
        "prompt_pins_json",
        "model_backend_pins_json",
        "environment_profile_pins_json",
        "default_autonomy_level",
        "max_autonomy_level",
        "run_context_defaults",
        "environment_profile_id",
    ):
        setattr(legacy, attr, getattr(snap, attr))
    legacy.agent_pins_json = None
    legacy_detail = _snapshot_to_detail_response(legacy)
    assert legacy_detail.agent_pins_json is None
    coerced = SnapshotDetailResponse(
        id=snap.id,
        pipeline_id=snap.pipeline_id,
        snapshot_version=1,
        tag=None,
        notes=None,
        created_at=None,
        graph_json={},
        agent_pins_json=["not-a-dict"],
    )
    assert coerced.agent_pins_json is None


def test_node_patch_model_can_set_and_clear_agent_version_id() -> None:
    node_id = uuid.UUID(NODE_ID)
    stored = [_node()]
    set_graph = _build_node_patch_graph(
        stored,
        [],
        node_id=node_id,
        patch=PipelineGraphNodePatch.model_validate({"agent_version_id": str(VERSION_ID)}),
    )
    assert str(set_graph.nodes[0].agent_version_id) == str(VERSION_ID)
    clear_graph = _build_node_patch_graph(
        [set_graph.nodes[0].model_dump(mode="json")],
        [],
        node_id=node_id,
        patch=PipelineGraphNodePatch.model_validate({"agent_version_id": None}),
    )
    assert clear_graph.nodes[0].agent_version_id is None


class _StrictVersionSession:
    def __init__(
        self,
        *,
        versions: list[Any] | None = None,
        agents: list[Any] | None = None,
        profile: Any = None,
    ) -> None:
        self.versions = list(versions or [])
        self.agents = list(agents or [])
        self.profile = profile
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def get(self, model: Any, ident: Any) -> Any:
        return self.profile

    async def execute(self, statement: Any) -> _Rows:
        sql = str(statement)
        params = dict(statement.compile().params)
        self.queries.append((sql, params))
        requested: set[Any] = set()
        for value in params.values():
            if isinstance(value, (set, list, tuple)):
                requested.update(item for item in value if isinstance(item, uuid.UUID))
            elif isinstance(value, uuid.UUID):
                requested.add(value)
        if "agent_versions" in sql:
            rows = [row for row in self.versions if getattr(row, "id", None) in requested]
        elif "FROM agents" in sql:
            rows = [row for row in self.agents if getattr(row, "id", None) in requested]
        else:
            rows = []
        return _Rows(rows)


async def test_load_agent_versions_strict_query_shapes() -> None:
    from farna.core.graph_validator import _load_agent_versions_for_validation

    version = _version()
    session = _StrictVersionSession(versions=[version, SimpleNamespace()])
    loaded = await _load_agent_versions_for_validation(session, ORG, {VERSION_ID})
    assert loaded == {VERSION_ID: version}
    sql, params = session.queries[0]
    assert "FROM agent_versions" in sql
    assert "agent_versions.id IN" in sql
    assert "agent_versions.organisation_id =" in sql
    assert "agent_versions.organisation_id !=" not in sql
    assert ORG in params.values()

    no_org = _StrictVersionSession(versions=[version])
    loaded_no_org = await _load_agent_versions_for_validation(no_org, None, {VERSION_ID})
    assert VERSION_ID in loaded_no_org
    assert "WHERE agent_versions.organisation_id" not in no_org.queries[0][0]

    empty = _StrictVersionSession()
    assert not await _load_agent_versions_for_validation(empty, ORG, set())
    assert not empty.queries


def test_version_required_capabilities_harness_matrix() -> None:
    from farna.core.graph_validator import _version_required_capabilities

    harness_pin = {"agent_version_id": str(VERSION_ID), "kind": "harness", "harness": "opencodev1", "capabilities": ["gpu"]}
    pin_label, pin_caps = _version_required_capabilities(None, harness_pin)
    assert pin_label == f"Agent version '{VERSION_ID}'"
    assert pin_caps == ["gpu", "harness:opencodev1"]
    inline_pin = {"agent_version_id": str(VERSION_ID), "kind": "inline_llm", "harness": "opencodev1", "capabilities": []}
    _, inline_pin_caps = _version_required_capabilities(None, inline_pin)
    assert inline_pin_caps == []

    harness_version = _version(
        kind="harness",
        harness="opencodev1",
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    label, caps = _version_required_capabilities(harness_version, None)
    assert label == f"Agent version '{VERSION_ID}'"
    assert caps == ["gpu", "harness:opencodev1"]
    inline_version = _version(
        kind="inline_llm",
        harness="opencodev1",
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    _, inline_caps = _version_required_capabilities(inline_version, None)
    assert inline_caps == ["gpu"]


def test_capability_helpers_report_node_id_and_message() -> None:
    from farna.core.graph_validator import _check_agent_capabilities, _check_required_capabilities

    profile = _profile(name="prof")
    result = ValidationResult()
    _check_required_capabilities("Agent version 'v'", ["gpu"], profile, set(), result, node_id="n1")
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [("ENV_MISSING_CAPABILITIES", "Agent version 'v' requires capabilities ['gpu'] not declared by EnvironmentProfile 'prof'", "n1")]
    agent_result = ValidationResult()
    _check_agent_capabilities(
        SimpleNamespace(name="A", required_environment_capabilities=["gpu"]),
        profile,
        set(),
        agent_result,
        node_id="n2",
    )
    assert [(i.code, i.message, i.node_id) for i in agent_result.issues] == [("ENV_MISSING_CAPABILITIES", "Agent 'A' requires capabilities ['gpu'] not declared by EnvironmentProfile 'prof'", "n2")]


async def test_agent_version_pins_main_loop_errors_and_live_branch() -> None:
    validator = GraphValidator()
    draft = _version(status="draft", kind="inline_llm", harness=None, model_class=None)
    version_file_id = draft.id
    graph = {
        "nodes": [
            {"id": NODE_ID, "node_type": "manual", "agent_version_id": str(VERSION_ID)},
            {"id": NODE_ID, "node_type": "sandbox_agent", "agent_version_id": "bad"},
            {"id": "not-a-uuid", "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)},
            {**_node(agent_version_id=str(version_file_id))},
        ]
    }
    result = ValidationResult()
    await validator._check_agent_version_pins(graph, _StrictVersionSession(versions=[draft]), result)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (NODE_AGENT_VERSION_INVALID, f"Node '{NODE_ID}' declares agent_version_id, which is only allowed on sandbox_agent and agent nodes", NODE_ID),
        (NODE_AGENT_VERSION_INVALID, f"Node '{NODE_ID}' has an invalid agent_version_id value", NODE_ID),
        (NODE_AGENT_VERSION_INVALID, "Node 'not-a-uuid' must have a UUID id when agent_version_id is pinned", "not-a-uuid"),
        (AGENT_VERSION_NOT_PUBLISHED, f"Node '{NODE_ID}' agent_version_id '{version_file_id}' is 'draft', not published", NODE_ID),
        (AGENT_VERSION_KIND_MISMATCH, f"Node '{NODE_ID}' agent_version_id '{version_file_id}' has kind 'inline_llm', incompatible with node type 'sandbox_agent'", NODE_ID),
    ]


async def test_agent_version_pins_snapshot_loop_error_matrix() -> None:
    validator = GraphValidator()
    missing_node = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    mismatch_node = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    pins = build_agent_pins_summary(
        {
            mismatch_node: {
                "agent_version_id": str(uuid.uuid4()),
                "kind": "inline_llm",
                "agent_id": str(uuid.uuid4()),
            }
        }
    )
    graph = {
        "nodes": [
            {"id": missing_node, "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)},
            {"id": mismatch_node, "node_type": "sandbox_agent", "agent_id": str(AGENT_ID), "agent_version_id": str(VERSION_ID)},
        ]
    }
    result = ValidationResult()
    await validator._check_agent_version_pins(graph, _StrictVersionSession(), result, agent_pins_json=pins)
    pin_entry = pins["nodes"][mismatch_node]
    assert [(i.code, i.node_id) for i in result.issues] == [
        (AGENT_VERSION_PIN_MISSING, missing_node),
        (AGENT_VERSION_PIN_MISMATCH, mismatch_node),
        (AGENT_VERSION_KIND_MISMATCH, mismatch_node),
        (AGENT_VERSION_AGENT_MISMATCH, mismatch_node),
    ]
    mismatch_issue = result.issues[1]
    assert mismatch_issue.message == (f"Node '{mismatch_node}' agent_version_id '{VERSION_ID}' does not match the snapshot pin '{pin_entry['agent_version_id']}'")
    kind_issue = result.issues[2]
    assert kind_issue.message == (f"Node '{mismatch_node}' pins agent version kind 'inline_llm', incompatible with node type 'sandbox_agent'")
    agent_issue = result.issues[3]
    assert agent_issue.message == (f"Node '{mismatch_node}' agent_id '{AGENT_ID}' does not match the snapshot pin agent '{pin_entry['agent_id']}'")


async def test_agent_version_pins_live_loop_error_matrix() -> None:
    validator = GraphValidator()
    missing_node = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaab"
    harness_id = uuid.uuid4()
    agent_mismatch_id = uuid.uuid4()
    draft_id = uuid.uuid4()
    model_mismatch_id = uuid.uuid4()
    versions = [
        _version(id=harness_id, kind="harness", harness=None, model_class=None),
        _version(id=agent_mismatch_id, kind="harness", harness="opencodev1", model_class="builder", agent_id=uuid.uuid4()),
        _version(id=draft_id, status="draft", kind="inline_llm", harness=None, model_class=None),
        _version(id=model_mismatch_id, kind="harness", harness="opencodev1", model_class="builder", agent_id=AGENT_ID),
    ]
    graph = {
        "nodes": [
            {"id": missing_node, "node_type": "sandbox_agent", "agent_version_id": str(uuid.uuid4())},
            {"id": NODE_ID, "node_type": "sandbox_agent", "agent_version_id": str(agent_mismatch_id), "agent_id": str(AGENT_ID)},
            {"id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "node_type": "agent", "agent_version_id": str(draft_id)},
            {"id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "node_type": "sandbox_agent", "agent_version_id": str(model_mismatch_id), "agent_id": str(AGENT_ID), "model_class": "reviewer"},
        ]
    }
    result = ValidationResult()
    await validator._check_agent_version_pins(graph, _StrictVersionSession(versions=versions), result)
    by_code = {(i.code, i.node_id): i for i in result.issues}
    assert (AGENT_VERSION_NOT_FOUND, missing_node) in by_code
    assert by_code[(AGENT_VERSION_NOT_FOUND, missing_node)].message == (f"Node '{missing_node}' agent_version_id '{graph['nodes'][0]['agent_version_id']}' does not resolve to an agent version in this organisation")
    assert by_code[(AGENT_VERSION_AGENT_MISMATCH, NODE_ID)].message == (f"Node '{NODE_ID}' agent_id '{AGENT_ID}' does not match pinned version agent '{versions[1].agent_id}'")
    assert (AGENT_VERSION_NOT_PUBLISHED, "cccccccc-cccc-4ccc-8ccc-cccccccccccc") in by_code
    model_mismatch_node = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    assert by_code[(AGENT_VERSION_MODEL_CLASS_MISMATCH, model_mismatch_node)].message == (f"Node '{model_mismatch_node}' model_class 'reviewer' conflicts with pinned version model class 'builder'")
    assert result.issues[0].code == AGENT_VERSION_NOT_FOUND


async def test_effective_profile_version_pin_capability_matrix() -> None:
    from farna.core.graph_validator import _load_agent_versions_for_validation

    profile = _profile(capabilities_json=["harness:opencodev1"])
    live_id = uuid.uuid4()
    version = _version(
        id=live_id,
        kind="harness",
        harness="opencodev1",
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    pins_env = {"leaves": {NODE_ID: {"effective_profile_id": str(profile.id), "scope_source": "node", "profile_runtime_digest": "a" * 64}}}
    graph = {
        "nodes": [
            {"id": "skip-me", "node_type": "sandbox_agent", "agent_version_id": "bad"},
            {"id": NODE_ID, "node_type": "sandbox_agent", "agent_version_id": str(live_id)},
        ]
    }
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    session.execute = AsyncMock(return_value=_Rows([version]))
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(None, graph, session, result, environment_profile_pins_json=pins_env)
    cap_issues = [i for i in result.issues if i.code == "ENV_MISSING_CAPABILITIES"]
    assert len(cap_issues) == 1
    assert cap_issues[0].node_id == NODE_ID
    assert cap_issues[0].message == (f"Agent version '{live_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'")

    pin_harness = {
        NODE_ID: {
            "node_id": NODE_ID,
            "agent_id": str(AGENT_ID),
            "agent_version_id": str(live_id),
            "kind": "harness",
            "harness": "opencodev1",
            "capabilities": ["gpu"],
        }
    }
    pin_graph = {"nodes": [_node(agent_version_id=str(live_id))]}
    pin_session = AsyncMock()
    pin_session.get = AsyncMock(return_value=profile)
    pin_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(
        None,
        pin_graph,
        pin_session,
        pin_result,
        environment_profile_pins_json=pins_env,
        agent_pins_json=build_agent_pins_summary(pin_harness),
    )
    pin_cap_issues = [i for i in pin_result.issues if i.code == "ENV_MISSING_CAPABILITIES"]
    assert len(pin_cap_issues) == 1
    assert pin_cap_issues[0].message == (f"Agent version '{live_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'")

    class _RecordingLoader:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, Any]] = []

        async def __call__(self, sess: Any, org_id: Any, ids: Any) -> dict[Any, Any]:
            self.calls.append((org_id, ids))
            return {v.id: v for v in [version]}

    loader = _RecordingLoader()
    original = __import__("farna.core.graph_validator", fromlist=["_load_agent_versions_for_validation"])._load_agent_versions_for_validation
    import farna.core.graph_validator as gv

    gv._load_agent_versions_for_validation = loader  # type: ignore[assignment]
    try:
        org_result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(None, graph, session, org_result, environment_profile_pins_json=pins_env, org_id=ORG)
        assert loader.calls
        assert loader.calls[0] == (ORG, {live_id})
    finally:
        gv._load_agent_versions_for_validation = original  # type: ignore[assignment]
    assert _load_agent_versions_for_validation is original


async def test_legacy_version_pin_capability_matrix() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    live_id = uuid.uuid4()
    version = _version(
        id=live_id,
        kind="harness",
        harness="opencodev1",
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    missing_agent_node = {"id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "node_type": "sandbox_agent"}
    versioned_node = {
        "id": NODE_ID,
        "node_type": "sandbox_agent",
        "agent_version_id": str(live_id),
        "agent_id": str(AGENT_ID),
    }
    graph = {"nodes": [versioned_node, missing_agent_node, {"id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", "agent_id": "bad"}]}
    session = AsyncMock()
    session.get = AsyncMock(return_value=profile)
    session.execute = AsyncMock(return_value=_Rows([version]))
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    cap_issues = [i for i in result.issues if i.code == "ENV_MISSING_CAPABILITIES"]
    assert len(cap_issues) == 1
    assert cap_issues[0].node_id == NODE_ID

    agent = SimpleNamespace(id=AGENT_ID, name="Agent", required_environment_capabilities=["gpu"])
    agent_graph = {
        "nodes": [
            {"id": "ffffffff-ffff-4fff-8fff-ffffffffffff", "agent_version_id": str(live_id), "agent_id": str(AGENT_ID)},
            {"id": "11111111-1111-4111-8111-111111111113", "agent_id": str(AGENT_ID)},
        ]
    }
    agent_session = AsyncMock()
    agent_session.get = AsyncMock(return_value=profile)
    agent_session.execute = AsyncMock(return_value=_Rows([agent]))
    agent_result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, agent_graph, agent_session, agent_result)
    agent_caps = [i for i in agent_result.issues if i.code == "ENV_MISSING_CAPABILITIES"]
    assert len(agent_caps) == 1
    assert agent_caps[0].node_id is None


async def test_validate_entrypoints_thread_agent_pins_json(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = GraphValidator()
    captured: dict[str, Any] = {}
    env_captured: dict[str, Any] = {}

    async def capture_pins(graph_json: Any, session: Any, result: Any, **kwargs: Any) -> None:
        captured.clear()
        captured.update({"graph_json": graph_json, "session": session, "result": result, **kwargs})

    async def capture_env(environment_profile_id: Any, graph_json: Any, session: Any, result: Any, **kwargs: Any) -> None:
        env_captured.clear()
        env_captured.update(
            {
                "environment_profile_id": environment_profile_id,
                "graph_json": graph_json,
                "session": session,
                "result": result,
                **kwargs,
            }
        )

    monkeypatch.setattr(validator, "_check_agent_version_pins", capture_pins)
    monkeypatch.setattr(validator, "_check_connector_bindings", AsyncMock())
    monkeypatch.setattr(validator, "_check_model_backends", AsyncMock())
    monkeypatch.setattr(validator, "_check_environment_capabilities", capture_env)
    monkeypatch.setattr(validator, "_check_unknown_graph_fields", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_topology", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_edges", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_ports", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_sandbox_agent_config", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_node_idempotent", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_failure_and_retry", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_parallel_run_context_writes", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_schema_compatibility", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_guardrail_caps", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_guardrail_correction_bindings", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_hitl_review_descriptions", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_hitl_review_subject_paths", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_hitl_review_response_contracts", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_hitl_on_reject", lambda *a, **k: None)
    monkeypatch.setattr(validator, "_check_schema_compatibility_deep", AsyncMock())
    monkeypatch.setattr(validator, "_check_input_schema_compatibility", AsyncMock())
    monkeypatch.setattr(validator, "_check_node_send_budget_bindings", AsyncMock())
    monkeypatch.setattr(validator, "_check_composite_nodes", AsyncMock())
    monkeypatch.setattr(validator, "_check_parameter_references", AsyncMock())
    monkeypatch.setattr("farna.core.graph_validator._load_bound_sandbox_agent_commands", AsyncMock(return_value={}))

    pins = {"nodes": {}}
    snapshot = SimpleNamespace(
        graph_json={"nodes": []},
        connector_bindings_json=[],
        model_backend_pins_json=[],
        environment_profile_id=None,
        environment_profile_pins_json=None,
        agent_pins_json=pins,
        pipeline_id=uuid.uuid4(),
        organisation_id=ORG,
    )
    await validator.validate(snapshot, "session-sentinel")  # type: ignore[arg-type]
    assert captured["graph_json"] == snapshot.graph_json
    assert captured["session"] == "session-sentinel"
    assert isinstance(captured["result"], ValidationResult)
    assert captured["agent_pins_json"] == pins
    assert captured["org_id"] == ORG
    assert env_captured["graph_json"] == snapshot.graph_json
    assert env_captured["agent_pins_json"] == pins

    definition = {"nodes": []}
    await validator.validate_definition(
        definition,
        "session-sentinel",  # type: ignore[arg-type]
        connector_bindings=[],
        model_backend_pins=[],
        agent_pins_json=pins,
        org_id=ORG,
    )
    assert captured["graph_json"] == definition
    assert captured["session"] == "session-sentinel"
    assert isinstance(captured["result"], ValidationResult)
    assert captured["agent_pins_json"] == pins
    assert captured["org_id"] == ORG
    assert env_captured["graph_json"] == definition
    assert env_captured["agent_pins_json"] == pins

    run_validator = GraphValidator()
    for name in (
        "_check_topology",
        "_check_sandbox_agent_config",
        "_check_node_idempotent",
        "_check_failure_and_retry",
        "_check_edges",
        "_check_ports",
        "_check_parallel_run_context_writes",
        "_check_unknown_graph_fields",
    ):
        monkeypatch.setattr(run_validator, name, lambda *a, **k: None)
    for name in (
        "_check_schema_compatibility_deep",
        "_check_input_schema_compatibility",
        "_check_node_send_budget_bindings",
        "_check_connector_bindings",
        "_check_model_backends",
        "_check_composite_nodes",
        "_check_parameter_references",
    ):
        monkeypatch.setattr(run_validator, name, AsyncMock())
    monkeypatch.setattr(run_validator, "_check_environment_capabilities", capture_env)
    monkeypatch.setattr(run_validator, "_check_agent_version_pins", capture_pins)
    await run_validator.validate_for_run(snapshot, {}, "session-sentinel")  # type: ignore[arg-type]
    assert captured["graph_json"] == snapshot.graph_json
    assert captured["session"] == "session-sentinel"
    assert isinstance(captured["result"], ValidationResult)
    assert captured["agent_pins_json"] == pins
    assert captured["org_id"] == ORG
    assert env_captured["graph_json"] == snapshot.graph_json
    assert env_captured["agent_pins_json"] == pins


async def test_load_agent_versions_selects_agent_version_columns_and_skips_idless_rows() -> None:
    from farna.core.graph_validator import _load_agent_versions_for_validation

    version = _version()
    session = _StrictVersionSession(versions=[version])
    loaded = await _load_agent_versions_for_validation(session, ORG, {VERSION_ID})
    assert loaded == {VERSION_ID: version}
    assert session.queries[0][0].startswith("SELECT agent_versions.")

    class _IdlessSession:
        async def execute(self, statement: Any) -> _Rows:
            return _Rows([SimpleNamespace()])

    assert not await _load_agent_versions_for_validation(_IdlessSession(), ORG, {VERSION_ID})


async def test_agent_version_pins_skips_non_dict_and_unpinned_nodes_without_stopping() -> None:
    validator = GraphValidator()
    non_dict_result = ValidationResult()
    await validator._check_agent_version_pins([], _StrictVersionSession(), non_dict_result)  # type: ignore[arg-type]
    assert not non_dict_result.issues

    graph = {
        "nodes": [
            "not-a-node",
            {"id": "unpinned", "node_type": "manual"},
            {"id": NODE_ID, "node_type": "manual", "agent_version_id": str(VERSION_ID)},
        ]
    }
    result = ValidationResult()
    await validator._check_agent_version_pins(graph, _StrictVersionSession(), result)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            NODE_AGENT_VERSION_INVALID,
            f"Node '{NODE_ID}' declares agent_version_id, which is only allowed on sandbox_agent and agent nodes",
            NODE_ID,
        )
    ]


async def test_agent_version_pins_snapshot_missing_message_and_matching_agent_id() -> None:
    validator = GraphValidator()
    missing_node = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    pins = build_agent_pins_summary({})
    result = ValidationResult()
    graph = {"nodes": [{"id": missing_node, "node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}]}
    await validator._check_agent_version_pins(graph, _StrictVersionSession(), result, agent_pins_json=pins)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            AGENT_VERSION_PIN_MISSING,
            f"Node '{missing_node}' pins agent_version_id '{VERSION_ID}' but the snapshot has no agent pin for it",
            missing_node,
        )
    ]

    version = _version(id=uuid.uuid4(), agent_id=AGENT_ID)
    live_result = ValidationResult()
    live_graph = {"nodes": [_node(agent_version_id=str(version.id), agent_id=str(version.agent_id))]}
    await validator._check_agent_version_pins(live_graph, _StrictVersionSession(versions=[version]), live_result)
    assert not live_result.issues


async def test_agent_version_pins_threads_org_to_version_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.graph_validator as gv

    calls: list[tuple[Any, Any, Any]] = []

    async def loader(session: Any, org_id: Any, ids: Any) -> dict[Any, Any]:
        calls.append((session, org_id, ids))
        return {}

    monkeypatch.setattr(gv, "_load_agent_versions_for_validation", loader)
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(VERSION_ID))]},
        "session-sentinel",  # type: ignore[arg-type]
        result,
        org_id=ORG,
    )
    assert calls == [("session-sentinel", ORG, {VERSION_ID})]
    assert result.issues[0].code == AGENT_VERSION_NOT_FOUND


async def test_agent_version_pins_harness_error_messages_and_node_ids() -> None:
    version_id = uuid.uuid4()
    version = _version(id=version_id, kind="harness", harness=None, model_class=None)
    result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(version_id))]},
        _StrictVersionSession(versions=[version]),
        result,
    )
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"Node '{NODE_ID}' pinned harness version '{version_id}' has no harness target (supported: claudecode, opencode, opencodev1)",
            NODE_ID,
        ),
    ]

    missing_model_class = _version(id=version_id, kind="harness", harness="opencodev1", model_class=None)
    missing_result = ValidationResult()
    await GraphValidator()._check_agent_version_pins(
        {"nodes": [_node(agent_version_id=str(version_id))]},
        _StrictVersionSession(versions=[missing_model_class]),
        missing_result,
    )
    assert [(i.code, i.message, i.node_id) for i in missing_result.issues] == [
        (
            AGENT_VERSION_MODEL_CLASS_MISSING,
            f"Node '{NODE_ID}' pinned harness version '{version_id}' has no model class",
            NODE_ID,
        ),
    ]


async def test_effective_profile_agent_pin_node_key_and_pin_lookup() -> None:
    profile = _profile(capabilities_json=[])
    bound_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    pins = build_agent_pins_summary({"None": {"agent_version_id": str(uuid.uuid4()), "kind": "inline_llm", "capabilities": ["gpu"]}})
    graph = {
        "nodes": [
            {"id": bound_id, "node_type": "sandbox_agent", "environment_profile_id": str(profile.id)},
            {"node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)},
        ]
    }
    session = _StrictVersionSession(profile=profile)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result, agent_pins_json=pins)
    assert not result.issues


async def test_effective_profile_capabilities_continue_across_default_nodes() -> None:
    profile = _profile(capabilities_json=[])
    bound_id = "44444444-4444-4444-8444-444444444440"
    node_c = "44444444-4444-4444-8444-444444444441"
    node_a = "44444444-4444-4444-8444-444444444442"
    node_b = "44444444-4444-4444-8444-444444444443"
    version_id = uuid.uuid4()
    version = _version(
        id=version_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    agent = SimpleNamespace(id=uuid.uuid4(), name="Capability Agent", required_environment_capabilities=["gpu"])
    graph = {
        "nodes": [
            {"id": bound_id, "node_type": "sandbox_agent", "environment_profile_id": str(profile.id)},
            {"id": node_c, "node_type": "sandbox_agent", "agent_version_id": str(uuid.uuid4())},
            {"id": node_a, "node_type": "sandbox_agent", "agent_version_id": str(version_id)},
            {"id": node_b, "node_type": "sandbox_agent", "agent_id": str(agent.id)},
        ]
    }
    session = _StrictVersionSession(profile=profile, versions=[version], agents=[agent])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    cap_issues = [i for i in result.issues if i.code == "ENV_MISSING_CAPABILITIES"]
    assert [(i.code, i.message, i.node_id) for i in cap_issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent version '{version_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            node_a,
        ),
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent 'Capability Agent' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            None,
        ),
    ]


async def test_legacy_profile_version_capabilities_message_and_org_query() -> None:
    profile = _profile(capabilities_json=[])
    version_id = uuid.uuid4()
    version = _version(
        id=version_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    agent = SimpleNamespace(id=AGENT_ID, name="Legacy Agent", required_environment_capabilities=["gpu"])
    graph = {"nodes": [_node(agent_version_id=str(version_id), agent_id=str(AGENT_ID))]}
    session = _StrictVersionSession(profile=profile, versions=[version], agents=[agent])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result, org_id=ORG)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent version '{version_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            NODE_ID,
        )
    ]
    version_queries = [sql for sql, _ in session.queries if "agent_versions" in sql]
    assert version_queries
    assert "agent_versions.organisation_id =" in version_queries[0]


async def test_legacy_profile_version_error_without_node_id() -> None:
    profile = _profile(capabilities_json=[])
    version_id = uuid.uuid4()
    version = _version(
        id=version_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    graph = {"nodes": [{"node_type": "sandbox_agent", "agent_version_id": str(version_id)}]}
    session = _StrictVersionSession(profile=profile, versions=[version])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent version '{version_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            None,
        )
    ]


async def test_legacy_profile_missing_node_id_does_not_lookup_none_pin() -> None:
    profile = _profile(capabilities_json=[])
    pins = build_agent_pins_summary({"None": {"agent_version_id": str(VERSION_ID), "kind": "inline_llm", "capabilities": ["gpu"]}})
    graph = {"nodes": [{"node_type": "sandbox_agent", "agent_version_id": str(VERSION_ID)}]}
    session = _StrictVersionSession(profile=profile)
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result, agent_pins_json=pins)
    assert not result.issues


async def test_legacy_profile_agent_query_skips_versioned_node_agents() -> None:
    profile = _profile(capabilities_json=["gpu", "harness:opencodev1"])
    version_id = uuid.uuid4()
    version_agent_id = uuid.uuid4()
    version = _version(id=version_id, agent_id=version_agent_id)
    plain_agent_id = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": NODE_ID,
                "node_type": "sandbox_agent",
                "agent_version_id": str(version_id),
                "agent_id": str(version_agent_id),
            },
            {
                "id": "55555555-5555-4555-8555-555555555555",
                "node_type": "sandbox_agent",
                "agent_id": str(plain_agent_id),
            },
        ]
    }
    session = _StrictVersionSession(profile=profile, versions=[version], agents=[])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    agent_queries = [(sql, params) for sql, params in session.queries if "FROM agents" in sql]
    assert len(agent_queries) == 1
    requested: set[Any] = set()
    for value in agent_queries[0][1].values():
        if isinstance(value, (list, tuple, set)):
            requested.update(item for item in value if isinstance(item, uuid.UUID))
        elif isinstance(value, uuid.UUID):
            requested.add(value)
    assert requested == {plain_agent_id}


async def test_legacy_profile_skips_agent_rows_without_id() -> None:
    profile = _profile(capabilities_json=["harness:opencodev1"])
    agent_id = uuid.uuid4()

    class _IdlessAgentSession:
        async def get(self, model: Any, ident: Any) -> Any:
            return profile

        async def execute(self, statement: Any) -> _Rows:
            if "FROM agents" in str(statement):
                return _Rows([SimpleNamespace()])
            return _Rows([])

    graph = {"nodes": [{"id": NODE_ID, "node_type": "sandbox_agent", "agent_id": str(agent_id)}]}
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, _IdlessAgentSession(), result)  # type: ignore[arg-type]
    assert not result.issues


async def test_legacy_profile_dedupes_agent_capabilities_and_continues_after_invalid() -> None:
    profile = _profile(capabilities_json=[])
    agent = SimpleNamespace(id=AGENT_ID, name="Dup Agent", required_environment_capabilities=["gpu"])
    graph = {
        "nodes": [
            {"id": "66666666-6666-4666-8666-666666666661", "node_type": "sandbox_agent", "agent_id": "bad"},
            {"id": "66666666-6666-4666-8666-666666666662", "node_type": "sandbox_agent", "agent_id": str(AGENT_ID)},
            {"id": "66666666-6666-4666-8666-666666666663", "node_type": "sandbox_agent", "agent_id": str(AGENT_ID)},
        ]
    }
    session = _StrictVersionSession(profile=profile, agents=[agent])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent 'Dup Agent' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            None,
        )
    ]


async def test_legacy_profile_unresolved_version_skips_agent_capability_check() -> None:
    profile = _profile(capabilities_json=[])
    agent = SimpleNamespace(id=AGENT_ID, name="Ignored Agent", required_environment_capabilities=["gpu"])
    graph = {
        "nodes": [
            {
                "id": NODE_ID,
                "node_type": "sandbox_agent",
                "agent_version_id": str(uuid.uuid4()),
                "agent_id": str(AGENT_ID),
            }
        ]
    }
    session = _StrictVersionSession(profile=profile, agents=[agent])
    result = ValidationResult()
    await GraphValidator()._check_environment_capabilities(profile.id, graph, session, result)
    assert not result.issues


def test_unknown_graph_fields_allow_agent_version_id_on_node() -> None:
    result = ValidationResult()
    GraphValidator._check_unknown_graph_fields({"nodes": [{"id": NODE_ID, "agent_version_id": str(VERSION_ID)}]}, result)
    assert not result.issues


async def test_legacy_frozen_profile_unresolved_version_skips_conformance_agent_error() -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    profile = _profile(capabilities_json=[])
    agent_id = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": NODE_ID,
                "node_type": "sandbox_agent",
                "agent_version_id": str(uuid.uuid4()),
                "agent_id": str(agent_id),
            }
        ]
    }
    snapshots = build_slot_snapshots(
        graph_json=graph,
        environment_profile=profile,
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "name": "Frozen Agent",
                "present": True,
                "required_environment_capabilities": ["gpu"],
            },
        ),
    )
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(profile.id, graph, _StrictVersionSession(), result)
    finally:
        clear_run_binding_snapshot()
    assert not result.issues


async def test_legacy_frozen_profile_version_error_skips_conformance_agent_error() -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    profile = _profile(capabilities_json=[])
    version_id = uuid.uuid4()
    version = _version(
        id=version_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    agent_id = uuid.uuid4()
    graph = {
        "nodes": [
            {
                "id": NODE_ID,
                "node_type": "sandbox_agent",
                "agent_version_id": str(version_id),
                "agent_id": str(agent_id),
            }
        ]
    }
    snapshots = build_slot_snapshots(
        graph_json=graph,
        environment_profile=profile,
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "name": "Frozen Agent",
                "present": True,
                "required_environment_capabilities": ["gpu"],
            },
        ),
    )
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(
            profile.id,
            graph,
            _StrictVersionSession(versions=[version]),
            result,
        )
    finally:
        clear_run_binding_snapshot()
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent version '{version_id}' requires capabilities ['gpu'] not declared by EnvironmentProfile '{profile.name}'",
            NODE_ID,
        )
    ]


async def test_legacy_frozen_profile_continues_past_versioned_node_to_conformance_agent() -> None:
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    profile = _profile(capabilities_json=["gpu"])
    version_id = uuid.uuid4()
    version = _version(
        id=version_id,
        kind="inline_llm",
        harness=None,
        model_class=None,
        required_environment_capabilities=["gpu"],
        resolved_json={"requiredEnvironmentCapabilities": ["gpu"]},
    )
    agent_id = uuid.uuid4()
    graph = {
        "nodes": [
            {"id": NODE_ID, "node_type": "sandbox_agent", "agent_version_id": str(version_id)},
            {
                "id": "77777777-7777-4777-8777-777777777777",
                "node_type": "sandbox_agent",
                "agent_id": str(agent_id),
            },
        ]
    }
    snapshots = build_slot_snapshots(
        graph_json=graph,
        environment_profile=profile,
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "name": "Frozen Agent",
                "present": True,
                "required_environment_capabilities": ["needs_x"],
            },
        ),
    )
    set_run_binding_snapshot(snapshots, run_id=uuid.uuid4())
    try:
        result = ValidationResult()
        await GraphValidator()._check_environment_capabilities(
            profile.id,
            graph,
            _StrictVersionSession(versions=[version]),
            result,
        )
    finally:
        clear_run_binding_snapshot()
    assert [(i.code, i.message, i.node_id) for i in result.issues] == [
        (
            "ENV_MISSING_CAPABILITIES",
            f"Agent 'Frozen Agent' requires capabilities ['needs_x'] not declared by EnvironmentProfile '{profile.name}'",
            None,
        )
    ]
