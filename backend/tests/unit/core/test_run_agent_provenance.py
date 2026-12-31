"""FAR-3530: run agent-pin provenance builder (derived/observed/reported)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.run_field_provenance import (
    AGENT_PROVENANCE_SCHEMA_VERSION,
    AUTHOR_AGENT,
    BOOTSTRAP_STAGE_BOOTSTRAP,
    BOOTSTRAP_STAGE_FETCH,
    AgentBootstrapFailure,
    AgentPinProvenance,
    RunAgentProvenance,
    agent_pins_malformed,
    bootstrap_failure_for_error_code,
    bootstrap_stage_for_error_code,
    build_run_agent_provenance,
    canonicalize_run_error_code,
    canonicalize_run_record_error_code,
    serialize_run_agent_provenance,
)

_AGENT_ID = "11111111-1111-4111-8111-111111111111"
_VERSION_ID = "22222222-2222-4222-8222-222222222222"
_PARENT_ID = "33333333-3333-4333-8333-333333333333"
_NODE_ID = "44444444-4444-4444-8444-444444444444"
_PROFILE_ID = "55555555-5555-4555-8555-555555555555"
_RESOLVED_DIGEST = "a" * 64
_BUNDLE_DIGEST = "b" * 64
_PROFILE_DIGEST = "c" * 64


def _entry(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "node_id": _NODE_ID,
        "agent_id": _AGENT_ID,
        "agent_name": "PR Reviewer",
        "agent_version_id": _VERSION_ID,
        "agent_version_no": 3,
        "parent_version_id": _PARENT_ID,
        "kind": "harness",
        "harness": "opencodev1",
        "model_class": "builder",
        "model_id": "router/builder",
        "bootstrap_version_requirement": "farna-bootstrapper>=0.5.1",
        "resolved_digest": _RESOLVED_DIGEST,
        "bundle_digest": _BUNDLE_DIGEST,
        "capabilities": ["harness:opencodev1", "gpu"],
        "snippets": [
            {
                "field": "role",
                "targetKey": "role.review",
                "snippetId": "snip-1",
                "snippetVersionId": "sv-1",
                "kind": "role",
                "slug": "reviewer",
                "bodySha256": "d" * 64,
                "origin": "version",
                "versionId": _VERSION_ID,
            }
        ],
        "files": [{"path": "skills/review/SKILL.md", "sha256": "e" * 64, "origin": "version", "versionId": _VERSION_ID}],
        "mcp_servers": [
            {
                "mcpServerId": "mcp-1",
                "toolsHash": "f" * 64,
                "allowedTools": ["read", "search"],
                "transport": "stdio",
                "origin": "version",
                "versionId": _VERSION_ID,
            }
        ],
        "node_addendum_hash": "9" * 64,
    }
    values.update(overrides)
    return values


def _snapshot(
    entries: dict[str, Any] | None = None,
    *,
    env_leaves: dict[str, Any] | None = None,
) -> SimpleNamespace:
    pins = None if entries is None else {"schemaVersion": 1, "nodes": entries}
    env = None if env_leaves is None else {"schemaVersion": 1, "leaves": env_leaves}
    return SimpleNamespace(agent_pins_json=pins, environment_profile_pins_json=env)


def _run(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {"status": "failed", "error_code": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def _env_leaf(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "effective_profile_id": _PROFILE_ID,
        "scope_source": "node",
        "profile_runtime_digest": _PROFILE_DIGEST,
    }
    values.update(overrides)
    return values


def test_returns_none_when_snapshot_is_absent() -> None:
    assert build_run_agent_provenance(None, run=_run()) is None


def test_returns_none_when_snapshot_has_no_agent_pins() -> None:
    snapshot = _snapshot(None)
    assert build_run_agent_provenance(snapshot, run=_run()) is None


def test_returns_none_when_agent_pins_shape_is_malformed() -> None:
    snapshot = SimpleNamespace(agent_pins_json={"nodes": ["not-a-mapping"]}, environment_profile_pins_json=None)
    assert build_run_agent_provenance(snapshot, run=_run()) is None


def test_returns_none_when_every_entry_is_incomplete() -> None:
    snapshot = _snapshot({_NODE_ID: {"agent_id": _AGENT_ID}})
    assert build_run_agent_provenance(snapshot, run=_run()) is None


def test_returns_none_when_nodes_mapping_holds_only_non_mappings() -> None:
    snapshot = _snapshot({_NODE_ID: "not-a-pin"})
    assert build_run_agent_provenance(snapshot, run=_run()) is None


def test_derived_pin_carries_resolved_metadata_and_pin_summaries() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()}, env_leaves={_NODE_ID: _env_leaf()})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    assert provenance.schema_version == AGENT_PROVENANCE_SCHEMA_VERSION
    assert len(provenance.pins) == 1
    pin = provenance.pins[0]
    assert pin.provenance_class == "derived"
    assert pin.node_id == _NODE_ID
    assert pin.agent_id == _AGENT_ID
    assert pin.agent_name == "PR Reviewer"
    assert pin.agent_version_id == _VERSION_ID
    assert pin.agent_version_no == 3
    assert pin.parent_version_id == _PARENT_ID
    assert pin.kind == "harness"
    assert pin.harness == "opencodev1"
    assert pin.bootstrap_target == "opencodev1"
    assert pin.bootstrap_version_requirement == "farna-bootstrapper>=0.5.1"
    assert pin.model_class == "builder"
    assert pin.model_id == "router/builder"
    assert pin.resolved_digest == _RESOLVED_DIGEST
    assert pin.bundle_digest == _BUNDLE_DIGEST
    assert pin.capabilities == ["harness:opencodev1", "gpu"]
    assert pin.node_addendum_hash == "9" * 64
    assert pin.environment_profile_id == _PROFILE_ID
    assert pin.environment_profile_scope_source == "node"
    assert pin.environment_profile_runtime_digest == _PROFILE_DIGEST
    assert pin.snippets[0].target_key == "role.review"
    assert pin.snippets[0].snippet_version_id == "sv-1"
    assert pin.snippets[0].body_sha256 == "d" * 64
    assert pin.files[0].path == "skills/review/SKILL.md"
    assert pin.files[0].sha256 == "e" * 64
    assert pin.mcp_servers[0].mcp_server_id == "mcp-1"
    assert pin.mcp_servers[0].tools_hash == "f" * 64
    assert pin.mcp_servers[0].allowed_tools == ["read", "search"]


def test_inline_pin_has_no_bootstrap_target_or_harness() -> None:
    entry = _entry(
        kind="inline_llm",
        harness=None,
        model_class=None,
        bootstrap_version_requirement=None,
        model_id="gpt-4o-mini",
    )
    snapshot = _snapshot({_NODE_ID: entry})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    pin = provenance.pins[0]
    assert pin.kind == "inline_llm"
    assert pin.harness is None
    assert pin.bootstrap_target is None
    assert pin.bootstrap_version_requirement is None
    assert pin.model_id == "gpt-4o-mini"


def test_pin_without_environment_leaf_has_no_profile_fields() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    pin = provenance.pins[0]
    assert pin.environment_profile_id is None
    assert pin.environment_profile_scope_source is None
    assert pin.environment_profile_runtime_digest is None


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        (None, False),
        (_snapshot(None), False),
        (SimpleNamespace(agent_pins_json="not-a-mapping"), True),
        (SimpleNamespace(agent_pins_json={"schemaVersion": 1}), False),
        (SimpleNamespace(agent_pins_json={"nodes": ["not-a-mapping"]}), True),
        (_snapshot({1: _entry()}), True),
        (_snapshot({"   ": _entry()}), True),
        (_snapshot({_NODE_ID: "not-a-pin"}), True),
        (_snapshot({_NODE_ID: {"agent_id": _AGENT_ID}}), True),
        (_snapshot({_NODE_ID: {"agent_id": _AGENT_ID, "agent_version_id": "   "}}), True),
        (_snapshot({_NODE_ID: _entry()}), False),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json="not-a-mapping"), True),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"schemaVersion": 1}), False),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"leaves": []}), True),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"leaves": {"   ": {}}}), True),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"leaves": {_NODE_ID: "not-a-leaf"}}), True),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"leaves": {_NODE_ID: {"effective_profile_id": 7}}}), True),
        (SimpleNamespace(agent_pins_json=None, environment_profile_pins_json={"leaves": {_NODE_ID: {"scope_source": "   "}}}), True),
        (
            SimpleNamespace(
                agent_pins_json=None,
                environment_profile_pins_json={"leaves": {_NODE_ID: {"effective_profile_id": _PROFILE_ID, "scope_source": "node", "profile_runtime_digest": _PROFILE_DIGEST}}},
            ),
            False,
        ),
        (
            SimpleNamespace(
                agent_pins_json=None,
                environment_profile_pins_json={"leaves": {_NODE_ID: {"effective_profile_id": None, "scope_source": None, "profile_runtime_digest": None}}},
            ),
            False,
        ),
        (
            SimpleNamespace(
                agent_pins_json={"nodes": {_NODE_ID: _entry()}},
                environment_profile_pins_json={"leaves": {_NODE_ID: "not-a-leaf"}},
            ),
            True,
        ),
    ],
    ids=[
        "no-snapshot",
        "no-pins",
        "pins-not-mapping",
        "nodes-absent",
        "nodes-not-mapping",
        "non-string-node-key",
        "blank-node-key",
        "entry-not-mapping",
        "missing-version-id",
        "blank-version-id",
        "valid",
        "env-not-mapping",
        "env-leaves-absent",
        "env-leaves-not-mapping",
        "env-blank-node-key",
        "env-leaf-not-mapping",
        "env-leaf-non-string-field",
        "env-leaf-blank-field",
        "env-leaf-valid",
        "env-leaf-explicit-none",
        "valid-pins-with-malformed-env",
    ],
)
def test_agent_pins_malformed_detects_unrepresentable_frozen_pins(snapshot: Any, expected: bool) -> None:
    assert agent_pins_malformed(snapshot) is expected


def test_malformed_environment_profile_pins_are_ignored() -> None:
    snapshot = SimpleNamespace(
        agent_pins_json={"nodes": {_NODE_ID: _entry()}},
        environment_profile_pins_json={"leaves": {"other-node": "bad", _NODE_ID: _env_leaf()}},
    )
    provenance = build_run_agent_provenance(snapshot, run=_run())
    assert provenance is not None
    assert provenance.pins[0].environment_profile_id == _PROFILE_ID

    bad_env = SimpleNamespace(agent_pins_json={"nodes": {_NODE_ID: _entry()}}, environment_profile_pins_json={"leaves": []})
    fallback = build_run_agent_provenance(bad_env, run=_run())
    assert fallback is not None
    assert fallback.pins[0].environment_profile_id is None


def test_malformed_optional_pin_fields_degrade_without_raising() -> None:
    entry = _entry(
        agent_version_no=True,
        harness=123,
        kind=None,
        capabilities=["ok", 5],
        snippets=["bad", {"targetKey": 7, "slug": "kept"}],
        files=[None, {"path": "a.txt", "sha256": "x" * 64}],
        mcp_servers=["bad", {"mcpServerId": "m", "allowedTools": "not-a-list"}],
        parent_version_id="",
        resolved_digest=None,
    )
    snapshot = _snapshot({_NODE_ID: entry})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    pin = provenance.pins[0]
    assert pin.agent_version_no is None
    assert pin.harness is None
    assert pin.kind is None
    assert pin.capabilities == ["ok"]
    assert len(pin.snippets) == 1
    assert pin.snippets[0].target_key is None
    assert pin.snippets[0].slug == "kept"
    assert len(pin.files) == 1
    assert pin.files[0].path == "a.txt"
    assert not pin.mcp_servers[0].allowed_tools
    assert pin.parent_version_id is None
    assert pin.resolved_digest is None


def test_non_mapping_collections_in_pin_become_empty() -> None:
    entry = _entry(
        capabilities="not-a-list",
        snippets="not-a-list",
        files={"not": "a-list"},
        mcp_servers=42,
        allowed_tools=None,
    )
    snapshot = _snapshot({_NODE_ID: entry})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    pin = provenance.pins[0]
    assert not pin.capabilities
    assert not pin.snippets
    assert not pin.files
    assert not pin.mcp_servers


def test_pin_allowlist_never_leaks_secret_references_or_values() -> None:
    entry = _entry(
        secretRefs=[{"envVar": "API_KEY", "vaultKey": "leaked-vault-key", "reference": "secretref://leaked-vault-key"}],
        secret_refs=[{"secret_key": "secretref://leaked-vault-key"}],
        env_vars={"API_KEY": "literal-token-value"},
        content="secret file body",
    )
    snapshot = _snapshot({_NODE_ID: entry})

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    dumped = json.dumps(provenance.model_dump(mode="json"), sort_keys=True)
    assert "secretref" not in dumped.lower()
    assert "leaked-vault-key" not in dumped
    assert "literal-token-value" not in dumped
    assert "secret_refs" not in dumped
    assert "secretRefs" not in dumped
    assert "content" not in provenance.pins[0].model_dump()


def test_pins_are_ordered_by_node_id() -> None:
    first = "00000000-0000-4000-8000-000000000001"
    second = "00000000-0000-4000-8000-000000000002"
    snapshot = _snapshot(
        {
            second: _entry(node_id=second),
            first: _entry(node_id=first),
        }
    )

    provenance = build_run_agent_provenance(snapshot, run=_run())

    assert provenance is not None
    assert [pin.node_id for pin in provenance.pins] == [first, second]


def test_observed_block_carries_run_status_and_exit_codes() -> None:
    telemetry = {
        _NODE_ID: {"exit_code": 7, "status": "complete"},
        "99999999-9999-4999-8999-999999999999": {"exit_code": 1},
    }
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(status="failed", error_code="harness.unknown"), telemetry=telemetry)

    assert provenance is not None
    observed = provenance.observed
    assert observed.provenance_class == "observed"
    assert observed.run_status == "failed"
    assert observed.error_code == "harness.unknown"
    assert observed.bootstrap_failure is None
    assert observed.bootstrap_outcome is None
    assert len(observed.exit_codes) == 1
    assert observed.exit_codes[0].node_id == _NODE_ID
    assert observed.exit_codes[0].exit_code == 7


def test_observed_exit_code_ignores_bool_non_int_and_non_mapping_nodes() -> None:
    telemetry = {
        _NODE_ID: {"exit_code": True},
        "11111111-1111-4111-8111-111111111111": {"exit_code": "7"},
        "22222222-2222-4222-8222-222222222222": "not-a-mapping",
        "33333333-3333-4333-8333-333333333333": None,
    }
    snapshot = _snapshot({k: _entry() for k in telemetry})

    provenance = build_run_agent_provenance(snapshot, run=_run(), telemetry=telemetry)

    assert provenance is not None
    assert not provenance.observed.exit_codes


def test_observed_block_is_empty_with_missing_or_non_mapping_telemetry() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    missing = build_run_agent_provenance(snapshot, run=_run(), telemetry=None)
    listed = build_run_agent_provenance(snapshot, run=_run(), telemetry=["not", "a", "mapping"])

    assert missing is not None
    assert not missing.observed.exit_codes
    assert listed is not None
    assert not listed.observed.exit_codes


@pytest.mark.parametrize(
    ("code", "stage"),
    [
        ("agent_bundle.digest_mismatch", BOOTSTRAP_STAGE_FETCH),
        ("agent_bundle.auth_failed", BOOTSTRAP_STAGE_FETCH),
        ("bootstrap.control_url_missing", BOOTSTRAP_STAGE_FETCH),
        ("bootstrap.control_url_invalid", BOOTSTRAP_STAGE_FETCH),
        ("bootstrap.token_missing", BOOTSTRAP_STAGE_FETCH),
        ("bootstrap.digest_mismatch", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("bootstrap.compile_failed", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("harness.unknown", None),
    ],
    ids=[
        "agent-bundle-digest",
        "agent-bundle-auth",
        "control-url-missing",
        "control-url-invalid",
        "token-missing",
        "bootstrap-digest",
        "bootstrap-compile",
        "non-bootstrap",
    ],
)
def test_bootstrap_stage_mapping(code: str, stage: str | None) -> None:
    assert bootstrap_stage_for_error_code(code) == stage


@pytest.mark.parametrize(
    ("code", "expected_code", "expected_stage"),
    [
        ("bootstrap.digest_mismatch", "bootstrap.digest_mismatch", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("agent_bundle.digest_mismatch", "agent_bundle.digest_mismatch", BOOTSTRAP_STAGE_FETCH),
        ("agent_bundle_digest_mismatch", "agent_bundle.digest_mismatch", BOOTSTRAP_STAGE_FETCH),
        ("bootstrap.control_url_missing", "bootstrap.control_url_missing", BOOTSTRAP_STAGE_FETCH),
        ("digest_mismatch", "bootstrap.digest_mismatch", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("missing_config", "bootstrap.control_url_missing", BOOTSTRAP_STAGE_FETCH),
        ("AgentBundleGrantError", "bootstrap.bootstrapper_failed", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("agent_bundle_unknown_future", "bootstrap.bootstrapper_failed", BOOTSTRAP_STAGE_BOOTSTRAP),
    ],
    ids=[
        "bootstrap-digest",
        "agent-bundle-digest",
        "legacy-agent-bundle-digest",
        "control-url-missing",
        "raw-digest-mismatch",
        "raw-missing-config",
        "class-name-alias",
        "unknown-agent-bundle",
    ],
)
def test_bootstrap_failure_maps_typed_codes_and_legacy_aliases(code: str, expected_code: str, expected_stage: str) -> None:
    failure = bootstrap_failure_for_error_code(code)
    assert failure is not None
    assert failure.code == expected_code
    assert failure.stage == expected_stage


@pytest.mark.parametrize("code", [None, "", "   ", "harness.unknown", "sandbox.no_output_json", 123])
def test_non_bootstrap_error_codes_produce_no_bootstrap_failure(code: Any) -> None:
    assert bootstrap_failure_for_error_code(code) is None


def test_observed_bootstrap_failure_is_derived_from_run_error_code() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(error_code="bootstrap.digest_mismatch"))

    assert provenance is not None
    observed = provenance.observed
    assert observed.bootstrap_failure == AgentBootstrapFailure(code="bootstrap.digest_mismatch", stage=BOOTSTRAP_STAGE_BOOTSTRAP)
    assert observed.bootstrap_outcome == "failed"


def test_run_without_attributes_degrades_observed_to_empty() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=None)

    assert provenance is not None
    assert provenance.observed.run_status is None
    assert provenance.observed.error_code is None
    assert provenance.observed.bootstrap_failure is None


def test_reported_block_carries_agent_output_fields() -> None:
    outputs = {
        _NODE_ID: {"status": "complete", "summary": "Opened PR", "pr_url": "https://github.com/farnalabs/farna-control/pull/1"},
        "99999999-9999-4999-8999-999999999999": {"status": "complete", "summary": "not pinned", "pr_url": "https://example.com/pull/2"},
    }
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(), outputs=outputs)

    assert provenance is not None
    reported = provenance.reported
    assert reported.provenance_class == "reported"
    assert reported.author == AUTHOR_AGENT
    assert len(reported.outputs) == 1
    assert reported.outputs[0].node_id == _NODE_ID
    assert reported.outputs[0].status == "complete"
    assert reported.outputs[0].summary == "Opened PR"
    assert reported.outputs[0].pr_url == "https://github.com/farnalabs/farna-control/pull/1"


def test_reported_output_is_bounded_and_skips_sparse_or_malformed_entries() -> None:
    long_summary = "s" * 5000
    long_url = "https://example.com/" + ("u" * 5000)
    outputs = {
        _NODE_ID: {"status": "complete", "summary": long_summary, "pr_url": long_url},
    }
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(), outputs=outputs)

    assert provenance is not None
    output = provenance.reported.outputs[0]
    assert len(output.summary or "") == 2000
    assert len(output.pr_url or "") == 2048

    sparse_snapshot = _snapshot({"11111111-1111-4111-8111-111111111111": _entry(), "22222222-2222-4222-8222-222222222222": _entry()})
    sparse_outputs = {
        "11111111-1111-4111-8111-111111111111": {"status": "", "summary": None, "pr_url": 5},
        "22222222-2222-4222-8222-222222222222": "not-a-mapping",
    }
    sparse = build_run_agent_provenance(sparse_snapshot, run=_run(), outputs=sparse_outputs)
    assert sparse is not None
    assert not sparse.reported.outputs


def test_reported_output_masks_secret_values_and_tokenized_url_userinfo() -> None:
    token = "ghp_" + "a" * 36
    private_key = "-----BEGIN RSA PRIVATE KEY-----\n" + ("A" * 3000) + "\n-----END RSA PRIVATE KEY-----"
    outputs = {
        _NODE_ID: {
            "status": "complete",
            "summary": f"opened https://x-access-token:{token}@github.com/farnalabs/farna-control.git {private_key}",
            "pr_url": f"https://x-access-token:{token}@github.com/farnalabs/farna-control/pull/5",
        }
    }
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(), outputs=outputs)

    assert provenance is not None
    output = provenance.reported.outputs[0]
    assert token not in (output.summary or "")
    assert token not in (output.pr_url or "")
    assert "BEGIN RSA PRIVATE KEY" not in (output.summary or "")
    assert ("A" * 100) not in (output.summary or "")
    assert "••••••" in (output.summary or "")
    assert "••••••" in (output.pr_url or "")


@pytest.mark.parametrize(
    ("raw", "canonical", "stage"),
    [
        ("digest_mismatch", "bootstrap.digest_mismatch", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("missing_config", "bootstrap.control_url_missing", BOOTSTRAP_STAGE_FETCH),
        ("AgentBundleGrantError", "bootstrap.bootstrapper_failed", BOOTSTRAP_STAGE_BOOTSTRAP),
        ("agent_bundle_digest_mismatch", "agent_bundle.digest_mismatch", BOOTSTRAP_STAGE_FETCH),
        ("harness.unknown", "harness.unknown", None),
    ],
    ids=[
        "raw-digest-mismatch",
        "raw-missing-config",
        "class-name-alias",
        "legacy-agent-bundle-digest",
        "non-bootstrap",
    ],
)
def test_observed_error_code_is_canonicalised_with_bootstrap_mapping(raw: str, canonical: str, stage: str | None) -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    provenance = build_run_agent_provenance(snapshot, run=_run(status="failed", error_code=raw))

    assert provenance is not None
    assert provenance.observed.error_code == canonical
    if stage is None:
        assert provenance.observed.bootstrap_failure is None
    else:
        assert provenance.observed.bootstrap_failure is not None
        assert provenance.observed.bootstrap_failure.code == canonical
        assert provenance.observed.bootstrap_failure.stage == stage


def test_canonicalize_run_error_code_handles_none_and_legacy_domains() -> None:
    assert canonicalize_run_error_code(None) is None
    assert canonicalize_run_error_code("") is None
    assert canonicalize_run_error_code("   ") is None
    assert canonicalize_run_error_code(123) is None  # type: ignore[arg-type]
    assert canonicalize_run_error_code("harness.unknown") == "harness.unknown"
    assert canonicalize_run_error_code(" digest_mismatch ") == "bootstrap.digest_mismatch"
    assert canonicalize_run_error_code("unmapped-raw-code") == "harness.unknown"
    assert canonicalize_run_error_code(" executor_stalled ") == "agent.stall"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (123, None),
        ("", ""),
        ("   ", "   "),
        ("executor_stalled", "executor_stalled"),
        ("unmapped-raw-code", "unmapped-raw-code"),
        ("harness.unknown", "harness.unknown"),
        (" digest_mismatch ", "bootstrap.digest_mismatch"),
        (" agent_bundle_digest_mismatch ", "agent_bundle.digest_mismatch"),
    ],
    ids=[
        "none",
        "non-string",
        "empty",
        "blank",
        "legacy-alias-verbatim",
        "unmapped-verbatim",
        "dotted-non-bootstrap-verbatim",
        "raw-bootstrap",
        "legacy-bootstrap",
    ],
)
def test_canonicalize_run_record_error_code_only_maps_bootstrap_codes(raw: Any, expected: Any) -> None:
    assert canonicalize_run_record_error_code(raw) == expected


def test_reported_outputs_absent_for_missing_or_non_mapping_outputs() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()})

    missing = build_run_agent_provenance(snapshot, run=_run(), outputs=None)
    listed = build_run_agent_provenance(snapshot, run=_run(), outputs=["not", "a", "mapping"])

    assert missing is not None
    assert not missing.reported.outputs
    assert listed is not None
    assert not listed.reported.outputs


def test_serialize_returns_json_safe_dict_and_none_when_absent() -> None:
    snapshot = _snapshot({_NODE_ID: _entry()}, env_leaves={_NODE_ID: _env_leaf()})

    serialized = serialize_run_agent_provenance(snapshot, run=_run(error_code="agent_bundle.digest_mismatch"))

    assert serialized is not None
    assert serialized["schema_version"] == AGENT_PROVENANCE_SCHEMA_VERSION
    assert serialized["pins"][0]["agent_name"] == "PR Reviewer"
    assert serialized["pins"][0]["provenance_class"] == "derived"
    assert serialized["observed"]["provenance_class"] == "observed"
    assert serialized["observed"]["bootstrap_failure"]["stage"] == BOOTSTRAP_STAGE_FETCH
    assert serialized["reported"]["provenance_class"] == "reported"
    assert serialized["reported"]["author"] == AUTHOR_AGENT
    round_tripped = RunAgentProvenance.model_validate(serialized)
    assert round_tripped == build_run_agent_provenance(snapshot, run=_run(error_code="agent_bundle.digest_mismatch"))
    assert serialize_run_agent_provenance(None, run=_run()) is None


def test_pin_model_ignores_unknown_fields() -> None:
    pin = AgentPinProvenance.model_validate({"node_id": _NODE_ID, "agent_id": _AGENT_ID, "agent_version_id": _VERSION_ID, "token": "leak"})
    assert pin.node_id == _NODE_ID
    assert "token" not in pin.model_dump()
