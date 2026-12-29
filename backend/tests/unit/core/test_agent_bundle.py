"""FAR-3517 - canonical resolved model, runner bundle projection, digests and golden parity."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from farna.core.agent_bundle import (
    AgentBundleError,
    build_resolved_model,
    build_resolved_model_with_digest,
    build_runner_bundle,
    canonical_json,
    canonical_json_bytes,
    canonical_json_file,
    render_guidance_root,
    sha256_hex,
    validate_runner_bundle,
    verify_bundle_bytes,
)
from farna.core.agent_composition import (
    GUIDANCE_ALWAYS_MAX_BYTES,
    AgentCompositionError,
    AgentIdentity,
    AgentVersionInput,
    FileOperation,
    McpOperation,
    McpServerInput,
    SecretRefOperation,
    SnippetOperation,
    SnippetVersionInput,
    resolve_composition,
)
from farna.core.agent_resolution import resolve_agent_version

FIXTURES = Path(__file__).parent / "fixtures" / "agent_bundles"


@pytest.fixture(autouse=True)
def _model_class_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    path = tmp_path / "model-management.json"
    path.write_text(
        json.dumps({"classes": {"builder": {"model": "gpt-4o-mini"}, "reviewer": {"model": "gpt-4o-mini"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


AGENT_ID = "11111111-1111-4111-8111-111111111111"
AGENT_VERSION_ID = "22222222-2222-4222-9222-222222222222"
TOOLS_HASH = "a" * 64
GOLDEN_DIGEST = "dd9b95fad5373beaee0d34208624e632d3783098b7c7dba7323b7c4b47853ccb"
DEMO_FIXTURE_DIGEST = "47eeca5ec35bff192021a166b69073fe62f33863f34b5e116cf386c689bf4104"
UNICODE_FIXTURE_DIGEST = "9a1828ca204da65165cd7706c416f26eb298ef2fbc8b084632688b0ebd40a21f"


def unresolved_code(call: Any) -> str:
    with pytest.raises(AgentCompositionError) as exc_info:
        call()
    return exc_info.value.code


def fixture_canonical_bytes(name: str) -> bytes:
    raw = (FIXTURES / name).read_bytes()
    return raw[:-1] if raw.endswith(b"\n") else raw


def golden_identity(**overrides: Any) -> AgentIdentity:
    base = AgentIdentity(
        agent_id=AGENT_ID,
        agent_version_id=AGENT_VERSION_ID,
        persona_id="python-reviewer",
        display_name="Python Reviewer",
        purpose="Reviews Python changes and reports what it could not verify.",
    )
    return replace(base, **overrides)


def golden_snippets() -> dict[str, SnippetVersionInput]:
    return {
        "sv-role-1": SnippetVersionInput(
            id="sv-role-1",
            snippet_id="snip-role",
            slug="house-style",
            kind="role",
            version_no=1,
            body="Review the smallest diff first.\n\nRun the tests before reporting.\n",
            name="House style",
        ),
        "sv-guide-1": SnippetVersionInput(
            id="sv-guide-1",
            snippet_id="snip-guide",
            slug="python-guidance",
            kind="guidance",
            version_no=1,
            body="Prefer explicit types.\n",
            name="Python guidance",
            config_json={"load": "always"},
        ),
    }


def golden_version(**overrides: Any) -> AgentVersionInput:
    base = AgentVersionInput(
        id=AGENT_VERSION_ID,
        agent_id=AGENT_ID,
        organisation_id="org-1",
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        snippets=(
            SnippetOperation(mode="include", target_key="role-house-style", snippet_version_id="sv-role-1", ordinal=0),
            SnippetOperation(mode="include", target_key="guide-python", snippet_version_id="sv-guide-1", ordinal=1),
        ),
        files=(
            FileOperation(path="skill/review/SKILL.md", content="---\nkind: skill\nid: review\ndescription: Reviews a change\n---\n\nRead the diff first.\n"),
            FileOperation(path="command/check.md", content="---\nkind: command\nid: check\ndescription: Checks the change\n---\n\nRun the check.\n"),
            FileOperation(path="hook/audit.jsonc", content='{"kind":"hook","id":"audit","phase":"before-tool","command":"echo audit"}\n'),
        ),
        mcp_servers=(
            McpOperation(
                mode="include",
                mcp_server_id="mcp-github",
                server=McpServerInput(
                    mcp_server_id="mcp-github",
                    bundle_id="github",
                    transport="stdio",
                    approval_status="approved",
                    observed_tools_hash=TOOLS_HASH,
                    command="npx",
                    args=("-y", "server"),
                    env_refs={"GITHUB_TOKEN": "GITHUB_TOKEN"},
                ),
                tools_hash=TOOLS_HASH,
                allowed_tools=("list_issues", "create_pr"),
            ),
            McpOperation(
                mode="include",
                mcp_server_id="mcp-docs",
                server=McpServerInput(
                    mcp_server_id="mcp-docs",
                    bundle_id="docs",
                    transport="http",
                    approval_status="approved",
                    observed_tools_hash=TOOLS_HASH,
                    endpoint="https://mcp.example.test/sse",
                    header_refs={"Authorization": "DOCS_TOKEN"},
                ),
                tools_hash=TOOLS_HASH,
            ),
        ),
        secret_refs=(SecretRefOperation(mode="include", env_var="SERVICE_API_KEY", secret_key="secretref://FARNA_TEST_VAULT_SENTINEL", purpose="service api"),),
        permissions={"read": "allow", "write": "ask", "shell": "deny"},
        required_environment_capabilities=("harness:opencodev1", "model:builder"),
    )
    return replace(base, **overrides)


def golden_composition() -> Any:
    return resolve_composition(golden_version(), {}, snippets=golden_snippets())


def minimal_bundle() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "agentId": AGENT_ID,
        "agentVersionId": AGENT_VERSION_ID,
        "harness": "opencodev1",
        "personaId": "builder",
        "modelId": "gpt-4o-mini",
        "files": [{"path": "config.jsonc", "content": '{"schemaVersion":1}\n'}],
    }


def bundle_with_file(path: Any, content: Any, **overrides: Any) -> dict[str, Any]:
    bundle = minimal_bundle()
    bundle["files"] = [{"path": path, "content": content}]
    bundle.update(overrides)
    return bundle


def raw_with_digest(data: bytes) -> tuple[bytes, str]:
    return data, hashlib.sha256(data).hexdigest()


def test_shared_bootstrapper_golden_fixtures_match_canonical_bytes_and_digests() -> None:
    for name, digest in (("demo.bundle.json", DEMO_FIXTURE_DIGEST), ("unicode.bundle.json", UNICODE_FIXTURE_DIGEST)):
        raw = fixture_canonical_bytes(name)
        parsed = json.loads(raw.decode("utf-8"))
        assert canonical_json(parsed).encode("utf-8") == raw
        assert canonical_json_bytes(parsed) == raw
        assert sha256_hex(raw) == digest
        assert sha256_hex(raw.decode("utf-8")) == digest
        validated = verify_bundle_bytes(raw, expect_digest=digest, agent_version_id=AGENT_VERSION_ID)
        assert validated["agentVersionId"] == AGENT_VERSION_ID
    unicode_raw = fixture_canonical_bytes("unicode.bundle.json")
    assert "em—dash ✓".encode() in unicode_raw


def test_canonical_json_ordering_escaping_and_invalid_values() -> None:
    assert canonical_json(None) == "null"
    assert canonical_json(True) == "true"
    assert canonical_json(3) == "3"
    assert canonical_json("text") == '"text"'
    assert canonical_json({"b": 1, "a": [1, "x", None], "c": {"z": True}}) == '{"a":[1,"x",null],"b":1,"c":{"z":true}}'
    assert canonical_json({"\ue000": 1, "😀": 2}) == '{"😀":2,"\ue000":1}'
    assert canonical_json(("a", "b")) == '["a","b"]'
    assert canonical_json_file({"b": 1, "a": 2}) == '{\n  "a": 2,\n  "b": 1\n}\n'
    assert unresolved_code(lambda: canonical_json({1: "x"})) == "agent_canonical_json_invalid"
    assert unresolved_code(lambda: canonical_json(1.5)) == "agent_canonical_json_invalid"
    assert unresolved_code(lambda: canonical_json({1, 2})) == "agent_canonical_json_invalid"
    assert unresolved_code(lambda: canonical_json_file(1.5)) == "agent_canonical_json_invalid"


def test_golden_resolution_matches_bundle_fixture_and_keeps_secrets_internal_only() -> None:
    result = resolve_agent_version(golden_version(), {}, snippets=golden_snippets(), identity=golden_identity(), resolved_model_id="gpt-4o-mini")
    fixture_bytes = fixture_canonical_bytes("resolved_agent.bundle.json")
    assert result.bundle_text.encode("utf-8") == fixture_bytes
    assert result.bundle_digest == GOLDEN_DIGEST
    assert result.bundle_digest == hashlib.sha256(fixture_bytes).hexdigest()
    assert result.bundle_digest == sha256_hex(result.bundle_text)
    assert result.resolved_digest == sha256_hex(canonical_json(result.resolved_json))
    assert result.resolved_json["secretRefs"][0]["vaultKey"] == "FARNA_TEST_VAULT_SENTINEL"
    assert result.resolved_json["secretRefs"][0]["reference"] == "secretref://FARNA_TEST_VAULT_SENTINEL"
    assert "FARNA_TEST_VAULT_SENTINEL" in canonical_json(result.resolved_json)
    for sentinel in ("FARNA_TEST_VAULT_SENTINEL", "FARNA_TEST_SECRET_VALUE_SENTINEL", "secretref://", "vaultKey", "secretRefs", "SERVICE_API_KEY"):
        assert sentinel not in result.bundle_text
    parsed_files = {entry["path"]: entry["content"] for entry in json.loads(result.bundle_text)["files"]}
    assert '"fromEnv": "GITHUB_TOKEN"' in parsed_files["resources/mcp/github.jsonc"]
    assert '"fromEnv": "DOCS_TOKEN"' in parsed_files["resources/mcp/docs.jsonc"]
    assert '"active": "python-reviewer"' in parsed_files["config.jsonc"]
    persona_doc = parsed_files["personas/python-reviewer.yaml"]
    for resource_ref in ("rule/house-style", "guidance/python-guidance", "mcp/docs", "mcp/github", "skill/review", "command/check", "hook/audit", "permission/python-reviewer"):
        assert f"- {resource_ref}" in persona_doc
    mcp_by_id = {entry["mcpServerId"]: entry for entry in result.resolved_json["mcpServers"]}
    assert mcp_by_id["mcp-github"]["envRefs"] == {"GITHUB_TOKEN": "GITHUB_TOKEN"}
    assert mcp_by_id["mcp-docs"]["headerRefs"] == {"Authorization": "DOCS_TOKEN"}
    assert set(result.provenance) == {"version", "parent", "snippet", "override", "removed", "permission", "capability"}
    verified = verify_bundle_bytes(fixture_bytes, expect_digest=GOLDEN_DIGEST, agent_version_id=AGENT_VERSION_ID)
    assert verified["personaId"] == "python-reviewer"
    assert verified["modelId"] == "gpt-4o-mini"
    again = resolve_agent_version(golden_version(), {}, snippets=golden_snippets(), identity=golden_identity(), resolved_model_id="gpt-4o-mini")
    assert again.resolved_digest == result.resolved_digest
    assert again.bundle_digest == result.bundle_digest


def test_identity_model_and_composition_validation_errors() -> None:
    composition = golden_composition()
    valid_identity = golden_identity()
    assert build_resolved_model(composition, valid_identity, "gpt-4o-mini")["model"]["modelId"] == "gpt-4o-mini"
    bad_identities: list[AgentIdentity] = [
        replace(valid_identity, agent_id=""),
        replace(valid_identity, agent_id=5),  # type: ignore[arg-type]
        replace(valid_identity, agent_version_id="bad space"),
        replace(valid_identity, persona_id="Bad"),
        replace(valid_identity, persona_id="a" * 65),
        replace(valid_identity, display_name=""),
        replace(valid_identity, display_name="x" * 81),
        replace(valid_identity, display_name="Python\nReviewer"),
        replace(valid_identity, purpose=""),
        replace(valid_identity, purpose="x" * 121),
    ]
    for identity in bad_identities:
        assert unresolved_code(lambda identity=identity: build_resolved_model(composition, identity, "gpt-4o-mini")) == "agent_identity_invalid"
    mismatch_agent = golden_identity(agent_id="other-agent")
    assert unresolved_code(lambda: build_resolved_model(composition, mismatch_agent, "gpt-4o-mini")) == "agent_identity_mismatch"
    mismatch_version = golden_identity(agent_version_id="other-version")
    assert unresolved_code(lambda: build_resolved_model(composition, mismatch_version, "gpt-4o-mini")) == "agent_identity_mismatch"
    bad_provenance = replace(composition, provenance={"version": "bad"})
    assert unresolved_code(lambda: build_resolved_model(bad_provenance, valid_identity, "gpt-4o-mini")) == "agent_identity_invalid"
    missing_provenance = replace(composition, provenance={})
    assert unresolved_code(lambda: build_resolved_model(missing_provenance, valid_identity, "gpt-4o-mini")) == "agent_identity_invalid"
    for model_id in ("", "x" * 257, "bad\x01id", None, 7):
        assert unresolved_code(lambda model_id=model_id: build_resolved_model(composition, valid_identity, model_id)) == "agent_model_id_invalid"
    assert unresolved_code(lambda: build_resolved_model(replace(composition, harness=None), valid_identity, "gpt-4o-mini")) == "agent_harness_missing"
    assert unresolved_code(lambda: build_resolved_model(replace(composition, model_class=None), valid_identity, "gpt-4o-mini")) == "agent_model_class_missing"
    assert unresolved_code(lambda: build_runner_bundle(replace(composition, harness=None), valid_identity, "gpt-4o-mini")) == "agent_harness_missing"
    assert unresolved_code(lambda: build_runner_bundle(replace(composition, harness="other"), valid_identity, "gpt-4o-mini")) == "agent_harness_unsupported"
    assert unresolved_code(lambda: build_runner_bundle(replace(composition, model_class=None), valid_identity, "gpt-4o-mini")) == "agent_model_class_missing"
    model, digest = build_resolved_model_with_digest(composition, valid_identity, "gpt-4o-mini")
    assert digest == sha256_hex(canonical_json(model))


def test_bundle_projection_variants_empty_permissions_minimal_mcp_and_names() -> None:
    role_no_name = SnippetVersionInput(id="r", snippet_id="sr", slug="role-a", kind="role", version_no=1, body="Role\n", name=None)
    guidance_no_name = SnippetVersionInput(id="g", snippet_id="sg", slug="guide-a", kind="guidance", version_no=1, body="Guide\n", name=None, config_json={"load": "scoped", "scope": ["src/**"], "safety": False})
    minimal_stdio = McpServerInput(mcp_server_id="m-stdio", bundle_id="stdio", transport="stdio", approval_status="approved", observed_tools_hash=TOOLS_HASH, command="tool")
    minimal_http = McpServerInput(mcp_server_id="m-http", bundle_id="http", transport="http", approval_status="approved", observed_tools_hash=TOOLS_HASH, endpoint="https://mcp.example.test")
    version = AgentVersionInput(
        id=AGENT_VERSION_ID,
        agent_id=AGENT_ID,
        organisation_id="org-1",
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencode",
        model_class="builder",
        snippets=(
            SnippetOperation(mode="include", target_key="r", snippet_version_id="r", ordinal=0),
            SnippetOperation(mode="include", target_key="g", snippet_version_id="g", ordinal=1),
        ),
        mcp_servers=(
            McpOperation(mode="include", mcp_server_id="m-stdio", server=minimal_stdio),
            McpOperation(mode="include", mcp_server_id="m-http", server=minimal_http),
        ),
    )
    resolved = resolve_agent_version(version, {}, snippets={"r": role_no_name, "g": guidance_no_name}, identity=golden_identity(persona_id="builder"), resolved_model_id="gpt-4o-mini")
    files = {entry["path"]: entry["content"] for entry in json.loads(resolved.bundle_text)["files"]}
    assert "displayName" not in files["resources/rules/role-a.md"]
    assert "displayName: guide-a" in files["resources/guidance/guide-a.md"]
    assert "scope:\n- src/**" in files["resources/guidance/guide-a.md"]
    assert "resources/permissions" not in "\n".join(files)
    assert '"command": "tool"' in files["resources/mcp/stdio.jsonc"]
    assert "env" not in files["resources/mcp/stdio.jsonc"]
    assert "headers" not in files["resources/mcp/http.jsonc"]
    persona = files["personas/builder.yaml"]
    assert "permission/" not in persona


def test_bundle_projection_native_guidance_safety_overlap_and_skill_rules() -> None:
    def guidance(snippet_id: str, slug: str, config: dict[str, Any]) -> SnippetVersionInput:
        return SnippetVersionInput(id=f"sv-{snippet_id}", snippet_id=snippet_id, slug=slug, kind="guidance", version_no=1, body="Body\n", name=slug, config_json=config)

    native_one = guidance("g1", "guide-one", {"load": "scoped", "emit": "native", "directory": "docs", "scope": ["docs/**"]})
    native_two = guidance("g2", "guide-two", {"load": "scoped", "emit": "native", "directory": "src", "scope": ["src/**"]})
    safety = guidance("g3", "guide-safety", {"safety": True})
    version = AgentVersionInput(
        id=AGENT_VERSION_ID,
        agent_id=AGENT_ID,
        organisation_id="org-1",
        version_no=1,
        status="draft",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        snippets=(
            SnippetOperation(mode="include", target_key="g1", snippet_version_id="sv-g1", ordinal=0),
            SnippetOperation(mode="include", target_key="g2", snippet_version_id="sv-g2", ordinal=1),
            SnippetOperation(mode="include", target_key="g3", snippet_version_id="sv-g3", ordinal=2),
        ),
    )
    snippets = {"sv-g1": native_one, "sv-g2": native_two, "sv-g3": safety}
    resolved = resolve_agent_version(version, {}, snippets=snippets, identity=golden_identity(persona_id="builder"), resolved_model_id="gpt-4o-mini")
    files = {entry["path"]: entry["content"] for entry in json.loads(resolved.bundle_text)["files"]}
    assert "directory: docs" in files["resources/guidance/guide-one.md"]
    assert "directory: src" in files["resources/guidance/guide-two.md"]
    assert "safety: true" in files["resources/guidance/guide-safety.md"]
    duplicate_dir = guidance("g4", "guide-four", {"load": "scoped", "emit": "native", "directory": "docs", "scope": ["docs/**"]})
    duplicate_version = replace(
        version,
        snippets=(
            SnippetOperation(mode="include", target_key="g1", snippet_version_id="sv-g1", ordinal=0),
            SnippetOperation(mode="include", target_key="g4", snippet_version_id="sv-g4", ordinal=1),
        ),
    )
    assert unresolved_code(lambda: resolve_agent_version(duplicate_version, {}, snippets={**snippets, "sv-g4": duplicate_dir}, identity=golden_identity(persona_id="builder"), resolved_model_id="gpt-4o-mini")) == "agent_guidance_directory_conflict"
    nested_dir = guidance("g5", "guide-five", {"load": "scoped", "emit": "native", "directory": "docs/sub", "scope": ["docs/**"]})
    nested_version = replace(
        version,
        snippets=(
            SnippetOperation(mode="include", target_key="g1", snippet_version_id="sv-g1", ordinal=0),
            SnippetOperation(mode="include", target_key="g5", snippet_version_id="sv-g5", ordinal=1),
        ),
    )
    assert unresolved_code(lambda: resolve_agent_version(nested_version, {}, snippets={**snippets, "sv-g5": nested_dir}, identity=golden_identity(persona_id="builder"), resolved_model_id="gpt-4o-mini")) == "agent_guidance_directory_conflict"
    missing_skill = replace(version, snippets=(), files=(FileOperation(path="skill/review/extra.txt", content="extra\n"),))
    assert unresolved_code(lambda: build_runner_bundle(resolve_composition(missing_skill, {}, snippets={}), golden_identity(persona_id="builder"), "gpt-4o-mini")) == "agent_file_skill_missing_skill_md"
    slug_collision = replace(
        version,
        snippets=(
            SnippetOperation(mode="include", target_key="a", snippet_version_id="r1", ordinal=0),
            SnippetOperation(mode="include", target_key="b", snippet_version_id="r2", ordinal=1),
        ),
    )
    colliding_snippets = {
        "r1": SnippetVersionInput(id="r1", snippet_id="s1", slug="same-slug", kind="role", version_no=1, body="one\n"),
        "r2": SnippetVersionInput(id="r2", snippet_id="s2", slug="same-slug", kind="role", version_no=1, body="two\n"),
    }
    assert unresolved_code(lambda: resolve_agent_version(slug_collision, {}, snippets=colliding_snippets, identity=golden_identity(persona_id="builder"), resolved_model_id="gpt-4o-mini")) == "agent_bundle_duplicate_path"


def test_validate_runner_bundle_rejects_schema_identity_and_file_shape() -> None:
    valid = minimal_bundle()
    assert validate_runner_bundle(valid)["agentId"] == AGENT_ID
    assert unresolved_code(lambda: validate_runner_bundle([])) == "agent_bundle_invalid"
    missing_version = {key: value for key, value in valid.items() if key != "schemaVersion"}
    assert unresolved_code(lambda: validate_runner_bundle(missing_version)) == "agent_bundle_invalid"
    for version_value in (2, "1"):
        assert unresolved_code(lambda value=version_value: validate_runner_bundle({**valid, "schemaVersion": value})) == "agent_bundle_unsupported_schema"
    for version_value in (True, None, 1.0, [1]):
        assert unresolved_code(lambda value=version_value: validate_runner_bundle({**valid, "schemaVersion": value})) == "agent_bundle_invalid"
    extra = {**valid, "extra": "field"}
    assert unresolved_code(lambda: validate_runner_bundle(extra)) == "agent_bundle_invalid"
    for key, value in (
        ("agentId", ""),
        ("agentId", 5),
        ("agentVersionId", "bad space"),
        ("harness", "unknown"),
        ("harness", 5),
        ("personaId", "Bad Persona"),
        ("personaId", 5),
        ("modelId", ""),
        ("modelId", "x" * 257),
        ("modelId", 5),
    ):
        assert unresolved_code(lambda key=key, value=value: validate_runner_bundle({**valid, key: value})) == "agent_bundle_invalid"
    for files in ("not-a-list", [], None):
        assert unresolved_code(lambda files=files: validate_runner_bundle({**valid, "files": files})) == "agent_bundle_invalid"
    two_files = {**valid, "files": [{"path": "config.jsonc", "content": "a"}, {"path": "resources/rules/a.md", "content": "b"}]}
    monkeypatch_limit = 1
    from farna.core import agent_bundle as bundle_module

    original_limit = bundle_module.MAX_RESOURCE_FILES
    bundle_module.MAX_RESOURCE_FILES = monkeypatch_limit
    try:
        assert unresolved_code(lambda: validate_runner_bundle(two_files)) == "agent_bundle_too_large"
    finally:
        bundle_module.MAX_RESOURCE_FILES = original_limit
    for file_entry in ("not-a-map", {"path": "config.jsonc"}, {"path": "config.jsonc", "content": "x", "extra": 1}):
        assert unresolved_code(lambda file_entry=file_entry: validate_runner_bundle({**valid, "files": [file_entry]})) == "agent_bundle_invalid"
    for file_entry, code in (({"path": 5, "content": "x"}, "agent_bundle_path_unsafe"), ({"path": "config.jsonc", "content": 5}, "agent_bundle_invalid")):
        assert unresolved_code(lambda file_entry=file_entry: validate_runner_bundle({**valid, "files": [file_entry]})) == code
    assert unresolved_code(lambda: validate_runner_bundle(valid, canonical_text='{"wrong":true}')) == "agent_bundle_not_canonical"


def test_validate_runner_bundle_file_path_rules() -> None:
    valid = minimal_bundle()
    bad_paths: list[Any] = [
        None,
        "",
        "a" * 513,
        "resources\\rules\\a.md",
        "/etc/passwd",
        "C:/config.jsonc",
        "resources/rules/\x01a.md",
        "resources//rules/a.md",
        "resources/./rules/a.md",
        "resources/.hidden/a.md",
        "resources/rules/../a.md",
        "other.txt",
        "personas/builder.txt",
        "resources/unknown/a.md",
        "resources/rules/nested/a.md",
    ]
    for path in bad_paths:
        bundle = {**valid, "files": [{"path": path, "content": "x"}]}
        assert unresolved_code(lambda bundle=bundle: validate_runner_bundle(bundle)) == "agent_bundle_path_unsafe"
    good_paths = [
        "config.jsonc",
        "personas/builder.yaml",
        "resources/rules/a.md",
        "resources/guidance/a.md",
        "resources/commands/a.md",
        "resources/hooks/a.jsonc",
        "resources/mcp/a.jsonc",
        "resources/permissions/a.jsonc",
        "resources/skills/review/SKILL.md",
        "resources/skills/review/scripts/check.sh",
    ]
    for path in good_paths:
        bundle = {**valid, "files": [{"path": path, "content": "x"}]}
        assert validate_runner_bundle(bundle)["files"][0]["path"] == path
    unsorted = {**valid, "files": [{"path": "resources/rules/b.md", "content": "x"}, {"path": "config.jsonc", "content": "x"}]}
    assert unresolved_code(lambda: validate_runner_bundle(unsorted)) == "agent_bundle_invalid"
    duplicate = {**valid, "files": [{"path": "config.jsonc", "content": "x"}, {"path": "config.jsonc", "content": "y"}]}
    assert unresolved_code(lambda: validate_runner_bundle(duplicate)) == "agent_bundle_invalid"
    case_collision = {**valid, "files": [{"path": "personas/B.yaml", "content": "x"}, {"path": "personas/b.yaml", "content": "y"}]}
    assert unresolved_code(lambda: validate_runner_bundle(case_collision)) == "agent_bundle_invalid"
    from farna.core import agent_bundle as bundle_module

    original_bundle_limit = bundle_module.MAX_BUNDLE_BYTES
    bundle_module.MAX_BUNDLE_BYTES = 10
    try:
        assert unresolved_code(lambda: validate_runner_bundle(valid)) == "agent_bundle_too_large"
    finally:
        bundle_module.MAX_BUNDLE_BYTES = original_bundle_limit


def test_validate_runner_bundle_content_rules() -> None:
    valid = minimal_bundle()
    bad_contents: list[tuple[Any, str]] = [
        (5, "agent_bundle_invalid"),
        ("bad\x00", "agent_bundle_invalid"),
        ("\ud800", "agent_bundle_invalid"),
        ("secretref://KEY", "agent_bundle_secret_reference"),
        ("{{ secrets.KEY }}", "agent_bundle_secret_reference"),
        ('{ "secretRefs": ["K"] }', "agent_bundle_secret_reference"),
        ("vault_key: K", "agent_bundle_secret_reference"),
        ("-----BEGIN PRIVATE KEY-----\nabc", "agent_bundle_literal_secret"),
        ('value "ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"', "agent_bundle_literal_secret"),
        ('{"token":"ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"}', "agent_bundle_literal_secret"),
        ("--token=ghp_abcdefghijklmnopqrstuvwxyz0123456789AB", "agent_bundle_literal_secret"),
    ]
    for content, code in bad_contents:
        bundle = {**valid, "files": [{"path": "config.jsonc", "content": content}]}
        assert unresolved_code(lambda bundle=bundle: validate_runner_bundle(bundle)) == code
    assert unresolved_code(lambda: validate_runner_bundle({"not": "a-map"})) == "agent_bundle_invalid"
    from farna.core import agent_bundle as bundle_module

    original_file_limit = bundle_module.MAX_FILE_BYTES
    bundle_module.MAX_FILE_BYTES = 1
    try:
        assert unresolved_code(lambda: validate_runner_bundle(bundle_with_file("config.jsonc", "ab"))) == "agent_bundle_too_large"
    finally:
        bundle_module.MAX_FILE_BYTES = original_file_limit


def test_verify_bundle_bytes_verifies_raw_digest_before_parse_and_rejects_malformed_bodies() -> None:
    valid = minimal_bundle()
    canonical_valid = canonical_json(valid).encode("utf-8")
    parsed_valid, valid_digest = raw_with_digest(canonical_valid)
    assert verify_bundle_bytes(parsed_valid, expect_digest=valid_digest, agent_version_id=AGENT_VERSION_ID)["schemaVersion"] == 1
    assert unresolved_code(lambda: verify_bundle_bytes("not bytes", expect_digest="0" * 64, agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_invalid"
    from farna.core import agent_bundle as bundle_module

    original_limit = bundle_module.MAX_BUNDLE_BYTES
    bundle_module.MAX_BUNDLE_BYTES = 4
    try:
        assert unresolved_code(lambda: verify_bundle_bytes(b"12345", expect_digest="0" * 64, agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_too_large"
    finally:
        bundle_module.MAX_BUNDLE_BYTES = original_limit
    assert unresolved_code(lambda: verify_bundle_bytes(b"not json", expect_digest="0" * 64, agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_digest_mismatch"
    bad_utf8 = b"\xff\xfe"
    assert unresolved_code(lambda: verify_bundle_bytes(bad_utf8, expect_digest=sha256_hex(bad_utf8), agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_invalid_utf8"
    bom = b"\xef\xbb\xbf" + canonical_valid
    assert unresolved_code(lambda: verify_bundle_bytes(bom, expect_digest=sha256_hex(bom), agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_invalid"
    malformed_bodies: list[bytes] = [
        b'{"schemaVersion":1,"schemaVersion":1}',
        b'{"__proto__":1,"schemaVersion":1}',
        b'{"schemaVersion":NaN}',
        b"not json",
        b'{"schemaVersion":1,"extra":1.5}',
    ]
    for body in malformed_bodies:
        assert unresolved_code(lambda body=body: verify_bundle_bytes(body, expect_digest=sha256_hex(body), agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_invalid"
    non_canonical = json.dumps(valid, indent=2).encode("utf-8")
    assert unresolved_code(lambda: verify_bundle_bytes(non_canonical, expect_digest=sha256_hex(non_canonical), agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_not_canonical"
    invalid_schema = canonical_json({**valid, "harness": "unknown"}).encode("utf-8")
    assert unresolved_code(lambda: verify_bundle_bytes(invalid_schema, expect_digest=sha256_hex(invalid_schema), agent_version_id=AGENT_VERSION_ID)) == "agent_bundle_invalid"
    assert unresolved_code(lambda: verify_bundle_bytes(canonical_valid, expect_digest=sha256_hex(canonical_valid), agent_version_id="other-version")) == "agent_bundle_invalid"
    error = AgentBundleError("agent_bundle_invalid", "detail")
    assert error.code == "agent_bundle_invalid"
    assert str(error).startswith("agent_bundle_invalid:")


def test_rendered_guidance_root_matches_bootstrapper_fixture_parity() -> None:
    snippets = {
        "sv-always": SnippetVersionInput(id="sv-always", snippet_id="sv-always-snippet", slug="always-guide", kind="guidance", version_no=1, body="Always body.\n", name="Always guide", config_json={"load": "always"}),
        "sv-safety": SnippetVersionInput(id="sv-safety", snippet_id="sv-safety-snippet", slug="safety-spine", kind="guidance", version_no=1, body="Stay safe.\n", name="Safety spine", config_json={"load": "always", "safety": True}),
        "sv-backend": SnippetVersionInput(id="sv-backend", snippet_id="sv-backend-snippet", slug="backend-rules", kind="guidance", version_no=1, body="Backend body.\n", name="Backend rules", config_json={"load": "scoped", "scope": ["src/**", "**/src/**"]}),
        "sv-docs": SnippetVersionInput(id="sv-docs", snippet_id="sv-docs-snippet", slug="docs-format", kind="guidance", version_no=1, body="Docs body.\n", name="Docs format", config_json={"load": "scoped", "emit": "native", "scope": ["docs/**"], "directory": "docs"}),
    }
    version = golden_version(
        snippets=(
            SnippetOperation(mode="include", target_key="a", snippet_version_id="sv-always", ordinal=0),
            SnippetOperation(mode="include", target_key="b", snippet_version_id="sv-backend", ordinal=1),
            SnippetOperation(mode="include", target_key="c", snippet_version_id="sv-docs", ordinal=2),
            SnippetOperation(mode="include", target_key="d", snippet_version_id="sv-safety", ordinal=3),
        ),
        files=(),
        mcp_servers=(),
        secret_refs=(),
        permissions=None,
        required_environment_capabilities=(),
    )
    composition = resolve_composition(version, {}, snippets=snippets)
    identity = golden_identity(purpose="Reviews Python changes.")
    expected = (FIXTURES / "guidance_root.golden.txt").read_text(encoding="utf-8")
    assert render_guidance_root(composition, identity) == expected


def test_guidance_root_ceiling_uses_rendered_bytes() -> None:
    def composition_for(always_body: str) -> Any:
        snippets = {
            "sv-always": SnippetVersionInput(id="sv-always", snippet_id="snip-always", slug="always-guide", kind="guidance", version_no=1, body=always_body, name="Always guide", config_json={"load": "always"}),
            "sv-scoped": SnippetVersionInput(id="sv-scoped", snippet_id="snip-scoped", slug="backend-rules", kind="guidance", version_no=1, body="Scoped body.\n", name="Backend rules", config_json={"load": "scoped", "scope": ["src/**"]}),
        }
        version = golden_version(
            snippets=(
                SnippetOperation(mode="include", target_key="always", snippet_version_id="sv-always", ordinal=0),
                SnippetOperation(mode="include", target_key="scoped", snippet_version_id="sv-scoped", ordinal=1),
            ),
            files=(),
            mcp_servers=(),
            secret_refs=(),
            permissions=None,
            required_environment_capabilities=(),
        )
        return resolve_composition(version, {}, snippets=snippets)

    identity = golden_identity()
    too_large_composition = composition_for("x" * 20460)
    assert unresolved_code(lambda: build_runner_bundle(too_large_composition, identity, "gpt-4o-mini")) == "agent_guidance_size_exceeded"
    base_rendered = render_guidance_root(composition_for("x"), identity).encode("utf-8")
    overhead = len(base_rendered) - 1
    exact_body = "x" * (GUIDANCE_ALWAYS_MAX_BYTES - overhead)
    exact_composition = composition_for(exact_body)
    exact_rendered = render_guidance_root(exact_composition, identity).encode("utf-8")
    assert len(exact_rendered) == GUIDANCE_ALWAYS_MAX_BYTES
    assert "## Scoped guidance" in exact_rendered.decode("utf-8")
    build_runner_bundle(exact_composition, identity, "gpt-4o-mini")
    over_composition = composition_for(exact_body + "x")
    assert len(render_guidance_root(over_composition, identity).encode("utf-8")) == GUIDANCE_ALWAYS_MAX_BYTES + 1
    assert unresolved_code(lambda: build_runner_bundle(over_composition, identity, "gpt-4o-mini")) == "agent_guidance_size_exceeded"


def test_bundle_size_and_resource_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core import agent_bundle as bundle_module

    composition = golden_composition()
    identity = golden_identity()
    monkeypatch.setattr(bundle_module, "GUIDANCE_ALWAYS_MAX_BYTES", 1)
    assert unresolved_code(lambda: build_runner_bundle(composition, identity, "gpt-4o-mini")) == "agent_guidance_size_exceeded"
    monkeypatch.undo()
    monkeypatch.setattr(bundle_module, "MAX_PERSONA_RESOURCES", 1)
    assert unresolved_code(lambda: build_runner_bundle(composition, identity, "gpt-4o-mini")) == "agent_bundle_too_many_resources"


def test_missing_skill_and_identity_mismatch_raise_bundle_error_type() -> None:
    composition = golden_composition()
    with pytest.raises(AgentBundleError) as exc_info:
        build_runner_bundle(composition, golden_identity(agent_id="different-agent"), "gpt-4o-mini")
    assert exc_info.value.code == "agent_identity_mismatch"
