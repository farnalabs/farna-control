from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from typing import Any

from farna.connectors.credential_issuance import (
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    UNPINNED_AGENT_VERSION,
)
from farna.db.crud.pipeline_snapshot import (
    _build_agent_pin_entries,
    _build_connector_bindings,
    _SnapshotSource,
)

ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
PIPELINE = uuid.UUID("22222222-2222-4222-8222-222222222222")
AGENT = uuid.UUID("33333333-3333-4333-8333-333333333333")
VERSION = uuid.UUID("44444444-4444-4444-8444-444444444444")
CONNECTOR = uuid.UUID("55555555-5555-4555-8555-555555555555")
NODE = "66666666-6666-4666-8666-666666666666"
CONNECTOR_NODE = "77777777-7777-4777-8777-777777777777"


def _pipeline() -> SimpleNamespace:
    return SimpleNamespace(id=PIPELINE, organisation_id=ORG, name="pipeline")


def _connector(config_json: dict[str, Any] | None, *, connector_type_id: str = "github") -> SimpleNamespace:
    return SimpleNamespace(
        id=CONNECTOR,
        connector_type_id=connector_type_id,
        name="GitHub",
        config_json=config_json or {},
    )


def test_connector_bindings_record_agent_identity_with_pinned_version() -> None:
    version = SimpleNamespace(id=VERSION)
    node = {"id": NODE, "connector_binding": {"instance_id": str(CONNECTOR), "type": "github"}}

    entries = _build_connector_bindings(
        [node],
        {CONNECTOR: _connector({"github_app_id": "42", "github_installation_id": "77"})},
        organisation_id=ORG,
        pipeline_id=PIPELINE,
        agent_version_by_node={NODE: version},
    )

    assert len(entries) == 1
    identity = entries[0]["agent_identity"]
    assert identity["organisation_id"] == str(ORG)
    assert identity["pipeline_id"] == str(PIPELINE)
    assert identity["node_id"] == NODE
    assert identity["agent_version"] == str(VERSION)
    assert identity["canonical"] == f"{ORG}/{PIPELINE}/{NODE}/{VERSION}"
    assert entries[0]["credential_class"] == CREDENTIAL_CLASS_SHORT_LIVED


def test_connector_bindings_record_unpinned_identity_and_static_class() -> None:
    node = {"id": CONNECTOR_NODE, "connector_binding": {"instance_id": str(CONNECTOR), "type": "github"}}

    entries = _build_connector_bindings(
        [node],
        {CONNECTOR: _connector({})},
        organisation_id=ORG,
        pipeline_id=PIPELINE,
        agent_version_by_node={},
    )

    assert entries[0]["agent_identity"]["agent_version"] == UNPINNED_AGENT_VERSION
    assert entries[0]["credential_class"] == CREDENTIAL_CLASS_STATIC


def test_connector_bindings_without_identity_context_keep_legacy_shape() -> None:
    node = {"id": NODE, "connector_binding": {"instance_id": str(CONNECTOR), "type": "github"}}

    entries = _build_connector_bindings([node], {CONNECTOR: _connector({})})

    assert "agent_identity" not in entries[0]
    assert entries[0]["credential_class"] == CREDENTIAL_CLASS_STATIC


def test_connector_bindings_use_binding_type_when_connector_missing() -> None:
    node = {"id": NODE, "connector_binding": {"instance_id": str(CONNECTOR), "type": "github"}}

    entries = _build_connector_bindings(
        [node],
        {},
        organisation_id=ORG,
        pipeline_id=PIPELINE,
        agent_version_by_node={},
    )

    assert entries[0]["connector_type"] == "github"
    assert entries[0]["instance_name"] is None
    assert entries[0]["credential_class"] == CREDENTIAL_CLASS_STATIC


def test_connector_bindings_skip_nodes_without_binding() -> None:
    entries = _build_connector_bindings([{"id": NODE, "node_type": "agent"}], {})

    assert not entries


def _version() -> SimpleNamespace:
    return SimpleNamespace(
        id=VERSION,
        organisation_id=ORG,
        agent_id=AGENT,
        version_no=1,
        kind="inline_llm",
        parent_version_id=None,
        harness=None,
        model_class=None,
        model_backend_id=None,
        required_environment_capabilities=[],
        resolved_json={},
        resolved_digest="a" * 64,
        bundle_digest="b" * 64,
    )


def test_agent_pin_entries_record_agent_identity() -> None:
    version = _version()
    node = {"id": NODE, "node_type": "agent", "agent_prompt": "do work"}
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
        agent_version_by_node={NODE: version},
    )

    entries = _build_agent_pin_entries(source)

    identity = entries[NODE]["agent_identity"]
    canonical = f"{ORG}/{PIPELINE}/{NODE}/{VERSION}"
    assert identity["canonical"] == canonical
    assert identity["digest"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_agent_pin_entries_omit_identity_when_pipeline_lacks_org() -> None:
    version = _version()
    node = {"id": NODE, "node_type": "agent", "agent_prompt": "do work"}
    source = _SnapshotSource(
        pipeline=SimpleNamespace(id=PIPELINE, organisation_id=None, name="pipeline"),
        nodes=[node],
        edge_dicts=[],
        composite_bindings=[],
        agents=[],
        parameter_bindings={},
        connectors_by_id={},
        schema_models_by_id={},
        backends_by_id={},
        agent_versions=[version],
        agent_version_by_node={NODE: version},
    )

    entries = _build_agent_pin_entries(source)

    assert "agent_identity" not in entries[NODE]
