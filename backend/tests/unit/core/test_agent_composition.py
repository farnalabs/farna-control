"""FAR-3517 - agent composition resolver, merge rules and preview provenance."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from farna.core.agent_composition import (
    AgentCompositionError,
    AgentIdentity,
    AgentVersionInput,
    FileOperation,
    McpOperation,
    McpServerInput,
    SecretRefOperation,
    SnippetOperation,
    SnippetVersionInput,
    assert_no_literal_secret,
    contains_literal_secret,
    looks_secret_shaped,
    normalise_secret_reference,
    normalise_snippet_body,
    resolve_composition,
    validate_agent_file_path,
    validate_identifier,
    validate_safe_identifier,
    validate_sha256,
)
from farna.core.agent_resolution import preview_agent_version, resolve_agent_version

ORG = "org-1"


@pytest.fixture(autouse=True)
def _model_class_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.settings import get_settings

    path = tmp_path / "model-management.json"
    path.write_text(
        json.dumps({"classes": {"builder": {"model": "gpt-4o-mini"}, "reviewer": {"model": "gpt-4o-mini"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(get_settings(), "model_class_registry_path", str(path))


PARENT_ID = "11111111-1111-4111-8111-111111111111"
CHILD_ID = "22222222-2222-4222-9222-222222222222"
HASH_A = "a" * 64
HASH_B = "b" * 64


def identity(**overrides: Any) -> AgentIdentity:
    base = AgentIdentity(
        agent_id=PARENT_ID,
        agent_version_id=CHILD_ID,
        persona_id="python-reviewer",
        display_name="Python Reviewer",
        purpose="Reviews Python changes and reports what it could not verify.",
    )
    return replace(base, **overrides)


def role_snippet(**overrides: Any) -> SnippetVersionInput:
    base = SnippetVersionInput(
        id="sv-role",
        snippet_id="snip-role",
        slug="role-a",
        kind="role",
        version_no=1,
        body="Role body\n",
        name="Role A",
    )
    return replace(base, **overrides)


def guidance_snippet(**overrides: Any) -> SnippetVersionInput:
    base = SnippetVersionInput(
        id="sv-guide",
        snippet_id="snip-guide",
        slug="guide-a",
        kind="guidance",
        version_no=1,
        body="Guidance body\n",
        name="Guide A",
        config_json={"load": "always"},
    )
    return replace(base, **overrides)


def version(**overrides: Any) -> AgentVersionInput:
    base = AgentVersionInput(
        id=PARENT_ID,
        agent_id=PARENT_ID,
        organisation_id=ORG,
        version_no=1,
        status="published",
        kind="harness",
        harness="opencodev1",
        model_class="builder",
    )
    return replace(base, **overrides)


def child_version(**overrides: Any) -> AgentVersionInput:
    base = version(id=CHILD_ID, status="draft", parent_version_id=PARENT_ID)
    return replace(base, **overrides)


def root_version(**overrides: Any) -> AgentVersionInput:
    base = version(id=CHILD_ID, status="draft")
    return replace(base, **overrides)


def mcp_server(**overrides: Any) -> McpServerInput:
    base = McpServerInput(
        mcp_server_id="mcp-1",
        bundle_id="github",
        transport="stdio",
        approval_status="approved",
        observed_tools_hash=HASH_A,
        command="npx",
        args=("-y", "server"),
        env_refs={"GITHUB_TOKEN": "GITHUB_TOKEN"},
    )
    return replace(base, **overrides)


def mcp_include(server: McpServerInput | None = None, **overrides: Any) -> McpOperation:
    base = McpOperation(mode="include", mcp_server_id="mcp-1", server=server or mcp_server(), tools_hash=HASH_A, allowed_tools=("b_tool", "a_tool"))
    return replace(base, **overrides)


def unresolved_code(call: Any) -> str:
    with pytest.raises(AgentCompositionError) as exc_info:
        call()
    return exc_info.value.code


def test_validation_helpers_reject_bad_identifiers_and_digests() -> None:
    assert validate_identifier("good-id", "field")
    assert validate_safe_identifier("Agent:1.0", "field")
    assert validate_sha256(HASH_A, code="bad_hash", field="digest")
    assert unresolved_code(lambda: validate_identifier("Bad", "field")) == "agent_identifier_invalid"
    assert unresolved_code(lambda: validate_identifier(1, "field")) == "agent_identifier_invalid"
    assert unresolved_code(lambda: validate_identifier("a" * 65, "field")) == "agent_identifier_invalid"
    assert unresolved_code(lambda: validate_safe_identifier("", "field")) == "agent_identifier_invalid"
    assert unresolved_code(lambda: validate_safe_identifier("bad space", "field")) == "agent_identifier_invalid"
    assert unresolved_code(lambda: validate_sha256("ABC", code="bad_hash", field="digest")) == "bad_hash"
    assert unresolved_code(lambda: validate_sha256(5, code="bad_hash", field="digest")) == "bad_hash"


def test_literal_secret_scanner_matches_prefix_jwt_long_tokens_and_private_keys() -> None:
    ghp_token = "ghp_" + "a" * 36
    assert looks_secret_shaped("sk_live_abcdefghijklmnop")
    assert looks_secret_shaped("rk_live_abcdefghijklmnop")
    assert looks_secret_shaped("ASIAABCDEFGHIJKLMNOP")
    assert looks_secret_shaped("postgres://user:hunter2@db:5432/app")
    assert looks_secret_shaped("glpat-abcdefghijklmnopqrst")
    assert looks_secret_shaped("eyJhbGciOiJIUzI1NiJ9.payload.signature")
    assert looks_secret_shaped("abcdefghijklmnopqrstuvwxyz0123456789")
    assert not looks_secret_shaped("abcdefghijklmnopqrstuvwxyz")
    assert not looks_secret_shaped("short")
    assert not looks_secret_shaped("")
    assert not looks_secret_shaped("task-12345678901234567890")
    with pytest.raises(AgentCompositionError) as exc_info:
        assert_no_literal_secret(f"use `{ghp_token}` here", subject="body")
    assert exc_info.value.code == "agent_literal_secret"
    assert "ghp_" not in str(exc_info.value)
    assert unresolved_code(lambda: assert_no_literal_secret("-----BEGIN PRIVATE KEY-----\nabc", subject="body")) == "agent_literal_secret"
    assert_no_literal_secret("ordinary prose", subject="body")
    assert contains_literal_secret(f'{{"token":"{ghp_token}"}}')
    assert contains_literal_secret(f"--token={ghp_token}")
    assert contains_literal_secret(f"https://x.test/#{ghp_token}")
    assert contains_literal_secret("Authorization: Bearer abcdef0123456789abcdef")
    assert contains_literal_secret("postgres://user:hunter2@db:5432/app")
    assert contains_literal_secret("ASIAABCDEFGHIJKLMNOP")
    assert contains_literal_secret("rk_live_abcdefghijklmnop")
    assert contains_literal_secret("glpat-abcdefghijklmnopqrst")
    assert contains_literal_secret("sk-proj-abcdefghijklmnopqrstuvwxyz")
    assert contains_literal_secret("npm_abcdefghijklmnop")
    assert contains_literal_secret("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature")
    assert contains_literal_secret("abcdefghijklmnopqrstuvwxyz0123456789")
    assert contains_literal_secret("jwt eyJhbGciOiJIUzI1NiJ9.payload.signature")
    assert not contains_literal_secret("ordinary prose without credentials")
    assert not contains_literal_secret("Use Bearer authentication")
    assert not contains_literal_secret("Authorization: Bearer token")
    assert not contains_literal_secret("task-12345678901234567890")
    assert not contains_literal_secret("a" * 40)
    assert not contains_literal_secret("")
    long_benign = "ordinary prose " * 400
    assert not contains_literal_secret(long_benign)
    assert contains_literal_secret(f"{long_benign} rk_live_abcdefghijklmnop")


def test_secret_reference_normalisation_accepts_reference_forms_only() -> None:
    assert normalise_secret_reference("secretref://VAULT_KEY", field="ref") == "secretref://VAULT_KEY"
    assert normalise_secret_reference(" {{ secrets.MY_TOKEN }} ", field="ref") == "secretref://MY_TOKEN"
    assert unresolved_code(lambda: normalise_secret_reference("literal-value", field="ref")) == "agent_secret_ref_invalid"
    assert unresolved_code(lambda: normalise_secret_reference(None, field="ref")) == "agent_secret_ref_invalid"
    assert unresolved_code(lambda: normalise_secret_reference("secretref://", field="ref")) == "agent_secret_ref_invalid"
    assert unresolved_code(lambda: normalise_secret_reference("secretref://has space", field="ref")) == "agent_secret_ref_invalid"


def test_snippet_body_normalisation_and_validation() -> None:
    assert normalise_snippet_body("line\r\nnext\r", "role", subject="s") == "line\nnext\n"
    assert normalise_snippet_body("\n\nline\n\n", "guidance", subject="s") == "line\n"
    assert unresolved_code(lambda: normalise_snippet_body("   \n", "role", subject="s")) == "agent_snippet_invalid"
    assert unresolved_code(lambda: normalise_snippet_body(5, "role", subject="s")) == "agent_snippet_invalid"
    assert unresolved_code(lambda: normalise_snippet_body("\ufefftext", "role", subject="s")) == "agent_snippet_invalid"
    assert unresolved_code(lambda: normalise_snippet_body("bad\x00", "role", subject="s")) == "agent_snippet_invalid"
    assert unresolved_code(lambda: normalise_snippet_body("\ud800", "role", subject="s")) == "agent_snippet_invalid"
    assert unresolved_code(lambda: normalise_snippet_body("sk_live_abcdefghijklmnop", "role", subject="s")) == "agent_literal_secret"


def test_agent_file_path_validation() -> None:
    assert validate_agent_file_path("skill/review/SKILL.md") == "skill/review/SKILL.md"
    assert validate_agent_file_path("command/check.md") == "command/check.md"
    assert validate_agent_file_path("hook/audit.jsonc") == "hook/audit.jsonc"
    bad_paths: list[Any] = [None, "", "a" * 513, "skill\\review\\SKILL.md", "/etc/passwd", "C:/x", "skill/review/\x01x", "skill/review/../x", "skill//x/y", "skill/.hidden/x", "rules/x.md", "command/check.txt", "hook/audit.md", "skill/only"]
    for bad in bad_paths:
        assert unresolved_code(lambda bad=bad: validate_agent_file_path(bad)) == "agent_file_path_unsafe"
    assert unresolved_code(lambda: validate_agent_file_path("skill/Bad/SKILL.md")) == "agent_identifier_invalid"


def test_guidance_config_validation_covers_all_modes() -> None:
    snippets = {
        "sv": guidance_snippet(config_json={"load": "scoped", "scope": ["src/**", "docs/**"], "emit": "native", "directory": "docs"}),
    }
    op = SnippetOperation(mode="include", target_key="g", snippet_version_id="sv", ordinal=0)
    resolved = resolve_composition(version(snippets=(op,)), {}, snippets=snippets)
    assert resolved.guidance_snippets[0].config_json == {"load": "scoped", "emit": "native", "scope": ["docs/**", "src/**"], "safety": False, "directory": "docs"}
    defaulted = resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(name=None, config_json=None)})
    assert defaulted.guidance_snippets[0].config_json == {"load": "always", "emit": "router", "scope": [], "safety": False}
    assert defaulted.guidance_snippets[0].name == "guide-a"
    safety = resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(config_json={"safety": True})})
    assert safety.guidance_snippets[0].config_json["safety"] is True
    invalid_configs: list[Any] = [
        "not-a-map",
        {"unknown": True},
        {"load": "sometimes"},
        {"emit": "elsewhere"},
        {"scope": ["src/**"]},
        {"load": "scoped", "scope": []},
        {"load": "scoped", "scope": ["src/**", 3]},
        {"load": "scoped", "scope": ["src/**"], "directory": "src"},
        {"load": "always", "scope": ["src/**"]},
        {"load": "scoped", "scope": ["src/**"], "directory": "docs", "emit": "router"},
        {"load": "scoped", "scope": ["src/**"], "directory": "docs"},
        {"emit": "native", "directory": "docs"},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": "."},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": "src/./docs"},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": ".farna-guidance"},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": "node_modules/x"},
        {"safety": "yes"},
        {"load": "scoped", "scope": ["src/**"], "safety": True},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": "docs", "safety": True},
        {"load": "scoped", "scope": ["src/**"], "emit": "native", "directory": "docs\nx"},
    ]
    for config in invalid_configs:
        assert unresolved_code(lambda config=config: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(config_json=config)})) == "agent_guidance_config_invalid"
    scope_errors: list[Any] = [["/abs"], ["C:/x"], ["\\\\unc\\x"], ["a\\b"], ["src/../x"], ["src//x"], [" padded"], [""], ["src/**", "src/**"], ["src/\n**"], ["src/\x7f**"]]
    for scope in scope_errors:
        assert unresolved_code(lambda scope=scope: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(config_json={"load": "scoped", "scope": scope})})) == "agent_guidance_config_invalid"
    assert unresolved_code(lambda: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(name="", config_json={"load": "always"})})) == "agent_guidance_config_invalid"
    assert unresolved_code(lambda: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(name="x" * 81, config_json={"load": "always"})})) == "agent_guidance_config_invalid"
    assert unresolved_code(lambda: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": guidance_snippet(name="Guide\nA", config_json={"load": "always"})})) == "agent_guidance_config_invalid"


def test_snippet_input_validation_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    op = SnippetOperation(mode="include", target_key="t", snippet_version_id="sv", ordinal=0)
    bad_inputs: list[tuple[SnippetVersionInput, str]] = [
        (role_snippet(kind="other"), "agent_snippet_invalid"),
        (role_snippet(id=""), "agent_snippet_invalid"),
        (role_snippet(snippet_id=""), "agent_snippet_invalid"),
        (role_snippet(version_no=0), "agent_snippet_invalid"),
        (role_snippet(slug="Bad"), "agent_identifier_invalid"),
        (role_snippet(body_sha256="bad"), "agent_snippet_invalid"),
        (role_snippet(body_sha256=HASH_A), "agent_snippet_hash_mismatch"),
        (role_snippet(config_json={"load": "always"}), "agent_snippet_invalid"),
        (role_snippet(name=""), "agent_snippet_invalid"),
        (role_snippet(name="Role\nA"), "agent_snippet_invalid"),
    ]
    for snippet, code in bad_inputs:
        assert unresolved_code(lambda snippet=snippet: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": snippet})) == code
    matching = role_snippet(body_sha256=hashlib.sha256(b"Role body\n").hexdigest())
    resolved = resolve_composition(version(snippets=(op,)), {}, snippets={"sv": matching})
    assert resolved.role_snippets[0].body_sha256 == hashlib.sha256(b"Role body\n").hexdigest()
    monkeypatch.setattr("farna.core.agent_composition.MAX_SNIPPET_BYTES", 4)
    too_large = role_snippet(body="12345\n")
    assert unresolved_code(lambda: resolve_composition(version(snippets=(op,)), {}, snippets={"sv": too_large})) == "agent_snippet_invalid"


def test_chain_validation_missing_foreign_unpublished_kind_cycle_and_depth() -> None:
    base = child_version(parent_version_id="missing")
    assert unresolved_code(lambda: resolve_composition(base, {}, snippets={})) == "agent_version_missing"
    foreign = version(organisation_id="other")
    assert unresolved_code(lambda: resolve_composition(child_version(), {PARENT_ID: foreign}, snippets={})) == "agent_parent_cross_org"
    draft = version(status="draft")
    assert unresolved_code(lambda: resolve_composition(child_version(), {PARENT_ID: draft}, snippets={})) == "agent_version_unpublished"
    inline = version(kind="inline_llm")
    assert unresolved_code(lambda: resolve_composition(child_version(), {PARENT_ID: inline}, snippets={})) == "agent_kind_mismatch"
    assert unresolved_code(lambda: resolve_composition(root_version(parent_version_id=CHILD_ID), {}, snippets={})) == "agent_parent_cycle"
    loop_a = version(id="a", parent_version_id="b")
    loop_b = version(id="b", parent_version_id="a")
    loop_child = child_version(id="c", parent_version_id="a")
    assert unresolved_code(lambda: resolve_composition(loop_child, {"a": loop_a, "b": loop_b}, snippets={})) == "agent_parent_cycle"
    assert unresolved_code(lambda: resolve_composition(version(status="bogus"), {}, snippets={})) == "agent_version_invalid_status"
    chain_ancestors: dict[str, AgentVersionInput] = {}
    for index in range(8):
        ancestor_id = f"ancestor-{index}"
        parent_id = None if index == 0 else f"ancestor-{index - 1}"
        chain_ancestors[ancestor_id] = version(id=ancestor_id, parent_version_id=parent_id, agent_id=ancestor_id)
    deepest_child = child_version(parent_version_id="ancestor-7")
    assert resolve_composition(deepest_child, chain_ancestors, snippets={}).harness == "opencodev1"
    chain_ancestors["ancestor-8"] = version(id="ancestor-8", parent_version_id="ancestor-7", agent_id="ancestor-8")
    too_deep = child_version(parent_version_id="ancestor-8")
    assert unresolved_code(lambda: resolve_composition(too_deep, chain_ancestors, snippets={})) == "agent_parent_depth_exceeded"


def test_harness_and_model_class_rules() -> None:
    assert unresolved_code(lambda: resolve_composition(version(kind="bogus"), {}, snippets={})) == "agent_kind_unsupported"
    assert unresolved_code(lambda: resolve_composition(version(kind="inline_llm"), {}, snippets={})) == "agent_kind_unsupported"
    assert unresolved_code(lambda: resolve_composition(version(harness="other"), {}, snippets={})) == "agent_harness_unsupported"
    assert unresolved_code(lambda: resolve_composition(child_version(harness="claudecode"), {PARENT_ID: version()}, snippets={})) == "agent_harness_change_not_allowed"
    assert unresolved_code(lambda: resolve_composition(version(harness=None), {}, snippets={})) == "agent_harness_missing"
    assert unresolved_code(lambda: resolve_composition(version(model_class=None), {}, snippets={})) == "agent_model_class_missing"
    assert unresolved_code(lambda: resolve_composition(version(model_class="Bad"), {}, snippets={})) == "agent_identifier_invalid"
    parent_without_fields = version(harness=None, model_class=None)
    child_with_fields = child_version(harness="opencodev1", model_class="builder")
    resolved = resolve_composition(child_with_fields, {PARENT_ID: parent_without_fields}, snippets={})
    assert resolved.harness == "opencodev1"
    assert resolved.model_class == "builder"
    child_same = child_version(model_class="builder")
    assert resolve_composition(child_same, {PARENT_ID: version()}, snippets={}).model_class == "builder"
    child_new_model = child_version(model_class="reviewer")
    assert resolve_composition(child_new_model, {PARENT_ID: version()}, snippets={}).model_class == "reviewer"
    assert unresolved_code(lambda: resolve_composition(version(required_environment_capabilities=("bad capability",)), {}, snippets={})) == "agent_capability_invalid"


def test_snippet_merge_rules_override_append_remove_union_and_errors() -> None:
    role_one = role_snippet(id="r1", snippet_id="sr1", slug="role-a")
    role_two = role_snippet(id="r2", snippet_id="sr2", slug="role-b", body="Second role\n", name=None)
    guidance_same = guidance_snippet(id="g1")
    guidance_new_version = guidance_snippet(id="g1-v2", body="Guidance v2\n")
    guidance_other = guidance_snippet(id="g2", snippet_id="snip-guide-2", slug="guide-b", body="Guide B\n", name=None)
    snippets = {"r1": role_one, "r2": role_two, "g1": guidance_same, "g1-v2": guidance_new_version, "g2": guidance_other}
    parent = version(
        snippets=(
            SnippetOperation(mode="include", target_key="role-a", snippet_version_id="r1", ordinal=0),
            SnippetOperation(mode="append", target_key="guide-a", snippet_version_id="g1", ordinal=1),
        ),
        permissions={"read": "allow", "write": "allow", "edit": "allow", "shell": "deny"},
        required_environment_capabilities=("harness:opencodev1", "model:builder"),
    )
    child = child_version(
        snippets=(
            SnippetOperation(mode="include", target_key="role-b", snippet_version_id="r2", ordinal=0),
            SnippetOperation(mode="override", target_key="role-a", snippet_version_id="r1", ordinal=1),
            SnippetOperation(mode="append", target_key="guide-b", snippet_version_id="g2", ordinal=2),
        ),
        permissions={"read": "ask", "write": "allow", "shell": "allow", "edit": None, "task": "deny"},
        required_environment_capabilities=("extra",),
    )
    resolved = resolve_composition(child, {PARENT_ID: parent}, snippets=snippets)
    assert [entry.slug for entry in resolved.role_snippets] == ["role-a", "role-b"]
    assert resolved.role_snippets[0].origin == "override"
    assert [entry.slug for entry in resolved.guidance_snippets] == ["guide-a", "guide-b"]
    assert resolved.guidance_snippets[0].origin == "parent"
    assert resolved.permissions == {"read": "ask", "shell": "deny", "task": "deny", "write": "allow"}
    assert "edit" not in resolved.permissions
    assert resolved.permissions["write"] == "allow"
    assert resolved.permissions["shell"] == "deny"
    assert resolved.required_capabilities == ("extra", "harness:opencodev1", "model:builder")
    assert resolved.provenance["parent"]["chain"] == [PARENT_ID]
    assert resolved.provenance["parent"]["depth"] == 1
    assert resolved.provenance["override"]
    assert resolved.provenance["removed"]
    assert resolved.provenance["snippet"]
    remove_child = child_version(snippets=(SnippetOperation(mode="remove", target_key="guide-a", ordinal=0), SnippetOperation(mode="remove", target_key="role-a", ordinal=1)))
    removed = resolve_composition(remove_child, {PARENT_ID: parent}, snippets=snippets)
    assert not removed.role_snippets
    assert not removed.guidance_snippets
    assert len(removed.provenance["removed"]) == 2
    dedupe_child = child_version(snippets=(SnippetOperation(mode="include", target_key="guide-a-copy", snippet_version_id="g1", ordinal=0),))
    deduped = resolve_composition(dedupe_child, {PARENT_ID: parent}, snippets=snippets)
    assert len(deduped.guidance_snippets) == 1
    same_version_identity = child_version(snippets=(SnippetOperation(mode="include", target_key="guide-a-v2", snippet_version_id="g1-v2", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(same_version_identity, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_duplicate_identity"
    duplicate_override = child_version(snippets=(SnippetOperation(mode="include", target_key="role-a", snippet_version_id="r2", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(duplicate_override, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_duplicate_target"
    override_guidance = child_version(snippets=(SnippetOperation(mode="override", target_key="guide-a", snippet_version_id="g1-v2", ordinal=0),))
    assert resolve_composition(override_guidance, {PARENT_ID: parent}, snippets=snippets).guidance_snippets[0].body == "Guidance v2\n"
    kind_mismatch = child_version(snippets=(SnippetOperation(mode="override", target_key="role-a", snippet_version_id="g1", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(kind_mismatch, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_kind_mismatch"
    missing_override = child_version(snippets=(SnippetOperation(mode="override", target_key="absent", snippet_version_id="r1", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(missing_override, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_override_target_missing"
    missing_remove = child_version(snippets=(SnippetOperation(mode="remove", target_key="absent", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(missing_remove, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_remove_target_missing"
    missing_snippet = root_version(snippets=(SnippetOperation(mode="include", target_key="x", snippet_version_id="missing", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(missing_snippet, {}, snippets=snippets)) == "agent_snippet_missing"
    missing_override_snippet = child_version(snippets=(SnippetOperation(mode="override", target_key="role-a", snippet_version_id="missing", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(missing_override_snippet, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_missing"
    bad_mode = root_version(snippets=(SnippetOperation(mode="weird", target_key="x", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(bad_mode, {}, snippets=snippets)) == "agent_snippet_mode_invalid"
    bad_target = root_version(snippets=(SnippetOperation(mode="include", target_key="", snippet_version_id="r1", ordinal=0),))
    assert unresolved_code(lambda: resolve_composition(bad_target, {}, snippets=snippets)) == "agent_snippet_invalid"
    bad_ordinal = root_version(snippets=(SnippetOperation(mode="include", target_key="x", snippet_version_id="r1", ordinal=-1),))
    assert unresolved_code(lambda: resolve_composition(bad_ordinal, {}, snippets=snippets)) == "agent_snippet_ordinal_duplicate"
    duplicate_ordinal = root_version(
        snippets=(
            SnippetOperation(mode="include", target_key="x", snippet_version_id="r1", ordinal=0),
            SnippetOperation(mode="include", target_key="y", snippet_version_id="r2", ordinal=0),
        )
    )
    assert unresolved_code(lambda: resolve_composition(duplicate_ordinal, {}, snippets=snippets)) == "agent_snippet_ordinal_duplicate"
    reused = root_version(
        snippets=(
            SnippetOperation(mode="include", target_key="x", snippet_version_id="r1", ordinal=0),
            SnippetOperation(mode="include", target_key="y", snippet_version_id="r1", ordinal=1),
        )
    )
    assert len(resolve_composition(reused, {}, snippets=snippets).role_snippets) == 2
    append_ordered = child_version(
        snippets=(
            SnippetOperation(mode="append", target_key="guide-b", snippet_version_id="g2", ordinal=0),
            SnippetOperation(mode="include", target_key="role-b", snippet_version_id="r2", ordinal=5),
        )
    )
    ordered = resolve_composition(append_ordered, {PARENT_ID: parent}, snippets=snippets)
    assert [entry.slug for entry in ordered.role_snippets] == ["role-a", "role-b"]
    assert [entry.slug for entry in ordered.guidance_snippets] == ["guide-a", "guide-b"]
    duplicate_override_remove = child_version(
        snippets=(
            SnippetOperation(mode="override", target_key="role-a", snippet_version_id="r1", ordinal=0),
            SnippetOperation(mode="remove", target_key="role-a", ordinal=1),
        )
    )
    assert unresolved_code(lambda: resolve_composition(duplicate_override_remove, {PARENT_ID: parent}, snippets=snippets)) == "agent_snippet_duplicate_operation"


def test_file_merge_rules_hashes_override_remove_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    skill_content = "---\nkind: skill\nid: review\ndescription: Reviews\n---\n\nBody\n"
    parent = version(
        files=(
            FileOperation(path="skill/review/SKILL.md", content=skill_content),
            FileOperation(path="skill/review/extra.txt", content="extra\r\n"),
            FileOperation(path="command/old.md", content="old\n"),
            FileOperation(path="hook/audit.jsonc", content='{"kind":"hook"}\n'),
        )
    )
    child = child_version(
        files=(
            FileOperation(path="skill/review/SKILL.md", content="replacement\n"),
            FileOperation(path="skill/review/new.txt", content="new\n", sha256=hashlib.sha256(b"new\n").hexdigest()),
            FileOperation(path="command/old.md", mode="remove"),
            FileOperation(path="hook/audit.jsonc", mode="override", content="override\n"),
        )
    )
    resolved = resolve_composition(child, {PARENT_ID: parent}, snippets={})
    files = {entry.path: entry for entry in resolved.files}
    assert files["skill/review/SKILL.md"].origin == "override"
    assert files["skill/review/SKILL.md"].content == "replacement\n"
    assert files["skill/review/extra.txt"].content == "extra\n"
    assert files["skill/review/new.txt"].origin == "version"
    assert files["hook/audit.jsonc"].origin == "override"
    assert "command/old.md" not in files
    assert len(resolved.provenance["override"]) >= 2
    assert resolved.provenance["removed"]
    duplicate = root_version(files=(FileOperation(path="skill/review/SKILL.md", content="a\n"), FileOperation(path="skill/review/skill.md", content="b\n")))
    assert unresolved_code(lambda: resolve_composition(duplicate, {}, snippets={})) == "agent_file_duplicate_path"
    for bad_content in ("", "bad\x00", "\ufeffx", "\ud800", "sk_live_abcdefghijklmnop"):
        op = FileOperation(path="command/c.md", content=bad_content)
        child_bad = root_version(files=(op,))
        expected = "agent_literal_secret" if bad_content == "sk_live_abcdefghijklmnop" else "agent_file_invalid"
        assert unresolved_code(lambda child_bad=child_bad: resolve_composition(child_bad, {}, snippets={})) == expected
    assert unresolved_code(lambda: resolve_composition(root_version(files=(FileOperation(path="command/c.md", content=None),)), {}, snippets={})) == "agent_file_missing_content"
    assert unresolved_code(lambda: resolve_composition(root_version(files=(FileOperation(path="command/c.md", content=5),)), {}, snippets={})) == "agent_file_invalid"
    bad_mode = root_version(files=(FileOperation(path="command/c.md", mode="bad", content="x\n"),))
    assert unresolved_code(lambda: resolve_composition(bad_mode, {}, snippets={})) == "agent_file_mode_invalid"
    bad_hash_shape = root_version(files=(FileOperation(path="command/c.md", content="x\n", sha256="bad"),))
    assert unresolved_code(lambda: resolve_composition(bad_hash_shape, {}, snippets={})) == "agent_file_hash_mismatch"
    bad_hash = root_version(files=(FileOperation(path="command/c.md", content="x\n", sha256=HASH_A),))
    assert unresolved_code(lambda: resolve_composition(bad_hash, {}, snippets={})) == "agent_file_hash_mismatch"
    override_missing = child_version(files=(FileOperation(path="command/c.md", mode="override", content="x\n"),))
    assert unresolved_code(lambda: resolve_composition(override_missing, {PARENT_ID: parent}, snippets={})) == "agent_file_override_target_missing"
    remove_missing = child_version(files=(FileOperation(path="command/c.md", mode="remove"),))
    assert unresolved_code(lambda: resolve_composition(remove_missing, {PARENT_ID: parent}, snippets={})) == "agent_file_remove_target_missing"
    monkeypatch.setattr("farna.core.agent_composition.MAX_FILE_BYTES", 4)
    too_large = root_version(files=(FileOperation(path="command/c.md", content="12345\n"),))
    assert unresolved_code(lambda: resolve_composition(too_large, {}, snippets={})) == "agent_file_invalid"
    monkeypatch.undo()
    too_many = root_version(files=tuple(FileOperation(path=f"command/c{index}.md", content="x\n") for index in range(2)))
    monkeypatch.setattr("farna.core.agent_composition.MAX_RESOURCE_FILES", 1)
    assert unresolved_code(lambda: resolve_composition(too_many, {}, snippets={})) == "agent_file_count_exceeded"


def test_mcp_merge_rules_validation_and_errors() -> None:
    parent = version(mcp_servers=(mcp_include(allowed_tools=("a_tool",)),))
    stdio_resolved = resolve_composition(version(mcp_servers=(mcp_include(),)), {}, snippets={})
    server = stdio_resolved.mcp_servers[0]
    assert server.allowed_tools == ("a_tool", "b_tool")
    assert server.env_refs == {"GITHUB_TOKEN": "GITHUB_TOKEN"}
    minimal_stdio = resolve_composition(version(mcp_servers=(mcp_include(server=mcp_server(args=(), env_refs=None), tools_hash=None, allowed_tools=()),)), {}, snippets={})
    assert not minimal_stdio.mcp_servers[0].args
    http_server = mcp_server(bundle_id="docs", transport="http", command=None, args=(), env_refs=None, header_refs={"Authorization": "DOCS_TOKEN"}, endpoint="https://mcp.example.test/sse")
    http_resolved = resolve_composition(version(mcp_servers=(mcp_include(server=http_server, allowed_tools=()),)), {}, snippets={})
    assert http_resolved.mcp_servers[0].header_refs == {"Authorization": "DOCS_TOKEN"}
    minimal_http = mcp_server(bundle_id="docs", transport="http", command=None, args=(), env_refs=None, header_refs=None, endpoint="https://mcp.example.test/sse")
    http_no_headers = resolve_composition(version(mcp_servers=(mcp_include(server=minimal_http, allowed_tools=()),)), {}, snippets={})
    assert not http_no_headers.mcp_servers[0].header_refs
    repin = child_version(mcp_servers=(McpOperation(mode="repin", mcp_server_id="mcp-1", server=mcp_server(), tools_hash=HASH_A, allowed_tools=("c_tool",)),))
    repinned = resolve_composition(repin, {PARENT_ID: parent}, snippets={})
    assert repinned.mcp_servers[0].allowed_tools == ("c_tool",)
    assert repinned.mcp_servers[0].origin == "override"
    assert repinned.provenance["override"]
    removed = resolve_composition(child_version(mcp_servers=(McpOperation(mode="remove", mcp_server_id="mcp-1"),)), {PARENT_ID: parent}, snippets={})
    assert not removed.mcp_servers
    assert removed.provenance["removed"]
    assert unresolved_code(lambda: resolve_composition(root_version(mcp_servers=(McpOperation(mode="remove", mcp_server_id="mcp-1"),)), {}, snippets={})) == "agent_mcp_remove_target_missing"
    assert unresolved_code(lambda: resolve_composition(root_version(mcp_servers=(McpOperation(mode="repin", mcp_server_id="mcp-1", server=mcp_server()),)), {}, snippets={})) == "agent_mcp_override_target_missing"
    changed_pin = child_version(mcp_servers=(McpOperation(mode="repin", mcp_server_id="mcp-1", server=mcp_server(observed_tools_hash=HASH_B), tools_hash=HASH_B),))
    assert unresolved_code(lambda: resolve_composition(changed_pin, {PARENT_ID: parent}, snippets={})) == "agent_mcp_tools_changed"
    duplicate_child_include = child_version(mcp_servers=(mcp_include(),))
    assert unresolved_code(lambda: resolve_composition(duplicate_child_include, {PARENT_ID: parent}, snippets={})) == "agent_mcp_duplicate"
    two_server_parent = version(mcp_servers=(mcp_include(), McpOperation(mode="include", mcp_server_id="mcp-2", server=mcp_server(mcp_server_id="mcp-2", bundle_id="other"))))
    repin_collision = child_version(mcp_servers=(McpOperation(mode="repin", mcp_server_id="mcp-1", server=mcp_server(bundle_id="other"), tools_hash=HASH_A, allowed_tools=()),))
    assert unresolved_code(lambda: resolve_composition(repin_collision, {PARENT_ID: two_server_parent}, snippets={})) == "agent_mcp_bundle_id_duplicate"
    bad_ops: list[tuple[McpOperation, str]] = [
        (McpOperation(mode="bad", mcp_server_id="mcp-1"), "agent_mcp_mode_invalid"),
        (McpOperation(mode="include", mcp_server_id=""), "agent_mcp_invalid"),
        (McpOperation(mode="include", mcp_server_id="mcp-1", server=None), "agent_mcp_invalid"),
        (McpOperation(mode="include", mcp_server_id="other", server=mcp_server()), "agent_mcp_invalid"),
    ]
    duplicate_second = McpOperation(mode="include", mcp_server_id="mcp-2", server=mcp_server(mcp_server_id="mcp-2", bundle_id="other"))
    dup_resolved = resolve_composition(version(mcp_servers=(mcp_include(), duplicate_second)), {}, snippets={})
    assert len(dup_resolved.mcp_servers) == 2
    for op, code in bad_ops:
        assert unresolved_code(lambda op=op: resolve_composition(version(mcp_servers=(op,)), {}, snippets={})) == code
    duplicate_ops = version(mcp_servers=(mcp_include(), mcp_include()))
    assert unresolved_code(lambda: resolve_composition(duplicate_ops, {}, snippets={})) == "agent_mcp_duplicate_operation"
    duplicate_bundle = version(mcp_servers=(mcp_include(), McpOperation(mode="include", mcp_server_id="mcp-2", server=mcp_server(mcp_server_id="mcp-2", bundle_id="github"))))
    assert unresolved_code(lambda: resolve_composition(duplicate_bundle, {}, snippets={})) == "agent_mcp_bundle_id_duplicate"
    invalid_servers: list[tuple[McpServerInput, str]] = [
        (mcp_server(mcp_server_id=""), "agent_mcp_invalid"),
        (mcp_server(bundle_id="Bad"), "agent_identifier_invalid"),
        (mcp_server(transport="sse"), "agent_mcp_transport_unsupported"),
        (mcp_server(approval_status="unapproved"), "agent_mcp_unapproved"),
        (mcp_server(observed_tools_hash=None), "agent_mcp_tools_hash_invalid"),
        (mcp_server(observed_tools_hash="bad"), "agent_mcp_tools_hash_invalid"),
        (mcp_server(command=None), "agent_mcp_invalid"),
        (mcp_server(command="bad command"), "agent_mcp_invalid"),
        (mcp_server(command="x" * 2049), "agent_mcp_invalid"),
        (mcp_server(command="bad\x01command"), "agent_mcp_invalid"),
        (mcp_server(endpoint="https://x.test"), "agent_mcp_invalid"),
        (mcp_server(command="sk_live_abcdefghijklmnop"), "agent_literal_secret"),
        (mcp_server(args=("",)), "agent_mcp_invalid"),
        (mcp_server(args=("bad\x00",)), "agent_mcp_invalid"),
        (mcp_server(args=("sk_live_abcdefghijklmnop",)), "agent_literal_secret"),
        (mcp_server(args=("x" * 2049,)), "agent_mcp_invalid"),
        (mcp_server(args=("bad\x01arg",)), "agent_mcp_invalid"),
        (mcp_server(args=tuple("x" for _ in range(65))), "agent_mcp_invalid"),
        (mcp_server(header_refs={"Authorization": "TOKEN"}), "agent_mcp_invalid"),
        (mcp_server(env_refs={"": "TOKEN"}), "agent_mcp_invalid"),
        (mcp_server(env_refs={"KEY": "lower"}), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint=None), "agent_mcp_invalid"),
        (mcp_server(transport="http", command="npx", args=(), env_refs=None, endpoint="https://x.test"), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=("x",), env_refs=None, endpoint="https://x.test"), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="ftp://x.test"), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="https://user:pass@x.test"), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="https://x.test/sk_live_abcdefghijklmnop"), "agent_literal_secret"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="https://x.test/?token=ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"), "agent_literal_secret"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="https://x.test/#ghp_abcdefghijklmnopqrstuvwxyz0123456789AB"), "agent_literal_secret"),
        (mcp_server(transport="http", command=None, args=(), env_refs={"KEY": "TOKEN"}, endpoint="https://x.test"), "agent_mcp_invalid"),
        (mcp_server(transport="http", command=None, args=(), env_refs=None, header_refs={"Authorization": "lower"}, endpoint="https://x.test"), "agent_mcp_invalid"),
    ]
    for server_input, code in invalid_servers:
        op = mcp_include(server=server_input, tools_hash=None, allowed_tools=())
        assert unresolved_code(lambda op=op: resolve_composition(version(mcp_servers=(op,)), {}, snippets={})) == code
    assert unresolved_code(lambda: resolve_composition(version(mcp_servers=(mcp_include(tools_hash="bad"),)), {}, snippets={})) == "agent_mcp_tools_hash_invalid"
    assert unresolved_code(lambda: resolve_composition(version(mcp_servers=(mcp_include(tools_hash=HASH_B),)), {}, snippets={})) == "agent_mcp_tools_changed"
    for tools in (["read"], ("",), (" spaced",), ("a", "a")):
        op = mcp_include(allowed_tools=tools)
        assert unresolved_code(lambda op=op: resolve_composition(version(mcp_servers=(op,)), {}, snippets={})) == "agent_mcp_invalid"
    assert unresolved_code(lambda: resolve_composition(version(mcp_servers=(mcp_include(server=mcp_server(transport="http", command=None, args=(), env_refs=None, endpoint="https://x.test", header_refs=["bad"]), tools_hash=None, allowed_tools=()),)), {}, snippets={})) == "agent_mcp_invalid"


def test_secret_ref_merge_rules_and_errors() -> None:
    parent = version(
        secret_refs=(
            SecretRefOperation(mode="include", env_var="api_key", secret_key="secretref://API_KEY", purpose="api"),
            SecretRefOperation(mode="include", env_var="OTHER_KEY", secret_key="{{ secrets.OTHER }}", purpose=None),
        )
    )
    resolved_parent = resolve_composition(parent, {}, snippets={})
    assert [entry.env_var for entry in resolved_parent.secret_refs] == ["API_KEY", "OTHER_KEY"]
    assert resolved_parent.secret_refs[0].secret_key == "secretref://API_KEY"
    assert resolved_parent.secret_refs[1].secret_key == "secretref://OTHER"
    child = child_version(
        secret_refs=(
            SecretRefOperation(mode="override", env_var="API_KEY", secret_key="secretref://NEW_KEY", purpose=None),
            SecretRefOperation(mode="remove", env_var="OTHER_KEY"),
            SecretRefOperation(mode="include", env_var="THIRD_KEY", secret_key="secretref://THIRD"),
        )
    )
    resolved = resolve_composition(child, {PARENT_ID: parent}, snippets={})
    by_env = {entry.env_var: entry for entry in resolved.secret_refs}
    assert by_env["API_KEY"].secret_key == "secretref://NEW_KEY"
    assert by_env["API_KEY"].origin == "override"
    assert "OTHER_KEY" not in by_env
    assert by_env["THIRD_KEY"].origin == "version"
    assert resolved.provenance["override"]
    assert resolved.provenance["removed"]
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="bad", env_var="X"),)), {}, snippets={})) == "agent_secret_ref_mode_invalid"
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="include", env_var="FARNA_CONTROL_X", secret_key="secretref://K"),)), {}, snippets={})) == "agent_secret_ref_env_invalid"
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="include", env_var="bad-name", secret_key="secretref://K"),)), {}, snippets={})) == "agent_secret_ref_env_invalid"
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="include", env_var="KEY", secret_key=None),)), {}, snippets={})) == "agent_secret_ref_invalid"
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="include", env_var="KEY", secret_key="secretref://K", purpose="x" * 256),)), {}, snippets={})) == "agent_secret_ref_invalid"
    assert unresolved_code(lambda: resolve_composition(root_version(secret_refs=(SecretRefOperation(mode="include", env_var="KEY", secret_key="secretref://K", purpose=5),)), {}, snippets={})) == "agent_secret_ref_invalid"
    duplicate = version(secret_refs=(SecretRefOperation(mode="include", env_var="KEY", secret_key="secretref://A"), SecretRefOperation(mode="include", env_var="key", secret_key="secretref://B")))
    assert unresolved_code(lambda: resolve_composition(duplicate, {}, snippets={})) == "agent_secret_ref_duplicate_operation"
    child_duplicate = child_version(secret_refs=(SecretRefOperation(mode="include", env_var="API_KEY", secret_key="secretref://A"),))
    assert unresolved_code(lambda: resolve_composition(child_duplicate, {PARENT_ID: parent}, snippets={})) == "agent_secret_ref_duplicate"
    assert unresolved_code(lambda: resolve_composition(child_version(secret_refs=(SecretRefOperation(mode="override", env_var="MISSING", secret_key="secretref://K"),)), {PARENT_ID: parent}, snippets={})) == "agent_secret_ref_override_target_missing"
    assert unresolved_code(lambda: resolve_composition(child_version(secret_refs=(SecretRefOperation(mode="remove", env_var="MISSING"),)), {PARENT_ID: parent}, snippets={})) == "agent_secret_ref_remove_target_missing"
    child_added_remove = root_version(secret_refs=(SecretRefOperation(mode="include", env_var="KEY", secret_key="secretref://A"), SecretRefOperation(mode="remove", env_var="KEY")))
    assert unresolved_code(lambda: resolve_composition(child_added_remove, {}, snippets={})) == "agent_secret_ref_duplicate_operation"


def test_permission_merge_stricter_wins_wildcard_remove_and_validation() -> None:
    parent = version(permissions={"read": "allow", "write": "allow", "edit": "allow", "shell": "deny", "task": "ask"})
    wildcard = resolve_composition(version(permissions={"*": "deny"}), {}, snippets={})
    assert set(wildcard.permissions) == {"read", "write", "edit", "shell", "network", "mcp", "task"}
    assert wildcard.permissions["read"] == "deny"
    child = child_version(permissions={"read": "allow", "write": "ask", "edit": None, "shell": "allow", "task": "deny", "mcp": "allow"})
    resolved = resolve_composition(child, {PARENT_ID: parent}, snippets={})
    assert resolved.permissions["read"] == "allow"
    assert resolved.permissions["write"] == "ask"
    assert resolved.permissions["shell"] == "deny"
    assert resolved.permissions["task"] == "deny"
    assert resolved.permissions["mcp"] == "allow"
    assert "edit" not in resolved.permissions
    assert resolved.provenance["override"]
    assert resolved.provenance["removed"]
    widen_remove = child_version(permissions={"shell": None})
    assert unresolved_code(lambda: resolve_composition(widen_remove, {PARENT_ID: parent}, snippets={})) == "agent_permission_widening"
    widen_remove_ask = child_version(permissions={"task": None})
    assert unresolved_code(lambda: resolve_composition(widen_remove_ask, {PARENT_ID: parent}, snippets={})) == "agent_permission_widening"
    remove_missing = child_version(permissions={"network": None})
    assert unresolved_code(lambda: resolve_composition(remove_missing, {PARENT_ID: parent}, snippets={})) == "agent_permission_remove_target_missing"
    invalid_permissions: list[Any] = [
        {"unknown": "allow"},
        {"*": None},
        {"read": "maybe"},
        {"read": 5},
        {"*": "allow", "read": "allow"},
    ]
    for permissions in invalid_permissions:
        assert unresolved_code(lambda permissions=permissions: resolve_composition(version(permissions=permissions), {}, snippets={})) == "agent_permission_invalid"
    assert unresolved_code(lambda: resolve_composition(version(permissions=["read"]), {}, snippets={})) == "agent_permission_invalid"
    assert not resolve_composition(version(permissions={}), {}, snippets={}).permissions


def test_resolve_and_preview_entrypoints_return_digests_and_provenance() -> None:
    snippets = {"sv-role": role_snippet(), "sv-guide": guidance_snippet()}
    parent = version(
        snippets=(SnippetOperation(mode="include", target_key="role-1", snippet_version_id="sv-role", ordinal=0),),
        files=(FileOperation(path="skill/review/SKILL.md", content="---\nkind: skill\nid: review\ndescription: Review\n---\n\nBody\n"),),
        permissions={"read": "allow"},
        required_environment_capabilities=("harness:opencodev1",),
    )
    child = child_version(
        snippets=(
            SnippetOperation(mode="include", target_key="guide-1", snippet_version_id="sv-guide", ordinal=0),
            SnippetOperation(mode="override", target_key="role-1", snippet_version_id="sv-role", ordinal=1),
        ),
        files=(FileOperation(path="skill/review/SKILL.md", content="updated\n"),),
        permissions={"read": "deny"},
        required_environment_capabilities=("model:builder",),
    )
    identity_value = identity()
    result = resolve_agent_version(child, {PARENT_ID: parent}, snippets=snippets, identity=identity_value, resolved_model_id="gpt-4o-mini")
    again = resolve_agent_version(child, {PARENT_ID: parent}, snippets=snippets, identity=identity_value, resolved_model_id="gpt-4o-mini")
    assert result.resolved_digest == again.resolved_digest
    assert result.bundle_digest == again.bundle_digest
    assert result.bundle_text == again.bundle_text
    assert result.bundle_digest == hashlib.sha256(result.bundle_text.encode()).hexdigest()
    assert result.resolved_json["agent"]["agentVersionId"] == CHILD_ID
    assert result.resolved_json["requiredEnvironmentCapabilities"] == ["harness:opencodev1", "model:builder"]
    preview = preview_agent_version(child, {PARENT_ID: parent}, snippets=snippets, identity=identity_value, resolved_model_id="gpt-4o-mini")
    assert preview.resolved_digest == result.resolved_digest
    assert set(preview.provenance) == {"version", "parent", "snippet", "override", "removed", "permission", "capability"}
    assert preview.provenance["version"]["versionId"] == CHILD_ID
    assert preview.provenance["parent"]["chain"] == [PARENT_ID]
    assert preview.provenance["parent"]["depth"] == 1
    assert preview.provenance["snippet"]
    assert preview.provenance["override"]
    root_preview = preview_agent_version(child_version(parent_version_id=None), {}, snippets=snippets, identity=identity_value, resolved_model_id="gpt-4o-mini")
    assert root_preview.provenance["parent"]["versionId"] is None
    assert root_preview.provenance["parent"]["depth"] == 0


def test_ancestor_operations_apply_without_entering_child_provenance() -> None:
    root_id = "root-root-root-root-root-root-root-root"
    parent_id = "parent-parent-parent-parent-parent-parent-parent"
    r_old = role_snippet(id="r-old", snippet_id="sr-old", slug="role-old", body="old role\n")
    r_new = role_snippet(id="r-new", snippet_id="sr-new", slug="role-new", body="new role\n", name=None)
    g_old = guidance_snippet(id="g-old", snippet_id="sg-old", slug="guide-old")
    root = version(
        id=root_id,
        agent_id=root_id,
        snippets=(
            SnippetOperation(mode="include", target_key="role-old", snippet_version_id="r-old", ordinal=0),
            SnippetOperation(mode="include", target_key="guide-old", snippet_version_id="g-old", ordinal=1),
        ),
        files=(
            FileOperation(path="skill/review/SKILL.md", content="old skill\n"),
            FileOperation(path="skill/review/extra.txt", content="old extra\n"),
            FileOperation(path="skill/review/removed.txt", content="remove me\n"),
        ),
        mcp_servers=(
            mcp_include(),
            McpOperation(mode="include", mcp_server_id="mcp-2", server=mcp_server(mcp_server_id="mcp-2", bundle_id="other")),
        ),
        secret_refs=(
            SecretRefOperation(mode="include", env_var="KEY_ONE", secret_key="secretref://OLD"),
            SecretRefOperation(mode="include", env_var="KEY_TWO", secret_key="secretref://TWO"),
        ),
        permissions={"read": "allow", "write": "allow"},
    )
    parent = version(
        id=parent_id,
        agent_id=root_id,
        version_no=2,
        parent_version_id=root_id,
        model_class="reviewer",
        snippets=(
            SnippetOperation(mode="override", target_key="role-old", snippet_version_id="r-new", ordinal=0),
            SnippetOperation(mode="remove", target_key="guide-old", ordinal=1),
        ),
        files=(
            FileOperation(path="skill/review/SKILL.md", mode="override", content="new skill\n"),
            FileOperation(path="skill/review/extra.txt", content="new extra\n"),
            FileOperation(path="skill/review/removed.txt", mode="remove"),
        ),
        mcp_servers=(
            McpOperation(mode="repin", mcp_server_id="mcp-1", server=mcp_server(), tools_hash=HASH_A, allowed_tools=("only_tool",)),
            McpOperation(mode="remove", mcp_server_id="mcp-2"),
        ),
        secret_refs=(
            SecretRefOperation(mode="override", env_var="KEY_ONE", secret_key="secretref://NEW"),
            SecretRefOperation(mode="remove", env_var="KEY_TWO"),
        ),
        permissions={"read": "deny", "write": None},
    )
    child = child_version(parent_version_id=parent_id, model_class=None)
    resolved = resolve_composition(child, {root_id: root, parent_id: parent}, snippets={"r-old": r_old, "r-new": r_new, "g-old": g_old})
    assert [entry.slug for entry in resolved.role_snippets] == ["role-new"]
    assert not resolved.guidance_snippets
    assert resolved.role_snippets[0].origin == "parent"
    assert resolved.model_class == "reviewer"
    assert {entry.path for entry in resolved.files} == {"skill/review/SKILL.md", "skill/review/extra.txt"}
    assert {entry.path: entry.origin for entry in resolved.files} == {"skill/review/SKILL.md": "parent", "skill/review/extra.txt": "parent"}
    assert [entry.mcp_server_id for entry in resolved.mcp_servers] == ["mcp-1"]
    assert resolved.mcp_servers[0].allowed_tools == ("only_tool",)
    assert resolved.mcp_servers[0].origin == "parent"
    assert [(entry.env_var, entry.secret_key) for entry in resolved.secret_refs] == [("KEY_ONE", "secretref://NEW")]
    assert resolved.secret_refs[0].origin == "parent"
    assert resolved.permissions == {"read": "deny"}
    assert not resolved.provenance["override"]
    assert not resolved.provenance["removed"]
    assert resolved.provenance["parent"]["chain"] == [root_id, parent_id]
    assert resolved.provenance["parent"]["depth"] == 2


def test_preview_provenance_identifies_child_added_permissions_and_capabilities() -> None:
    parent = version(
        permissions={"read": "allow", "edit": "allow"},
        required_environment_capabilities=("harness:opencodev1",),
    )
    child = child_version(
        permissions={"read": "ask", "write": "deny"},
        required_environment_capabilities=("harness:opencodev1", "model:builder"),
    )
    preview = preview_agent_version(child, {PARENT_ID: parent}, snippets={}, identity=identity(), resolved_model_id="gpt-4o-mini")
    assert preview.resolved_json["permissions"] == {"edit": "allow", "read": "ask", "write": "deny"}
    assert preview.resolved_json["requiredEnvironmentCapabilities"] == ["harness:opencodev1", "model:builder"]
    assert preview.provenance["permission"] == [
        {"targetKey": "edit", "value": "allow", "origin": "parent", "versionId": PARENT_ID},
        {"targetKey": "read", "value": "ask", "origin": "override", "versionId": CHILD_ID},
        {"targetKey": "write", "value": "deny", "origin": "version", "versionId": CHILD_ID},
    ]
    assert preview.provenance["capability"] == [
        {"targetKey": "harness:opencodev1", "origin": "parent", "versionId": PARENT_ID},
        {"targetKey": "model:builder", "origin": "version", "versionId": CHILD_ID},
    ]
    overrides = preview.provenance["override"]
    assert {"field": "permission", "targetKey": "write", "versionId": CHILD_ID, "previousVersionId": None, "value": "deny", "previousValue": None} in overrides
    assert {"field": "capability", "targetKey": "model:builder", "versionId": CHILD_ID, "previousVersionId": None, "value": "model:builder", "previousValue": None} in overrides
    assert {"field": "permission", "targetKey": "read", "versionId": CHILD_ID, "previousVersionId": PARENT_ID, "value": "ask", "previousValue": "allow"} in overrides
    root = preview_agent_version(child_version(parent_version_id=None, permissions={"read": "allow"}, required_environment_capabilities=("harness:opencodev1",)), {}, snippets={}, identity=identity(), resolved_model_id="gpt-4o-mini")
    assert root.provenance["permission"] == [{"targetKey": "read", "value": "allow", "origin": "version", "versionId": CHILD_ID}]
    assert root.provenance["capability"] == [{"targetKey": "harness:opencodev1", "origin": "version", "versionId": CHILD_ID}]
    assert {"field": "permission", "targetKey": "read", "versionId": CHILD_ID, "previousVersionId": None, "value": "allow", "previousValue": None} in root.provenance["override"]
