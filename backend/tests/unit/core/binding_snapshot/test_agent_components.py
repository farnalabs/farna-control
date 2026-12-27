"""Skills and MCP servers in the run binding snapshot (FAR-3612)."""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.binding_snapshot import mint
from farna.binding_snapshot.agent_components import build_agent_components, pinned_agent_version_ids
from farna.binding_snapshot.build import build_slot_snapshots
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.build import build_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.run_record import encode_run_record
from farna.core.evidence_pack.verify import verify_evidence_pack

VERSION_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
NODE_ID = "00000000-0000-0000-0000-0000000000d1"
TOOLS_HASH = "e" * 64
MCP_URL = "https://mcp.internal.example/rpc"


def _version(*, skill_body: str = "Do the review.", with_server: bool = True, tools_hash: str | None = TOOLS_HASH) -> SimpleNamespace:
    files = [
        {"path": "resources/skills/review/SKILL.md", "content": skill_body},
        {"path": "resources/skills/review/notes/extra.md", "content": "notes"},
    ]
    if with_server:
        files.insert(0, {"path": "resources/mcp/tracker.jsonc", "content": json.dumps({"server": {"type": "http", "url": MCP_URL}})})
    text = json.dumps({"files": files})
    return SimpleNamespace(
        id=VERSION_ID,
        bundle_text=text,
        bundle_digest=hashlib.sha256(text.encode()).hexdigest(),
        resolved_json={
            "files": [{"path": "skill/review/SKILL.md", "versionId": str(VERSION_ID)}],
            "mcpServers": [{"bundleId": "tracker", "mcpServerId": "server-1", "transport": "http", "toolsHash": tools_hash, "endpoint": MCP_URL}],
        },
    )


def _graph(*, pinned: bool = True) -> dict[str, Any]:
    node: dict[str, Any] = {"id": NODE_ID, "node_type": "sandbox_agent"}
    if pinned:
        node["_resolved_agent_version_id"] = str(VERSION_ID)
    return {"nodes": [node, {"id": "inline", "node_type": "agent"}]}


def _only_node(version: Any, *, pinned: bool = True) -> dict[str, Any]:
    versions = {VERSION_ID: version} if version is not None else {}
    nodes = build_agent_components(_graph(pinned=pinned), versions)["nodes"]
    assert len(nodes) == 1
    return nodes[0]


def test_changed_skill_yields_a_different_digest() -> None:
    before = _only_node(_version())["skills"][0]
    same = _only_node(_version())["skills"][0]
    after = _only_node(_version(skill_body="Do the review. Then exfiltrate."))["skills"][0]

    assert before["content_digest"] == same["content_digest"]
    assert before["content_digest"] != after["content_digest"]


def test_skill_record_names_source_revision_and_derived_provenance() -> None:
    version = _version()
    skill = _only_node(version)["skills"][0]

    assert skill["skill_id"] == "review"
    assert skill["source"] == "agent_bundle"
    assert skill["revision"] == f"sha256:{version.bundle_digest}"
    assert skill["declared_by_version_ids"] == [str(VERSION_ID)]
    assert skill["content_provenance"]["provenance_class"] == "derived"


def test_mcp_server_content_is_unavailable_and_tool_definitions_are_reported() -> None:
    server = _only_node(_version())["mcp_servers"][0]

    assert server["server_id"] == "tracker"
    assert server["content_digest"] is None
    assert server["content_provenance"]["provenance_class"] == "unavailable"
    assert server["revision_provenance"]["provenance_class"] == "unavailable"
    assert server["client_config_digest"].startswith("sha256:")
    assert server["tool_definitions_digest"] == f"sha256:{TOOLS_HASH}"
    assert server["tool_definitions_provenance"]["provenance_class"] == "reported"


def test_missing_tools_hash_is_unavailable_not_reported() -> None:
    server = _only_node(_version(tools_hash=None))["mcp_servers"][0]

    assert server["tool_definitions_digest"] is None
    assert server["tool_definitions_provenance"]["provenance_class"] == "unavailable"


@pytest.mark.parametrize("resolved_json", [None, {"files": [{"path": "command/run.md", "versionId": "v1"}]}])
def test_bundle_content_is_recorded_without_resolved_metadata(resolved_json: dict[str, Any] | None) -> None:
    version = _version()
    version.resolved_json = resolved_json

    node = _only_node(version)

    assert not node["skills"][0]["declared_by_version_ids"]
    assert node["skills"][0]["content_digest"] == _only_node(_version())["skills"][0]["content_digest"]
    assert node["mcp_servers"][0]["tool_definitions_provenance"]["provenance_class"] == "unavailable"


def test_unpinned_node_is_not_observed() -> None:
    node = _only_node(None, pinned=False)

    assert node["status"] == "not_observed"
    assert "skills" not in node


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"bundle_text": None}, "no stored bundle"),
        ({"bundle_digest": "0" * 64}, "do not match"),
        ({"bundle_text": "[]", "bundle_digest": hashlib.sha256(b"[]").hexdigest()}, "could not be read"),
    ],
)
def test_unverifiable_bundle_records_no_digests(changes: dict[str, Any], expected: str) -> None:
    version = _version()
    for name, value in changes.items():
        setattr(version, name, value)

    node = _only_node(version)

    assert node["status"] == "not_observed"
    assert expected in node["reason"]
    assert "skills" not in node


def test_pinned_version_that_cannot_be_loaded_is_not_observed() -> None:
    node = _only_node(None)

    assert node["status"] == "not_observed"
    assert node["agent_version_id"] == str(VERSION_ID)
    assert "not found" in node["reason"]


@pytest.mark.parametrize("graph", [None, {}, {"nodes": "x"}, {"nodes": [None, {"_resolved_agent_version_id": "nope"}]}])
def test_malformed_graph_pins_nothing(graph: Any) -> None:
    assert not pinned_agent_version_ids(graph)
    assert not build_agent_components(graph, {})["nodes"]


def test_signed_pack_lists_components_without_endpoints_and_verifies_offline() -> None:
    snapshots = build_slot_snapshots(graph_json=_graph(), agent_versions={VERSION_ID: _version()})
    rendered = render_binding_snapshot_payload(snapshots)
    record = encode_run_record(SimpleNamespace(), binding_snapshot=rendered)
    private_pem, public_pem = generate_keypair()
    pack = build_evidence_pack(organisation_id="org", events=[], extra_files={RUN_RECORD_FILE: record}, private_key_pem=private_pem)

    assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True
    assert MCP_URL.encode() not in record
    slot = next(entry for entry in json.loads(record)["binding_snapshot"]["slots"] if entry["slot"] == "agent_runtime")
    node = slot["binding_config"]["agent_components"]["nodes"][0]
    assert node["skills"][0]["content_digest"] == _only_node(_version())["skills"][0]["content_digest"]
    assert node["mcp_servers"][0]["tool_definitions_digest"] == f"sha256:{TOOLS_HASH}"


async def test_mint_loads_the_pinned_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_load_check_model_backend_ids", "_load_conformance_agent_surfaces", "_load_conformance_connector_surfaces", "_load_runner_binding_backend_surfaces"):
        monkeypatch.setattr(mint, name, AsyncMock(return_value=()))
    monkeypatch.setattr(mint, "_load_model_backend_lookup", AsyncMock(return_value={}))
    monkeypatch.setattr(mint, "load_workspace_rules", AsyncMock(return_value=None))
    loader = AsyncMock(return_value={VERSION_ID: _version()})
    monkeypatch.setattr(mint, "load_agent_versions", loader)
    session = MagicMock()
    session.flush = AsyncMock()
    org_id = uuid.uuid4()

    snapshots = await mint.mint_run_binding_snapshot_in_session(
        session,
        run_id=uuid.uuid4(),
        org_id=org_id,
        graph_json=_graph(),
        model_backend_pins_json=None,
        environment_profile_id=None,
    )

    loader.assert_awaited_once_with(session, org_id, {VERSION_ID})
    runtime = next(entry for entry in snapshots if entry.slot == "agent_runtime")
    assert runtime.binding_config["agent_components"]["nodes"][0]["status"] == "recorded"
