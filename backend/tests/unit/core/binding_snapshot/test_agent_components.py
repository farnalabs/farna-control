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
from farna.core.agent_bundle import canonical_json, sha256_hex
from farna.core.binding_snapshot_render import render_binding_snapshot_payload
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.build import build_evidence_pack
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.run_record import encode_run_record
from farna.core.evidence_pack.verify import verify_evidence_pack
from farna.db.crud.agent_version import canonical_json_text

VERSION_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
NODE_ID = "00000000-0000-0000-0000-0000000000d1"
TOOLS_HASH = "e" * 64
MCP_URL = "https://mcp.internal.example/rpc"


def _version(
    *,
    skill_body: str = "Do the review.",
    server: dict[str, Any] | None = None,
    raw_config: str | None = None,
    tools_hash: str | None = TOOLS_HASH,
) -> SimpleNamespace:
    files = [
        {"path": "resources/skills/review/SKILL.md", "content": skill_body},
        {"path": "resources/skills/review/notes/extra.md", "content": "notes"},
    ]
    config = raw_config if raw_config is not None else json.dumps({"server": server or {"type": "http", "url": MCP_URL}})
    files.insert(0, {"path": "resources/mcp/tracker.jsonc", "content": config})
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
    assert server["redacted_client_config_digest"].startswith("sha256:")
    assert server["tool_definitions_as_of"] == "agent_version_publish"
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


def _versioned(digest: str | None) -> SimpleNamespace:
    version = _version()
    version.resolved_json["provenance"] = {"\ue000": 1, "\U0001f600": 2, "caf\u00e9": 3}
    version.resolved_digest = digest
    return version


@pytest.mark.parametrize("serialise", [canonical_json, canonical_json_text])
def test_metadata_matching_the_published_digest_is_recorded(serialise: Any) -> None:
    digest = sha256_hex(serialise(_versioned(None).resolved_json))

    server = _only_node(_versioned(digest))["mcp_servers"][0]

    assert server["mcp_server_id"] == "server-1"
    assert server["transport"] == "http"
    assert server["tool_definitions_digest"] == f"sha256:{TOOLS_HASH}"


def test_metadata_not_matching_the_published_digest_drops_only_mcp_details() -> None:
    intact = _only_node(_versioned(None))

    node = _only_node(_versioned("a" * 64))

    server = node["mcp_servers"][0]
    assert node["status"] == "recorded"
    assert node["skills"] == intact["skills"]
    assert server["server_id"] == "tracker"
    assert server["redacted_client_config_digest"] == intact["mcp_servers"][0]["redacted_client_config_digest"]
    assert server["mcp_server_id"] is None
    assert server["transport"] is None
    assert server["tool_definitions_digest"] is None
    assert server["tool_definitions_as_of"] is None
    assert server["tool_definitions_provenance"]["provenance_class"] == "unavailable"
    assert "published digest" in server["tool_definitions_provenance"]["reason"]


def test_metadata_the_bundle_form_rejects_is_checked_in_the_inline_form() -> None:
    version = _versioned(None)
    version.resolved_json["weight"] = 0.5
    version.resolved_digest = sha256_hex(canonical_json_text(version.resolved_json))
    matching = _only_node(version)["mcp_servers"][0]
    version.resolved_digest = "a" * 64

    node = _only_node(version)

    assert matching["mcp_server_id"] == "server-1"
    assert node["status"] == "recorded"
    assert node["mcp_servers"][0]["mcp_server_id"] is None


def _config_digest(server: dict[str, Any]) -> str:
    return _only_node(_version(server=server))["mcp_servers"][0]["redacted_client_config_digest"]


def _http(url: str) -> dict[str, Any]:
    return {"type": "http", "url": url}


def _run(command: str, *args: str) -> dict[str, Any]:
    return {"type": "stdio", "command": command, "args": list(args)}


def _stdio(*args: str) -> dict[str, Any]:
    return {"type": "stdio", "command": "npx", "args": list(args)}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_http("https://alice:one@mcp.example/rpc?sig=aaa#x"), _http("https://bob:two@mcp.example/rpc?sig=bbb#y")),
        (_stdio("server", "--api-key", "one"), _stdio("server", "--api-key", "two")),
        (_stdio("server", "--password=one"), _stdio("server", "--password=two")),
        (_stdio("--header", "Authorization: one"), _stdio("--header", "Authorization: two")),
        (_stdio("--url=https://mcp.example/rpc?k=one"), _stdio("--url=https://mcp.example/rpc?k=two")),
        (_http("https://h:80a?k=@fake-one"), _http("https://h:80a?k=@fake-two")),
        (_http("x://h:a,b?password=p@fake-one"), _http("x://h:a,b?password=p@fake-two")),
        (_http("https://h:80a#k=@fake-one"), _http("https://h:80a#k=@fake-two")),
        (_http("x://h:a,b#password=p@fake-one"), _http("x://h:a,b#password=p@fake-two")),
        (_http("https://alice:one#x@mcp.example/rpc"), _http("https://alice:one#x@other.example/rpc")),
    ],
    ids=[
        "url-userinfo-query-fragment",
        "api-key-flag",
        "password-equals",
        "authorization-header",
        "url-flag-query",
        "bad-port-query-at",
        "host-list-query-at",
        "bad-port-fragment-at",
        "host-list-fragment-at",
        "fragment-at-host",
    ],
)
def test_config_digest_ignores_secret_bearing_parts(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) == _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_http("https://mcp.example/rpc"), _http("https://other.example/rpc")),
        (_http("https://mcp.example/rpc"), _http("https://mcp.example/admin")),
        (_stdio("package-one"), _stdio("package-two")),
        (_stdio("--token", "--verbose", "a"), _stdio("--token", "--verbose", "b")),
    ],
)
def test_config_digest_changes_with_host_path_or_argument(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) != _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_stdio("--header=Authorization: fake-one"), _stdio("--header=Authorization: fake-two")),
        (_stdio("--header=X-Api-Key: fake-one"), _stdio("--header=X-Api-Key: fake-two")),
        (_stdio("-u", "fake-one"), _stdio("-u", "fake-two")),
        (_run("server", "-p", "fake-one"), _run("server", "-p", "fake-two")),
        (_stdio("-p=fake-one"), _stdio("-p=fake-two")),
        (_stdio("--pat", "fake-one"), _stdio("--pat", "fake-two")),
        (_stdio('{"api_key": "fake-one"}'), _stdio('{"api_key": "fake-two"}')),
        (_stdio('--config={"a": [{"token": "fake-one"}]}'), _stdio('--config={"a": [{"token": "fake-two"}]}')),
        (_stdio('{"token": "fake-one",}'), _stdio('{"token": "fake-two",}')),
        (_stdio("--token", "-fake-one"), _stdio("--token", "-fake-two")),
        (_stdio("--token", "--password", "fake-one"), _stdio("--token", "--password", "fake-two")),
        (_stdio("alice:fake-one@db.example:5432"), _stdio("alice:fake-two@db.example:5432")),
        (_stdio("--db=alice:fake=one@db.example"), _stdio("--db=alice:fake=two@db.example")),
        (_http("https://alice:one#x@mcp.example/rpc"), _http("https://alice:two#x@mcp.example/rpc")),
        (_http("https://alice:one?x@mcp.example/rpc"), _http("https://alice:two?x@mcp.example/rpc")),
        (_http("https://alice:one/x@mcp.example/rpc"), _http("https://alice:two/x@mcp.example/rpc")),
    ],
    ids=[
        "header-auth",
        "header-api-key",
        "short-u",
        "short-p",
        "short-p-equals",
        "pat",
        "json-blob",
        "json-config-flag",
        "invalid-json",
        "dash-value",
        "consecutive-flags",
        "bare-userinfo",
        "bare-userinfo-flag",
        "url-hash",
        "url-question",
        "url-slash",
    ],
)
def test_config_digest_ignores_further_secret_forms(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) == _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_stdio("--no-auth", "package-one"), _stdio("--no-auth", "package-two")),
        (_stdio("--no-password", "package-one"), _stdio("--no-password", "package-two")),
        (_stdio("--bypass-cache", "package-one"), _stdio("--bypass-cache", "package-two")),
        (_stdio("mcp-auth:1.2.0"), _stdio("mcp-auth:1.3.0")),
        (_stdio('{"mode": "one"}'), _stdio('{"mode": "two"}')),
        (_stdio("{workspace}/one"), _stdio("{workspace}/two")),
        (_stdio("npm:@scope/one@1.0.0"), _stdio("npm:@scope/two@1.0.0")),
        (_stdio("npm:package-one@1.0.0"), _stdio("npm:package-two@1.0.0")),
        (_stdio("registry:5000/one@sha256:abc"), _stdio("registry:5000/two@sha256:abc")),
        (_stdio("image:1@sha256:abc"), _stdio("other:1@sha256:abc")),
    ],
    ids=[
        "no-auth",
        "no-password",
        "bypass-cache",
        "package-version",
        "json-non-secret",
        "braced-placeholder",
        "npm-scoped",
        "npm-unscoped",
        "image-port",
        "image-tag",
    ],
)
def test_config_digest_keeps_non_secret_parts(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) != _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_http("https://mcp.example?password=p@fake-one"), _http("https://mcp.example?password=p@fake-two")),
        (_http("https://mcp.example#k=p@fake-one"), _http("https://mcp.example#k=p@fake-two")),
        (_http("https://u:p@mcp.example?k=p@fake-one"), _http("https://u:p@mcp.example?k=p@fake-two")),
        (_http("https://a:x#y@mcp.example?k=p@fake-one"), _http("https://a:x#y@mcp.example?k=p@fake-two")),
        (_stdio("--bypass", "fake-one"), _stdio("--bypass", "fake-two")),
        (_stdio("x-vercel-protection-bypass: fake-one"), _stdio("x-vercel-protection-bypass: fake-two")),
        (_stdio("x-auth:1.2.3"), _stdio("x-auth:4.5.6")),
        (_stdio("db-pass:latest"), _stdio("db-pass:1.0.0")),
        (_stdio("--skip-auth-token", "fake-one"), _stdio("--skip-auth-token", "fake-two")),
        (_stdio('["--password", "fake:one"]'), _stdio('["--password", "fake:two"]')),
        (_run("npx", "server", "-p", "fake-one"), _run("npx", "server", "-p", "fake-two")),
        (_run("docker", "-u", "alice:fake-one"), _run("docker", "-u", "alice:fake-two")),
    ],
    ids=[
        "url-query-at",
        "url-fragment-at",
        "url-userinfo-and-query-at",
        "url-hash-password-and-query-at",
        "bypass-flag",
        "bypass-header",
        "versioned-auth",
        "versioned-pass",
        "skip-auth-token",
        "json-list-flag",
        "server-password-after-package",
        "docker-user-password",
    ],
)
def test_config_digest_never_reads_secrets_behind_exemptions(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) == _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_http("https://one.example?k=p@tail"), _http("https://two.example?k=p@tail")),
        (_run("npx", "-y", "-p", "package-one", "bin"), _run("npx", "-y", "-p", "package-two", "bin")),
        (_run("/usr/bin/uvx", "-p", "3.12", "tool"), _run("/usr/bin/uvx", "-p", "3.13", "tool")),
        (_run("python", "-u", "one.py"), _run("python", "-u", "two.py")),
        (_run("python", "-u", "-m", "module_one"), _run("python", "-u", "-m", "module_two")),
        (_run("docker", "-p", "8080:80"), _run("docker", "-p", "9090:80")),
        (_run("docker", "-p=127.0.0.1:8080:80/tcp"), _run("docker", "-p=127.0.0.1:9090:80/tcp")),
        (_stdio("npm:one@^1.0.0"), _stdio("npm:two@^1.0.0")),
        (_stdio("npm:one@next"), _stdio("npm:two@next")),
    ],
    ids=["url-host-query-at", "npx-package", "uvx-python", "python-script", "python-module", "port-mapping", "port-mapping-equals", "npm-range", "npm-tag"],
)
def test_config_digest_keeps_clearly_non_secret_values(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) != _config_digest(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_stdio('{"token": "fake", "other": "fake-one"}'), _stdio('{"token": "fake", "other": "fake-two"}')),
        (_stdio('--config={"other": "fake-one", "a": [{"token": "fake"}]}'), _stdio('--config={"other": "fake-two", "a": [{"token": "fake"}]}')),
        (_stdio('["secret","a:fake-one"]'), _stdio('["secret","a:fake-two"]')),
    ],
    ids=["sibling-of-secret-key", "nested-secret-key", "secret-prefixed-list"],
)
def test_config_digest_excludes_json_holding_a_secret_whole(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) == _config_digest(second)


def test_config_without_a_command_still_excludes_short_flag_values() -> None:
    first = {"type": "stdio", "args": ["-p", "fake-one"]}
    second = {"type": "stdio", "args": ["-p", "fake-two"]}

    assert _config_digest(first) == _config_digest(second)


def test_config_digest_masks_secret_shaped_json_keys() -> None:
    blob = '{"ghp_' + "a" * 24 + '": 1}'

    assert _config_digest(_stdio(blob)) == _config_digest(_stdio(blob.replace("a", "b")))


def test_unparseable_url_is_excluded_from_the_config_digest() -> None:
    assert _config_digest(_http("https://[one/rpc")) == _config_digest(_http("https://[two/rpc"))


@pytest.mark.parametrize(
    ("leaking", "leaked_prefix"),
    [
        (_http("https://user:12#34@host/p"), _http("https://user:12")),
        (_http("https://user:12?34@host/p"), _http("https://user:12")),
        (_http("https://user:#34@host/p"), _http("https://user:")),
        (_http("https://:12#34@host/p"), _http("https://:12")),
    ],
    ids=["hash-after-port", "question-after-port", "hash-after-empty-port", "hash-after-port-only"],
)
def test_host_port_looking_prefix_is_excluded_rather_than_leaking_password_delimiter(leaking: dict[str, Any], leaked_prefix: dict[str, Any]) -> None:
    excluded = _config_digest(_http("https://[one/rpc"))

    assert _config_digest(leaking) == excluded
    assert _config_digest(leaking) != _config_digest(leaked_prefix)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_http("https://one.example:8443?k=p@tail"), _http("https://two.example:8443?k=p@tail")),
        (_http("https://one.example:8443#k=p@tail"), _http("https://two.example:8443#k=p@tail")),
    ],
    ids=["query-at", "fragment-at"],
)
def test_host_port_url_with_at_in_tail_is_excluded_whole(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert _config_digest(first) == _config_digest(second)


def test_unreadable_client_config_has_no_digest() -> None:
    server = _only_node(_version(raw_config="not json"))["mcp_servers"][0]

    assert server["redacted_client_config_digest"] is None
    assert server["redacted_client_config_provenance"]["provenance_class"] == "unavailable"


def test_secret_looking_component_names_survive_masking_and_scrub() -> None:
    text = json.dumps(
        {
            "files": [
                {"path": "resources/mcp/secret-token.jsonc", "content": json.dumps({"server": _http(MCP_URL)})},
                {"path": "resources/skills/secret-token/SKILL.md", "content": "body"},
            ]
        }
    )
    version = SimpleNamespace(id=VERSION_ID, bundle_text=text, bundle_digest=hashlib.sha256(text.encode()).hexdigest(), resolved_json=None)
    snapshots = build_slot_snapshots(graph_json=_graph(), agent_versions={VERSION_ID: version})

    record = json.loads(encode_run_record(SimpleNamespace(), binding_snapshot=render_binding_snapshot_payload(snapshots)))

    slot = next(entry for entry in record["binding_snapshot"]["slots"] if entry["slot"] == "agent_runtime")
    node = slot["binding_config"]["agent_components"]["nodes"][0]
    original = _only_node(version)
    assert node["skills"] == original["skills"]
    assert node["mcp_servers"] == original["mcp_servers"]
    assert node["skills"][0]["skill_id"] == "secret-token"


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
