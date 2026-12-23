"""Unit proofs for the Beta Python-stack rules-projection adapter (RULES-04, RULES-05)."""

from __future__ import annotations

import hashlib
import traceback
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import farna.adapters.rules_projection as rules_projection
from farna.adapters.rules_projection import (
    CompiledRuleArtefact,
    DriftState,
    RuleSource,
    RulesProjectionAdapter,
    RulesProjectionCredentialError,
    RulesProjectionInputError,
    RulesProjectionIntegrityError,
    RulesProjectionUnsupportedStackError,
    compiled_artefact_digest,
    compiled_artefact_from_dict,
    compiled_artefact_to_dict,
    drift_report_to_dict,
    pinned_digest_to_dict,
    projected_rules_to_dict,
)
from farna.composition_root import build_rules_projection_adapter
from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    CONTROL_PLANE_DISPATCH_ACTION,
    PolicyOutcome,
    parse_baked_bundle,
)
from farna.core.policy_enforcement import (
    PolicyEnforcementError,
    PolicyEnforcementPoint,
    enforce_policy_outcome,
)
from farna.core.runtime_provider import IsolationPolicy, WorkspaceSpec
from farna.detection_only import (
    DETECTION_ONLY_LABEL,
    DetectionSourceKind,
    check_detection_only_evidence,
    find_prevention_claims,
)
from farna.provenance_classes import ProvenanceClass
from tests.unit.core.conformance_kit._rules_projection_conformance import clean_reference_source

_CREDENTIAL_SHAPES = [
    "ghp_" + "A" * 36,
    "AKIA" + "IOSFODNN7EXAMPLE",
    "sk_live_" + "a1B2c3D4e5F6g7H8i9J0",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123",
    "https://user:supersecretpassword@example.invalid/repo",
    "-----BEGIN PRIVATE KEY-----\nMIIBVQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----",
    "Bearer abcdef1234567890",
]

_ENCODED_CREDENTIAL_SHAPES = [
    (r"https:\/\/user:supersecretpassword@example.invalid/repo", "supersecretpassword"),
    (r"https:\\/\\/user:supersecretpassword@example.invalid/repo", "supersecretpassword"),
    (r"https%3A%2F%2Fuser:supersecretpassword@example.invalid/repo", "supersecretpassword"),
    (r"https&#58;&#47;&#47;user:supersecretpassword@example.invalid/repo", "supersecretpassword"),
    (r"ghp\_" + "A" * 36, "ghp_" + "A" * 36),
    (r"ghp\\_" + "A" * 36, "ghp_" + "A" * 36),
    (r"sk\_live\_" + "a1B2c3D4e5F6g7H8i9J0", "sk_live_" + "a1B2c3D4e5F6g7H8i9J0"),
    (r"\\u0067hp_" + "A" * 36, "ghp_" + "A" * 36),
    (r"\\\\u0067hp_" + "A" * 36, "ghp_" + "A" * 36),
]
_ENCODED_CREDENTIAL_IDS = [
    "escaped-slashes",
    "double-escaped-slashes",
    "percent-encoded",
    "html-entities",
    "markdown-underscore",
    "double-escaped-underscore",
    "escaped-live-key",
    "unicode-escape",
    "double-unicode-escape",
]

_ENFORCEMENT_IMAGE_REF = "ghcr.io/farnalabs/farna-control-runner@sha256:" + "a" * 64


def _adapter() -> RulesProjectionAdapter:
    return build_rules_projection_adapter()


def _rule_source_with_body(body: str, *, rule_id: str = "leak") -> dict[str, str]:
    source = clean_reference_source()
    source[f".farna/resources/rules/{rule_id}.md"] = f"---\nkind: rule\nid: {rule_id}\ndisplayName: {rule_id}\n---\n\n{body}\n"
    return source


def _content_digest(content: str) -> str:
    return f"sha256:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"


def _enforcement_workspace() -> WorkspaceSpec:
    return WorkspaceSpec(
        environment_profile_id=uuid.UUID(int=1),
        organisation_id=uuid.UUID(int=2),
        image_ref=_ENFORCEMENT_IMAGE_REF,
        egress_policy="none",
        allow_root_user=False,
        secret_values=("provider-credential-value",),
        labels={"FARNA_RUN_ID": "run-1"},
        workspace_metadata={"org": "org-1"},
        egress_broker_enabled=True,
    )


def _enforcement_isolation() -> IsolationPolicy:
    return IsolationPolicy(
        read_only=True,
        git_credentials="scoped",
        egress_policy="none",
        egress_allowlist=[],
        single_pr_per_run=True,
    )


def _refusal_for_action(point: PolicyEnforcementPoint, action: str) -> tuple[str, str] | None:
    try:
        enforce_policy_outcome(
            point,
            action=action,
            outcome=PolicyOutcome.ALLOW,
            bundle_version=point.bundle_version,
            bundle_digest=point.bundle_digest,
        )
    except PolicyEnforcementError as exc:
        return exc.action, exc.reason
    return None


def _refusal_for_disagreeing_outcome(point: PolicyEnforcementPoint) -> tuple[str, str] | None:
    try:
        enforce_policy_outcome(
            point,
            action=CONTROL_PLANE_DISPATCH_ACTION,
            outcome=PolicyOutcome.DENY,
            bundle_version=point.bundle_version,
            bundle_digest=point.bundle_digest,
        )
    except PolicyEnforcementError as exc:
        return exc.action, exc.reason
    return None


def _inspect_enforcement_boundary(
    bundle: Any,
    point: PolicyEnforcementPoint,
    workspace: WorkspaceSpec,
    isolation: IsolationPolicy,
) -> dict[str, object]:
    enforced = enforce_policy_outcome(
        point,
        action=CONTROL_PLANE_DISPATCH_ACTION,
        outcome=PolicyOutcome.ALLOW,
        bundle_version=point.bundle_version,
        bundle_digest=point.bundle_digest,
    )
    return {
        "policy_bundle_id": bundle.bundle_id,
        "policy_bundle_version": bundle.version,
        "policy_bundle_digest": bundle.digest,
        "policy_rule_ids": tuple(rule.rule_id for rule in bundle.rules),
        "policy_rule_actions": tuple(rule.action for rule in bundle.rules),
        "enforcement_bundle_version": point.bundle_version,
        "enforcement_bundle_digest": point.bundle_digest,
        "enforced_action": enforced.action,
        "enforced_outcome": enforced.outcome.value,
        "unlisted_action_refusal": _refusal_for_action(point, "unlisted.action"),
        "disagreeing_outcome_refusal": _refusal_for_disagreeing_outcome(point),
        "image_ref": workspace.image_ref,
        "allow_root_user": workspace.allow_root_user,
        "egress_policy": workspace.egress_policy,
        "labels": tuple(sorted(workspace.labels.items())),
        "workspace_metadata": tuple(sorted(workspace.workspace_metadata.items())),
        "secret_values": workspace.secret_values,
        "egress_broker_enabled": workspace.egress_broker_enabled,
        "read_only": isolation.read_only,
        "git_credentials": isolation.git_credentials,
        "isolation_egress_policy": isolation.egress_policy,
        "egress_allowlist": tuple(isolation.egress_allowlist or ()),
        "single_pr_per_run": isolation.single_pr_per_run,
    }


def test_guidance_without_load_defaults_to_always() -> None:
    adapter = _adapter()
    artefact = adapter.compile_rules(
        {
            ".farna/resources/guidance/house-rules.md": "---\nkind: guidance\nid: house-rules\ndisplayName: House rules\n---\n\nHouse rule body.\n",
        },
    )
    assert len(artefact.documents) == 1
    assert artefact.documents[0].target_path == "AGENTS.md"
    assert artefact.documents[0].content == "<!-- farna-guidance:house-rules -->\nHouse rule body.\n"


def test_compile_defaults_display_name_and_handles_a_rule_only_source() -> None:
    adapter = _adapter()
    artefact = adapter.compile_rules(
        {
            ".farna/resources/rules/fixer.md": "---\nkind: rule\nid: fixer\n---\n\nFix the root cause.\n",
        },
    )
    assert len(artefact.documents) == 1
    document = artefact.documents[0]
    assert document.target_path == ".farna-rules/fixer.md"
    assert document.display_name == "fixer"
    assert document.content == "Fix the root cause.\n"


def test_rule_id_with_claim_word_projects_with_detection_only_outputs() -> None:
    adapter = _adapter()
    source = {
        ".farna/resources/rules/guard.md": "---\nkind: rule\nid: guard\ndisplayName: Guard\n---\n\nRule body.\n",
    }
    artefact = adapter.compile_rules(source)
    projected = adapter.project_rules(artefact)
    assert [file.path for file in projected.files] == [".farna-rules/guard.md"]
    assert len(projected.detection_only_outputs) == 1
    assert projected.detection_only_outputs[0].source_name == f"projected-rule:{projected.files[0].content_digest}"
    assert not check_detection_only_evidence(projected.detection_only_outputs)


def test_empty_document_body_round_trips_through_serialisation_and_projection() -> None:
    adapter = _adapter()
    artefact = adapter.compile_rules({".farna/resources/rules/empty.md": "---\nkind: rule\nid: empty\ndisplayName: Empty\n---\n"})
    assert not artefact.documents[0].content
    round_tripped = compiled_artefact_from_dict(compiled_artefact_to_dict(artefact))
    assert round_tripped == artefact
    projected = adapter.project_rules(compiled_artefact_to_dict(artefact))
    assert projected.files[0].path == ".farna-rules/empty.md"
    assert not projected.files[0].content


def test_compile_pin_and_project_python_stack_rules_are_deterministic() -> None:
    adapter = _adapter()
    source = clean_reference_source()
    first = adapter.compile_rules(source)
    second = adapter.compile_rules(RuleSource.from_mapping(source))
    assert first == second
    assert first.stack_tuple == "python-uv-pytest"
    assert compiled_artefact_digest(first) == first.digest
    assert [document.target_path for document in first.documents] == [
        ".farna-guidance/architecture.md",
        ".farna-rules/fixer.md",
        "AGENTS.md",
    ]
    agents_document = next(document for document in first.documents if document.target_path == "AGENTS.md")
    assert agents_document.content == "<!-- farna-guidance:bootstrap-core -->\nShared repository contract.\n"
    pinned = adapter.pin_compiled_digest(first)
    assert pinned.stack_tuple == "python-uv-pytest"
    assert pinned.artefact_digest == first.digest
    assert pinned.source_digest == first.source_digest
    projected = adapter.project_rules(first)
    assert projected.stack_tuple == "python-uv-pytest"
    assert projected.artefact_digest == first.digest
    assert [file.path for file in projected.files] == [document.target_path for document in first.documents]
    assert projected == adapter.project_rules(compiled_artefact_to_dict(first))
    assert pinned_digest_to_dict(pinned)["artefact_digest"] == first.digest
    assert compiled_artefact_from_dict(compiled_artefact_to_dict(first)) == first
    assert projected_rules_to_dict(projected)["label"] == DETECTION_ONLY_LABEL


def test_detect_drift_names_all_four_states() -> None:
    adapter = _adapter()
    source = clean_reference_source()
    compiled = adapter.compile_rules(source)
    pinned = adapter.pin_compiled_digest(compiled)
    in_sync = adapter.detect_drift(source, compiled, pinned_digest=pinned.artefact_digest)
    assert in_sync.state is DriftState.IN_SYNC
    assert drift_report_to_dict(in_sync)["state"] == "in_sync"
    changed = {**source, ".farna/resources/rules/fixer.md": "---\nkind: rule\nid: fixer\ndisplayName: Fixer\n---\n\nChanged rule.\n"}
    assert adapter.detect_drift(changed, compiled, pinned_digest=pinned.artefact_digest).state is DriftState.SOURCE_CHANGED
    stale_pin = "sha256:" + "0" * 64
    assert adapter.detect_drift(source, compiled, pinned_digest=stale_pin).state is DriftState.COMPILED_STALE
    assert adapter.detect_drift(source, None, pinned_digest=pinned.artefact_digest).state is DriftState.COMPILED_STALE
    tampered = replace(compiled, digest="sha256:" + "1" * 64)
    assert adapter.detect_drift(source, tampered, pinned_digest=tampered.digest).state is DriftState.COMPILED_STALE
    content_tampered_document = replace(compiled.documents[0], content="tampered content\n", content_digest=_content_digest("tampered content\n"))
    content_tampered = replace(compiled, documents=(content_tampered_document, *compiled.documents[1:]))
    content_drift = adapter.detect_drift(source, content_tampered, pinned_digest=compiled.digest)
    assert content_drift.state is DriftState.COMPILED_STALE
    assert "does not match its content digest" in content_drift.detail
    stale_content_digest_document = replace(compiled.documents[0], content="tampered content\n")
    stale_content_digest = replace(compiled, documents=(stale_content_digest_document, *compiled.documents[1:]))
    stale_content_digest = replace(stale_content_digest, digest=compiled_artefact_digest(stale_content_digest))
    stale_content_drift = adapter.detect_drift(source, stale_content_digest, pinned_digest=stale_content_digest.digest)
    assert stale_content_drift.state is DriftState.COMPILED_STALE
    assert "content digest does not match" in stale_content_drift.detail
    altered_document = replace(
        compiled.documents[0],
        content="altered compiled content\n",
        content_digest=_content_digest("altered compiled content\n"),
    )
    altered = replace(compiled, documents=(altered_document, *compiled.documents[1:]))
    altered = replace(altered, digest=compiled_artefact_digest(altered))
    altered_drift = adapter.detect_drift(source, altered, pinned_digest=altered.digest)
    assert altered_drift.state is DriftState.COMPILED_STALE
    assert "stale relative to its source" in altered_drift.detail
    assert adapter.detect_drift(None, compiled, pinned_digest=pinned.artefact_digest).state is DriftState.SOURCE_MISSING
    assert adapter.detect_drift({}, compiled, pinned_digest=pinned.artefact_digest).state is DriftState.SOURCE_MISSING
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        build_rules_projection_adapter(stack_tuple="typescript-pnpm-vitest").detect_drift(None, None)
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        adapter.detect_drift(None, replace(compiled, stack_tuple="typescript-pnpm-vitest"))
    masked_stack = 'password: "two words"'
    with pytest.raises(RulesProjectionCredentialError) as drift_stack_info:
        adapter.detect_drift(None, replace(compiled, stack_tuple=masked_stack))
    assert "two words" not in str(drift_stack_info.value)
    with pytest.raises(RulesProjectionCredentialError) as project_stack_info:
        adapter.project_rules(replace(compiled, stack_tuple=masked_stack))
    assert "two words" not in str(project_stack_info.value)
    spaced_stack = '"database url": hunter2'
    with pytest.raises(RulesProjectionCredentialError) as spaced_drift:
        adapter.detect_drift(None, replace(compiled, stack_tuple=spaced_stack))
    assert "hunter2" not in str(spaced_drift.value)
    with pytest.raises(RulesProjectionCredentialError) as spaced_project:
        adapter.project_rules(replace(compiled, stack_tuple=spaced_stack))
    assert "hunter2" not in str(spaced_project.value)
    spaced_probe = build_rules_projection_adapter(stack_tuple=spaced_stack).probe()
    assert "hunter2" not in spaced_probe.detail
    camel_stack = "Use apiKey: hunter2"
    camel_probe = build_rules_projection_adapter(stack_tuple=camel_stack).probe()
    assert "hunter2" not in camel_probe.detail
    with pytest.raises(RulesProjectionCredentialError) as camel_drift:
        adapter.detect_drift(None, replace(compiled, stack_tuple=camel_stack))
    assert "hunter2" not in str(camel_drift.value)
    with pytest.raises(RulesProjectionCredentialError) as camel_project:
        adapter.project_rules(replace(compiled, stack_tuple=camel_stack))
    assert "hunter2" not in str(camel_project.value)
    placeholder_stack = "password: <placeholder>"
    with pytest.raises(RulesProjectionUnsupportedStackError) as drift_placeholder:
        adapter.detect_drift(None, replace(compiled, stack_tuple=placeholder_stack))
    assert "<placeholder>" not in str(drift_placeholder.value)
    with pytest.raises(RulesProjectionUnsupportedStackError) as project_placeholder:
        adapter.project_rules(replace(compiled, stack_tuple=placeholder_stack))
    assert "<placeholder>" not in str(project_placeholder.value)


def test_typescript_stack_projection_is_refused_with_named_error() -> None:
    adapter = build_rules_projection_adapter(stack_tuple="typescript-pnpm-vitest")
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest") as exc_info:
        adapter.compile_rules(clean_reference_source())
    assert exc_info.value.error_code == "rules_projection.unsupported_stack"
    clean = _adapter().compile_rules(clean_reference_source())
    with pytest.raises(RulesProjectionUnsupportedStackError, match="python-uv-pytest"):
        adapter.project_rules(clean)
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        _adapter().project_rules(replace(clean, stack_tuple="typescript-pnpm-vitest"))
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        _adapter().compile_rules(clean_reference_source(), stack_tuple="typescript-pnpm-vitest")
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        adapter.pin_compiled_digest(replace(clean, stack_tuple="typescript-pnpm-vitest"))
    typescript_adapter = build_rules_projection_adapter(stack_tuple="typescript-pnpm-vitest")
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        typescript_adapter.pin_compiled_digest(clean)
    credential_adapter = build_rules_projection_adapter(stack_tuple=_CREDENTIAL_SHAPES[0])
    with pytest.raises(RulesProjectionCredentialError):
        credential_adapter.pin_compiled_digest(clean)
    with pytest.raises(RulesProjectionUnsupportedStackError, match="typescript-pnpm-vitest"):
        _adapter().project_rules(clean, stack_tuple="typescript-pnpm-vitest")


@pytest.mark.parametrize(
    "credential",
    _CREDENTIAL_SHAPES,
    ids=["github-pat", "aws-access-key", "stripe-live-key", "jwt", "connection-string", "private-key", "bearer-token"],
)
def test_credential_seeded_rule_source_is_refused_and_never_projected(credential: str) -> None:
    adapter = _adapter()
    source = _rule_source_with_body(f"Use {credential} when calling the service.")
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    error = exc_info.value
    assert error.error_code == "rules_projection.credential_detected"
    assert error.paths == (".farna/resources/rules/leak.md",)
    assert ".farna/resources/rules/leak.md" in str(error)
    assert credential not in str(error)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.compile_rules(source, stack_tuple="typescript-pnpm-vitest")


@pytest.mark.parametrize(
    ("encoded", "secret"),
    _ENCODED_CREDENTIAL_SHAPES,
    ids=_ENCODED_CREDENTIAL_IDS,
)
def test_encoded_credential_forms_are_refused_and_never_projected(encoded: str, secret: str) -> None:
    adapter = _adapter()
    source = _rule_source_with_body(f"Use {encoded} when calling the service.")
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    error = exc_info.value
    assert error.error_code == "rules_projection.credential_detected"
    assert error.paths == (".farna/resources/rules/leak.md",)
    assert encoded not in str(error)
    assert secret not in str(error)
    rendered_traceback = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert encoded not in rendered_traceback
    assert secret not in rendered_traceback


@pytest.mark.parametrize(
    ("encoded", "secret"),
    _ENCODED_CREDENTIAL_SHAPES,
    ids=_ENCODED_CREDENTIAL_IDS,
)
def test_encoded_credential_in_rule_source_path_is_masked_in_error(encoded: str, secret: str) -> None:
    adapter = _adapter()
    path = f".farna/resources/rules/{encoded}.md"
    source = clean_reference_source()
    source[path] = "---\nkind: rule\nid: safe-encoded\ndisplayName: Safe encoded\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    error = exc_info.value
    assert encoded not in str(error)
    assert secret not in str(error)
    assert all(encoded not in offending and secret not in offending for offending in error.paths)


@pytest.mark.parametrize(
    ("encoded", "secret"),
    _ENCODED_CREDENTIAL_SHAPES,
    ids=_ENCODED_CREDENTIAL_IDS,
)
def test_encoded_credential_stack_tuple_probe_is_masked(encoded: str, secret: str) -> None:
    probe = build_rules_projection_adapter(stack_tuple=encoded).probe()
    assert probe.succeeded is False
    assert encoded not in probe.detail
    assert secret not in probe.detail


def test_sensitive_assignment_in_rule_source_path_is_masked_in_error() -> None:
    adapter = _adapter()
    path = ".farna/resources/rules/api_key=secretword.md"
    source = clean_reference_source()
    source[path] = "---\nkind: rule\nid: safe-path\ndisplayName: Safe path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert "secretword" not in str(exc_info.value)
    assert all("secretword" not in offending for offending in exc_info.value.paths)
    multiword_path = f".farna/resources/rules/{_CREDENTIAL_SHAPES[0]} password: my secret value.md"
    multiword_source = clean_reference_source()
    multiword_source[multiword_path] = "---\nkind: rule\nid: multiword\ndisplayName: Multiword\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as multiword_info:
        adapter.compile_rules(multiword_source)
    assert "secret value" not in str(multiword_info.value)
    assert "my secret" not in str(multiword_info.value)
    two_assignment_path = ".farna/resources/rules/api_key=secretword password=secondsecret.md"
    two_assignment_source = clean_reference_source()
    two_assignment_source[two_assignment_path] = "---\nkind: rule\nid: two-assignment\ndisplayName: Two assignment\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as two_assignment_info:
        adapter.compile_rules(two_assignment_source)
    assert "secondsecret" not in str(two_assignment_info.value)
    multiline_path = 'x/password: "line1\nline2secret".md'
    multiline_source = clean_reference_source()
    multiline_source[multiline_path] = "---\nkind: rule\nid: multiline\ndisplayName: Multiline\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as multiline_info:
        adapter.compile_rules(multiline_source)
    assert "line2secret" not in str(multiline_info.value)
    camel_path = ".farna/resources/rules/Use apiKey: hunter2.md"
    camel_source = clean_reference_source()
    camel_source[camel_path] = "---\nkind: rule\nid: camel-path\ndisplayName: Camel path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as camel_path_info:
        adapter.compile_rules(camel_source)
    assert "hunter2" not in str(camel_path_info.value)
    spaced_path = ".farna/resources/rules/database  url: hunter2.md"
    spaced_source = clean_reference_source()
    spaced_source[spaced_path] = "---\nkind: rule\nid: spaced-path\ndisplayName: Spaced path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as spaced_path_info:
        adapter.compile_rules(spaced_source)
    assert "hunter2" not in str(spaced_path_info.value)
    nested_path = '.farna/resources/rules/notes: "api_key: hunter2".md'
    nested_source = clean_reference_source()
    nested_source[nested_path] = "missing frontmatter\n"
    with pytest.raises(RulesProjectionCredentialError) as nested_path_info:
        adapter.compile_rules(nested_source)
    assert "hunter2" not in str(nested_path_info.value)
    escaped_path = '.farna/resources/rules/{"\\u0070assword": "hunter2"}.md'
    escaped_source = clean_reference_source()
    escaped_source[escaped_path] = "---\nkind: rule\nid: escaped-path\ndisplayName: Escaped path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as escaped_path_info:
        adapter.compile_rules(escaped_source)
    assert "hunter2" not in str(escaped_path_info.value)
    quoted_path = '.farna/resources/rules/{\\"api_key\\": \\"hunter2\\"}.md'
    quoted_source = clean_reference_source()
    quoted_source[quoted_path] = "missing frontmatter\n"
    with pytest.raises(RulesProjectionCredentialError) as quoted_path_info:
        adapter.compile_rules(quoted_source)
    assert "hunter2" not in str(quoted_path_info.value)
    invalid_escape_source = _rule_source_with_body("literal \\U00110000 stays text", rule_id="invalid-escape")
    assert "invalid-escape" in {document.document_id for document in adapter.compile_rules(invalid_escape_source).documents}
    block_path = ".farna/resources/rules/'api_key': |\n  hunter2.md"
    block_source = clean_reference_source()
    block_source[block_path] = "---\nkind: rule\nid: block-path\ndisplayName: Block path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as block_path_info:
        adapter.compile_rules(block_source)
    assert "hunter2" not in str(block_path_info.value)


def test_malformed_yaml_error_does_not_echo_a_sensitive_value() -> None:
    adapter = _adapter()
    source = {
        ".farna/resources/rules/broken.md": '---\nkind: rule\nid: broken\ndisplayName: "supersecretword\n---\nbody',
    }
    with pytest.raises(RulesProjectionInputError) as exc_info:
        adapter.compile_rules(source)
    error = exc_info.value
    assert "supersecretword" not in str(error)
    rendered_traceback = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert "supersecretword" not in rendered_traceback
    assert error.__cause__ is None


def test_yaml_named_escape_bearer_in_frontmatter_is_refused() -> None:
    adapter = _adapter()
    source = {
        ".farna/resources/rules/named-escape.md": '---\nkind: rule\nid: named-escape\ndisplayName: "Bearer\\tabcdef1234567890"\n---\n\nSafe body.\n',
    }
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert "abcdef1234567890" not in str(exc_info.value)


def test_normalisation_pass_limit_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules_projection, "_ESCAPE_DECODE_PASS_LIMIT", 1)
    assert rules_projection._normalise_escaped_text(r"\\u0067hp_") == r"\u0067hp_"


def test_plural_frontmatter_keys_are_not_treated_as_credentials() -> None:
    adapter = _adapter()
    source = {
        ".farna/resources/rules/plural.md": '---\nkind: rule\nid: plural\ndisplayName: Plural\nkeys: [one, two]\ncredentials: none\ntokens: [alpha, beta]\npasswords: "two words"\nsecrets: null\n---\n\nSafe body.\n',
    }
    assert "plural" in {document.document_id for document in adapter.compile_rules(source).documents}


@pytest.mark.parametrize(
    ("assignment", "secret"),
    [
        ("passwords: mysecretword", "mysecretword"),
        ("passwords: mysecretword # keep out of source", "mysecretword"),
        ('passwords: "mysecretword"', "mysecretword"),
        ('passwords: "mysecretword".', "mysecretword"),
        ("passwords: 'mysecretword',", "mysecretword"),
        ("tokens: abcdEFGH", "abcdEFGH"),
        ("api_keys: mysecretword", "mysecretword"),
        ("secrets: hunter", "hunter"),
        ("passwords:\n  mysecret", "mysecret"),
        ("api_keys:\n  abcdEFGH", "abcdEFGH"),
        ("secrets:\n  hunter", "hunter"),
        ("passwords:\n  # rotated on 2026-12-01\n  mysecretword", "mysecretword"),
        ("passwords:  # rotated on 2026-12-01\n  mysecretword", "mysecretword"),
        ("passwords:\n  # items\n  - mysecretword", "mysecretword"),
        ("passwords: [correcthorsebatterystaple]", "correcthorsebatterystaple"),
        ("passwords: [mysecretword]", "mysecretword"),
        ("passwords: [hunter]", "hunter"),
        ("passwords: [hunter, bob]", "hunter"),
        ('passwords: ["hunter"]', "hunter"),
        ("passwords: [\n  correcthorsebatterystaple\n]", "correcthorsebatterystaple"),
        ("passwords: [\n  hunter,\n  bob\n]", "hunter"),
        ("tokens: [123456789]", "123456789"),
        ("tokens: [abcdEFGH]", "abcdEFGH"),
        ("passwords: [sk_live_a1B2c3D4e5F6g7H8i9J0]", "sk_live_a1B2c3D4e5F6g7H8i9J0"),
        ("tokens: [abc/def]", "abc/def"),
        ("tokens: abc%20def", "abc%20def"),
        ("tokens: mysecret&#32;word", "mysecret&#32;word"),
        ("passwords&#58; mysecretword", "mysecretword"),
        ("passwords%3A mysecretword", "mysecretword"),
    ],
    ids=[
        "passwords-inline",
        "passwords-inline-comment",
        "passwords-quoted",
        "passwords-quoted-period",
        "passwords-single-quoted-comma",
        "tokens-inline",
        "api-keys-inline",
        "secrets-inline",
        "passwords-block",
        "api-keys-block",
        "secrets-block",
        "passwords-comment-block",
        "passwords-inline-comment-block",
        "passwords-comment-list",
        "passwords-flow-long",
        "passwords-flow-plain",
        "passwords-flow-short",
        "passwords-flow-short-list",
        "passwords-flow-quoted-short",
        "passwords-flow-multiline-long",
        "passwords-flow-multiline-short",
        "tokens-flow-digits",
        "tokens-flow-mixed",
        "passwords-flow-secret-shape",
        "tokens-flow-symbol",
        "tokens-encoded-space",
        "tokens-html-encoded-space",
        "passwords-html-entity",
        "passwords-percent-encoded",
    ],
)
def test_plural_sensitive_assignments_with_plain_letter_secrets_are_refused(assignment: str, secret: str) -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body(assignment, rule_id="plural-secret")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert secret not in str(body_info.value)
    frontmatter_source = {
        ".farna/resources/rules/pluralfront.md": f"---\nkind: rule\nid: pluralfront\ndisplayName: Pluralfront\n{assignment}\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert secret not in str(front_info.value)


@pytest.mark.parametrize(
    ("assignment", "secret"),
    [
        ("tokens: mysecretword in config.", "mysecretword"),
        ("passwords: mysecretword in config.", "mysecretword"),
        ("secrets: hunter in prod.", "hunter"),
        ("keys: mysecretword in config.", "mysecretword"),
    ],
    ids=["tokens-prose-tail", "passwords-prose-tail", "secrets-prose-tail", "keys-prose-tail"],
)
def test_plural_sensitive_plain_letter_assignments_with_prose_are_refused(assignment: str, secret: str) -> None:
    adapter = _adapter()
    with pytest.raises(RulesProjectionCredentialError) as info:
        adapter.compile_rules(_rule_source_with_body(assignment, rule_id="plural-prose-secret"))
    assert secret not in str(info.value)


def test_legitimate_guidance_prose_with_plural_sensitive_word_remains_projectable() -> None:
    adapter = _adapter()
    source = _rule_source_with_body(
        "Permission names: name a key carefully. Keep secret material out of config prose.",
        rule_id="plural-guidance-prose",
    )
    assert ".farna-rules/plural-guidance-prose.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(source)).files]


def test_benign_plural_sensitive_assignments_remain_projectable() -> None:
    adapter = _adapter()
    benign_source = _rule_source_with_body(
        'keys: [one, two]\ncredentials: none\ntokens: [alpha, beta]\npasswords: "two words"\nsecrets: null\ncredentials: false\nkeywords: security\nmonkey_patch: patched\n',
        rule_id="plural-benign",
    )
    assert ".farna-rules/plural-benign.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(benign_source)).files]
    comment_source = _rule_source_with_body("tokens:  # none configured\nnext: value\n", rule_id="plural-comment")
    assert ".farna-rules/plural-comment.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(comment_source)).files]
    dash_comment_source = _rule_source_with_body("tokens:  # none yet\n---\n", rule_id="plural-dash-comment")
    assert ".farna-rules/plural-dash-comment.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(dash_comment_source)).files]
    keywords_frontmatter = {
        ".farna/resources/rules/keywordsfront.md": "---\nkind: rule\nid: keywordsfront\ndisplayName: Keywordsfront\nkeywords: security\n---\n\nSafe body.\n",
    }
    assert "keywordsfront" in {document.document_id for document in adapter.compile_rules(keywords_frontmatter).documents}
    flow_identifiers_source = _rule_source_with_body(
        "keys: [SENTRY_DSN, <placeholder>]\nsecrets: [GITHUB_TOKEN, NPM_TOKEN]\nkeywords: [security-guides]\n",
        rule_id="plural-flow-identifiers",
    )
    assert ".farna-rules/plural-flow-identifiers.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(flow_identifiers_source)).files]
    prose_source = _rule_source_with_body(
        "Credentials: decrypted values never enter state. Permission keys: name a key carefully.\n"
        "passwords: <placeholder>\ntokens: $GITHUB_TOKEN\ntokens: \\$GITHUB_TOKEN\n"
        "passwords: \\<placeholder\\>\nUse token auth: see the docs.\n"
        "The password policy: rotate every 90 days.\n"
        "The secret rotation procedure: follow the runbook.\n"
        "The key management guide: check the vault.\n"
        "Use token auth: `git` for auth.\n"
        "Use token auth: `git clone` for auth.\n"
        "The password policy: 90-day rotation.\n"
        "Git operations need explicit token auth: `git clone https://x-access-token:$GITHUB_TOKEN@farnalabs/repo`, push the same way.\n"
        "The key format: `ghp_demo` is documented.\n",
        rule_id="plural-prose",
    )
    assert ".farna-rules/plural-prose.md" in [file.path for file in adapter.project_rules(adapter.compile_rules(prose_source)).files]


@pytest.mark.parametrize(
    ("assignment", "secret"),
    [
        ("token_value: Passw0rd123!", "Passw0rd123!"),
        ("api_key_value: MyRealApiKey123", "MyRealApiKey123"),
        ("client_secret_value: topsecretvalue", "topsecretvalue"),
        ("db_password_enc: encpassword123", "encpassword123"),
        ("token_values: mysecretword", "mysecretword"),
        ("database_url_primary: huntertwo", "huntertwo"),
    ],
    ids=["token-value", "api-key-value", "client-secret-value", "db-password-enc", "token-values-plain", "database-url-compound"],
)
def test_compound_underscore_sensitive_key_assignments_are_refused(assignment: str, secret: str) -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body(assignment, rule_id="compound-secret")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert secret not in str(body_info.value)
    frontmatter_source = {
        ".farna/resources/rules/compoundfront.md": f"---\nkind: rule\nid: compoundfront\ndisplayName: Compoundfront\n{assignment}\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert secret not in str(front_info.value)


def test_credential_detector_prose_and_flow_branch_controls() -> None:
    prose_match = rules_projection._SENSITIVE_ASSIGNMENT_PATTERN.search("Use token auth: `git` for auth.")
    assert prose_match is not None
    assert rules_projection._is_prose_key_phrase("token auth", "Use token auth: `git` for auth.", prose_match) is True
    long_match = rules_projection._SENSITIVE_ASSIGNMENT_PATTERN.search("Use token auth: abcdefghijk for auth.")
    assert long_match is not None
    assert rules_projection._is_prose_key_phrase("token auth", "Use token auth: abcdefghijk for auth.", long_match) is False
    masked_match = rules_projection._SENSITIVE_ASSIGNMENT_PATTERN.search("Use token auth: ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA for auth.")
    assert masked_match is not None
    assert (
        rules_projection._is_prose_key_phrase(
            "token auth",
            "Use token auth: ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA for auth.",
            masked_match,
        )
        is False
    )
    flow_match = rules_projection._SENSITIVE_ASSIGNMENT_PATTERN.search("tokens: [ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA]")
    assert flow_match is not None
    assert rules_projection._flow_list_is_secret("tokens: [ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA]", flow_match) is True

    adapter = _adapter()
    path = ".farna/resources/rules/token_value=Passw0rd123!.md"
    source = clean_reference_source()
    source[path] = "---\nkind: rule\nid: compound-path\ndisplayName: Compound path\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert "Passw0rd123!" not in str(exc_info.value)
    assert all("Passw0rd123!" not in offending for offending in exc_info.value.paths)


@pytest.mark.parametrize(
    "assignment",
    [
        "accessTokens: mysecretword",
        "apiKeys: mysecretword",
        "clientSecrets: mysecretword",
        "authTokens: mysecretword",
        "tokenValues: mysecretword",
        "myPasswords: mysecretword",
        "APIKeys: mysecretword",
        "apikeys: mysecretword",
        "accesstokens: mysecretword",
        "authtokens: mysecretword",
        "clientsecrets: mysecretword",
        "mypasswords: mysecretword",
        "somekeys: mysecretword",
        "privatekeys: mysecretword",
        "dbpasswords: mysecretword",
        "tokenvalues: mysecretword",
    ],
    ids=[
        "access-tokens",
        "api-keys",
        "client-secrets",
        "auth-tokens",
        "token-values",
        "my-passwords",
        "upper-api-keys",
        "concatenated-apikeys",
        "concatenated-access-tokens",
        "concatenated-auth-tokens",
        "concatenated-client-secrets",
        "concatenated-my-passwords",
        "concatenated-some-keys",
        "concatenated-private-keys",
        "concatenated-db-passwords",
        "concatenated-token-values",
    ],
)
def test_camel_case_and_concatenated_plural_sensitive_keys_are_refused(assignment: str) -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body(assignment, rule_id="camel-plural")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert "mysecretword" not in str(body_info.value)
    frontmatter_source = {
        ".farna/resources/rules/camelplural.md": f"---\nkind: rule\nid: camelplural\ndisplayName: Camelplural\n{assignment}\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert "mysecretword" not in str(front_info.value)


@pytest.mark.parametrize(
    "body",
    [
        "...token: hunter2",
        "-token: hunter2",
        ".token: hunter2",
        "prefix.token: hunter2",
        "a-token: hunter2",
    ],
    ids=["ellipsis-prefix", "hyphen-prefix", "dot-prefix", "dotted-key", "hyphenated-key"],
)
def test_punctuation_prefixed_sensitive_keys_are_refused(body: str) -> None:
    adapter = _adapter()
    source = _rule_source_with_body(body, rule_id="punctuation-prefix")
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert "hunter2" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("assignment", "secret"),
    [
        ("Set token value: mysecretword in the config.", "mysecretword"),
        ("Configure token value: Passw0rd123! for auth.", "Passw0rd123!"),
        ("token values: mysecretword in the config.", "mysecretword"),
        ("token values: [hunter2] in the config.", "hunter2"),
        ("api key value: mysecretword for the client.", "mysecretword"),
        ("database url primary: huntertwo for prod.", "huntertwo"),
        ("Use token auth: hunter2 in prod.", "hunter2"),
        ("The token value: mysecretword in the config.", "mysecretword"),
    ],
    ids=[
        "token-value-prose-tail",
        "token-value-secret-tail",
        "token-values-prose-tail",
        "token-values-flow-tail",
        "api-key-value-prose-tail",
        "database-url-primary-prose-tail",
        "token-auth-short-secret-tail",
        "the-token-value-prose-tail",
    ],
)
def test_spaced_compound_assignments_with_trailing_prose_are_refused(assignment: str, secret: str) -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body(assignment, rule_id="spaced-prose-tail")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert secret not in str(body_info.value)
    frontmatter_source = {
        ".farna/resources/rules/spacedprosetail.md": f"---\nkind: rule\nid: spacedprosetail\ndisplayName: Spaced prose tail\n{assignment}\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert secret not in str(front_info.value)


@pytest.mark.parametrize(
    ("assignment", "secret"),
    [
        ("token value: mysecretword", "mysecretword"),
        ("password value: hunter2", "hunter2"),
        ("token values: mysecretword", "mysecretword"),
        ("api key value: mysecretword", "mysecretword"),
        ("client secret value: mysecretword", "mysecretword"),
        ("db password enc: encpassword123", "encpassword123"),
        ("database url primary: huntertwo", "huntertwo"),
    ],
    ids=[
        "token-value",
        "password-value",
        "token-values",
        "api-key-value",
        "client-secret-value",
        "db-password-enc",
        "database-url-primary",
    ],
)
def test_spaced_compound_sensitive_key_assignments_are_refused(assignment: str, secret: str) -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body(assignment, rule_id="spaced-compound")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert secret not in str(body_info.value)
    frontmatter_source = {
        ".farna/resources/rules/spacedcompound.md": f"---\nkind: rule\nid: spacedcompound\ndisplayName: Spacedcompound\n{assignment}\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert secret not in str(front_info.value)


def test_credential_shaped_rule_source_path_is_refused_without_leaking_it() -> None:
    adapter = _adapter()
    credential = _CREDENTIAL_SHAPES[0]
    path = f".farna/resources/rules/{credential}.md"
    source = clean_reference_source()
    source[path] = "---\nkind: rule\nid: safe\ndisplayName: Safe\n---\n\nSafe body.\n"
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    error = exc_info.value
    assert credential not in str(error)
    assert all(credential not in offending for offending in error.paths)
    assert error.paths
    with pytest.raises(RulesProjectionInputError) as duplicate_info:
        adapter.compile_rules({f" {credential} ": "first", credential: "second"})
    assert credential not in str(duplicate_info.value)
    with pytest.raises(RulesProjectionInputError) as content_info:
        adapter.compile_rules({credential: cast("Any", 7)})
    assert credential not in str(content_info.value)
    credential_probe = build_rules_projection_adapter(stack_tuple=credential).probe()
    assert credential_probe.succeeded is False
    assert credential not in credential_probe.detail


def test_yaml_escaped_credential_in_frontmatter_is_refused_without_leaking() -> None:
    adapter = _adapter()
    credential = _CREDENTIAL_SHAPES[0]
    escaped = "\\u0067" + credential[1:]
    source = {
        ".farna/resources/rules/escaped.md": f'---\nkind: rule\nid: escaped\ndisplayName: "{escaped}"\n---\n\nSafe body.\n',
    }
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert credential not in str(exc_info.value)
    wrong_kind_source = {
        ".farna/resources/rules/escaped-kind.md": f'---\nkind: "{escaped}"\nid: escaped-kind\ndisplayName: X\n---\n\nSafe body.\n',
    }
    with pytest.raises(RulesProjectionCredentialError) as kind_info:
        adapter.compile_rules(wrong_kind_source)
    assert credential not in str(kind_info.value)
    unused_key_source = {
        ".farna/resources/rules/unused.md": f'---\nkind: rule\nid: unused\ndisplayName: Unused\nnotes: "{escaped}"\n---\n\nSafe body.\n',
    }
    with pytest.raises(RulesProjectionCredentialError) as unused_info:
        adapter.compile_rules(unused_key_source)
    assert credential not in str(unused_info.value)
    list_credential_source = {
        ".farna/resources/rules/list.md": f'---\nkind: rule\nid: list\ndisplayName: List\nnotes:\n  - "{escaped}"\n---\n\nSafe body.\n',
    }
    with pytest.raises(RulesProjectionCredentialError) as list_info:
        adapter.compile_rules(list_credential_source)
    assert credential not in str(list_info.value)
    benign_list_source = {
        ".farna/resources/rules/benign.md": "---\nkind: rule\nid: benign\ndisplayName: Benign\ntags: [one, two]\npriority: 3\n---\n\nSafe body.\n",
    }
    assert adapter.compile_rules(benign_list_source).documents[0].document_id == "benign"
    duplicate_source = {
        ".farna/resources/guidance/a.md": f'---\nkind: guidance\nid: "{escaped}"\ndisplayName: A\nload: always\n---\nbody',
        ".farna/resources/guidance/b.md": f'---\nkind: guidance\nid: "{escaped}"\ndisplayName: B\nload: always\n---\nbody',
    }
    with pytest.raises(RulesProjectionCredentialError) as duplicate_info:
        adapter.compile_rules(duplicate_source)
    assert credential not in str(duplicate_info.value)


def test_credential_in_non_document_rule_source_is_refused() -> None:
    adapter = _adapter()
    source = clean_reference_source()
    source[".farna/personas/fixer.yaml"] = f"kind: persona\nid: fixer\napi_key: {_CREDENTIAL_SHAPES[0]}\n"
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.compile_rules(source)
    assert exc_info.value.paths == (".farna/personas/fixer.yaml",)
    assert _CREDENTIAL_SHAPES[0] not in str(exc_info.value)


def _credential_carrying_artefact(adapter: RulesProjectionAdapter, credential: str) -> CompiledRuleArtefact:
    clean = adapter.compile_rules(clean_reference_source())
    leaked_content = f"Leaked {credential}\n"
    leaked_document = replace(clean.documents[0], content=leaked_content, content_digest=_content_digest(leaked_content))
    tampered = replace(clean, documents=(leaked_document, *clean.documents[1:]))
    return replace(tampered, digest=compiled_artefact_digest(tampered))


def test_credential_carrying_compiled_artefact_is_refused_by_projection_pin_and_drift() -> None:
    adapter = _adapter()
    credential = _CREDENTIAL_SHAPES[0]
    tampered = _credential_carrying_artefact(adapter, credential)
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.project_rules(tampered)
    assert exc_info.value.paths == (tampered.documents[0].target_path,)
    assert credential not in str(exc_info.value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.project_rules(tampered, stack_tuple="typescript-pnpm-vitest")
    with pytest.raises(RulesProjectionCredentialError) as serialize_info:
        compiled_artefact_to_dict(tampered)
    assert credential not in str(serialize_info.value)
    tampered_payload = {
        "stack_tuple": tampered.stack_tuple,
        "source_digest": tampered.source_digest,
        "digest": tampered.digest,
        "source_digests": [{"path": path, "digest": digest} for path, digest in tampered.source_digests],
        "documents": [
            {
                "source_path": document.source_path,
                "target_path": document.target_path,
                "kind": document.kind,
                "document_id": document.document_id,
                "display_name": document.display_name,
                "content": document.content,
                "content_digest": document.content_digest,
            }
            for document in tampered.documents
        ],
    }
    with pytest.raises(RulesProjectionCredentialError) as load_info:
        compiled_artefact_from_dict(tampered_payload)
    assert credential not in str(load_info.value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.pin_compiled_digest(tampered)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.detect_drift(clean_reference_source(), tampered)


def test_credential_in_compiled_artefact_metadata_is_refused_by_projection() -> None:
    adapter = _adapter()
    clean = adapter.compile_rules(clean_reference_source())
    credential = _CREDENTIAL_SHAPES[0]
    leaked_document = replace(clean.documents[0], display_name=credential)
    tampered = replace(clean, documents=(leaked_document, *clean.documents[1:]))
    tampered = replace(tampered, digest=compiled_artefact_digest(tampered))
    with pytest.raises(RulesProjectionCredentialError) as exc_info:
        adapter.project_rules(tampered)
    assert credential not in str(exc_info.value)
    leaked_source_digests = ((credential, clean.source_digests[0][1]), *clean.source_digests[1:])
    leaked_source = replace(clean, source_digests=leaked_source_digests)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.project_rules(replace(leaked_source, digest=compiled_artefact_digest(leaked_source)))
    leaked_source_digest_value = ((clean.source_digests[0][0], credential), *clean.source_digests[1:])
    leaked_value = replace(clean, source_digests=leaked_source_digest_value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.project_rules(replace(leaked_value, digest=compiled_artefact_digest(leaked_value)))
    leaked_top_level = replace(clean, source_digest=credential)
    leaked_top_level = replace(leaked_top_level, digest=compiled_artefact_digest(leaked_top_level))
    with pytest.raises(RulesProjectionCredentialError) as top_level_info:
        adapter.project_rules(leaked_top_level)
    assert "compiled-rule-artefact:source_digest" in top_level_info.value.paths
    assert credential not in str(top_level_info.value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.pin_compiled_digest(leaked_top_level)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.detect_drift(clean_reference_source(), leaked_top_level)
    leaked_digest = replace(clean, digest=credential)
    with pytest.raises(RulesProjectionCredentialError) as digest_info:
        adapter.project_rules(leaked_digest)
    assert "compiled-rule-artefact:digest" in digest_info.value.paths
    assert credential not in str(digest_info.value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.pin_compiled_digest(leaked_digest)
    leaked_stack = replace(clean, stack_tuple=credential)
    with pytest.raises(RulesProjectionCredentialError) as stack_info:
        adapter.project_rules(leaked_stack)
    assert "compiled-rule-artefact:stack_tuple" in stack_info.value.paths
    assert credential not in str(stack_info.value)
    with pytest.raises(RulesProjectionCredentialError):
        adapter.pin_compiled_digest(leaked_stack)
    with pytest.raises(RulesProjectionCredentialError) as stack_input_info:
        adapter.compile_rules(clean_reference_source(), stack_tuple=credential)
    assert credential not in str(stack_input_info.value)
    with pytest.raises(RulesProjectionCredentialError) as stack_override_info:
        adapter.project_rules(clean, stack_tuple=credential)
    assert credential not in str(stack_override_info.value)
    leaked_target_document = replace(clean.documents[0], target_path=f"../{credential}.md")
    leaked_target = replace(clean, documents=(leaked_target_document, *clean.documents[1:]))
    leaked_target = replace(leaked_target, digest=compiled_artefact_digest(leaked_target))
    with pytest.raises(RulesProjectionCredentialError) as target_info:
        adapter.project_rules(leaked_target)
    assert credential not in str(target_info.value)
    assert all(credential not in offending for offending in target_info.value.paths)
    for missing_source in (None, {}):
        with pytest.raises(RulesProjectionCredentialError):
            adapter.detect_drift(missing_source, leaked_top_level)
        with pytest.raises(RulesProjectionCredentialError):
            adapter.detect_drift(missing_source, leaked_digest)
        with pytest.raises(RulesProjectionCredentialError):
            adapter.detect_drift(missing_source, leaked_stack)
    duplicate = replace(clean, documents=(clean.documents[0], clean.documents[0], *clean.documents[1:]))
    duplicate = replace(duplicate, digest=compiled_artefact_digest(duplicate))
    with pytest.raises(RulesProjectionInputError, match="duplicate projected target paths"):
        adapter.project_rules(duplicate)


def test_clean_rule_source_with_benign_token_prose_is_projected() -> None:
    adapter = _adapter()
    source = _rule_source_with_body("Do not paste a token into a rule file; keep credentials out of rule text.")
    projected = adapter.project_rules(adapter.compile_rules(source))
    assert ".farna-rules/leak.md" in [file.path for file in projected.files]
    bearer_source = _rule_source_with_body("Use a Bearer token in the Authorization header.", rule_id="bearer")
    bearer_projection = adapter.project_rules(adapter.compile_rules(bearer_source))
    assert ".farna-rules/bearer.md" in [file.path for file in bearer_projection.files]
    url_source = _rule_source_with_body("Clone with https://x-access-token:$GITHUB_TOKEN@github.com/farnalabs/farna-control.git", rule_id="url")
    url_projection = adapter.project_rules(adapter.compile_rules(url_source))
    assert ".farna-rules/url.md" in [file.path for file in url_projection.files]
    prose_source = _rule_source_with_body(
        'Credentials: decrypted values never enter state. Permission keys: name a key carefully.\nBearer redacted and Bearer $GITHUB_TOKEN and Bearer {{token}}.\napi_key: <your-key>. api_key: $API_KEY. api_key: redacted. api_key: tombstone. api_key: "". api_key: ••••••.',
        rule_id="prose",
    )
    prose_projection = adapter.project_rules(adapter.compile_rules(prose_source))
    assert ".farna-rules/prose.md" in [file.path for file in prose_projection.files]


def test_sensitive_key_assignments_are_refused_in_rule_source_and_frontmatter() -> None:
    adapter = _adapter()
    body_source = _rule_source_with_body("Set api_key: hunter2 in the client.")
    with pytest.raises(RulesProjectionCredentialError) as body_info:
        adapter.compile_rules(body_source)
    assert "hunter2" not in str(body_info.value)
    env_source = _rule_source_with_body("export API_KEY=hunter2", rule_id="env")
    with pytest.raises(RulesProjectionCredentialError):
        adapter.compile_rules(env_source)
    frontmatter_source = {
        ".farna/resources/rules/front.md": "---\nkind: rule\nid: front\ndisplayName: Front\napi_key: hunter2\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as front_info:
        adapter.compile_rules(frontmatter_source)
    assert "hunter2" not in str(front_info.value)
    plain_frontmatter = {
        ".farna/resources/rules/plainfront.md": "---\nkind: rule\nid: plainfront\ndisplayName: Plainfront\napi_key: secretword\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError) as plain_info:
        adapter.compile_rules(plain_frontmatter)
    assert "secretword" not in str(plain_info.value)
    placeholder_source = _rule_source_with_body("Set api_key: <your-api-key> in the client.", rule_id="placeholder")
    assert "placeholder" in {document.document_id for document in adapter.compile_rules(placeholder_source).documents}
    for value, rule_id in (("abc-def", "symbol"), ("abcdefghijklmnop", "length")):
        secret_source = _rule_source_with_body(f"Set api_key: {value} in the client.", rule_id=rule_id)
        with pytest.raises(RulesProjectionCredentialError):
            adapter.compile_rules(secret_source)
    for key in ("tokens", "credentials", "keys"):
        plural_secret = _rule_source_with_body(f"{key}: hunter2", rule_id=f"{key}-secret")
        with pytest.raises(RulesProjectionCredentialError):
            adapter.compile_rules(plural_secret)
    symbol_plural = _rule_source_with_body("tokens: abc-def", rule_id="symbol-plural")
    with pytest.raises(RulesProjectionCredentialError):
        adapter.compile_rules(symbol_plural)
    for body in (
        "Set api_key: secretword in the config.",
        "Set password: letmein in the config.",
        "database url: hunter2",
        '"database url": hunter2',
        "database  url: hunter2",
        "api\tkey: hunter2",
        "accessToken: hunter2",
        "clientSecret: hunter2",
        "'api_key': hunter2",
        "'database url': hunter2",
        'config: {"api_key": "hunter2"}',
        '{"credentials": {"password": "hunter2"}}',
        "credentials:\n  password: hunter2",
        "credentials:\n  value: correcthorsebatterystaple",
        '{"\\u0070assword": "hunter2"}',
        '{"\\x70assword": "hunter2"}',
        '{"\\U00000070assword": "hunter2"}',
        '{\\"api_key\\": \\"hunter2\\"}',
        "Use apiKey: hunter2 in the client.",
        "Set accessToken: hunter2 in config.",
        "export apiKey=letmein",
        "Here clientSecret=letmein works",
        "databaseUrl: hunter2",
        "databaseURL: hunter2",
        "Authorization: Bearer hunter2",
        "Authorization: Bearer abcdef",
        "password:\n  hunter2",
    ):
        body_secret = _rule_source_with_body(body, rule_id="body-secret")
        with pytest.raises(RulesProjectionCredentialError) as body_secret_info:
            adapter.compile_rules(body_secret)
        assert "hunter2" not in str(body_secret_info.value)
        assert "secretword" not in str(body_secret_info.value)
        assert "letmein" not in str(body_secret_info.value)
    plural_frontmatter = {
        ".farna/resources/rules/pluralsecret.md": "---\nkind: rule\nid: pluralsecret\ndisplayName: Pluralsecret\ntokens: hunter2\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError):
        adapter.compile_rules(plural_frontmatter)
    for name, body in (
        ("block-list", "tokens:\n  - hunter2"),
        ("block-scalar", "tokens: |\n  hunter2"),
        ("block-mapping", "credentials:\n  value: correcthorsebatterystaple"),
        ("scalar-continuation", "api_key:\n  secretword"),
        ("container-list", "api_key:\n  - one\n  - two"),
        ("numeric-scalar", "api_key:\n  12345678"),
        ("boolean-scalar", "password:\n  true"),
        ("numeric-list", "tokens:\n  - 12345678"),
        ("escaped-key-scalar", '"\\u0061\\u0070\\u0069\\u005f\\u006b\\u0065\\u0079": secretword'),
        ("escaped-key-container", '"\\u0061\\u0070\\u0069\\u005f\\u006b\\u0065\\u0079":\n  - one'),
        ("escaped-key-number", '"\\u0061\\u0070\\u0069\\u005f\\u006b\\u0065\\u0079":\n  12345678'),
        ("escaped-plural-number", '"\\u0074\\u006f\\u006b\\u0065\\u006e\\u0073":\n  - 12345678'),
    ):
        block_frontmatter = {
            f".farna/resources/rules/{name}.md": f"---\nkind: rule\nid: {name}\ndisplayName: {name}\n{body}\n---\n\nSafe body.\n",
        }
        with pytest.raises(RulesProjectionCredentialError):
            adapter.compile_rules(block_frontmatter)
    list_frontmatter = {
        ".farna/resources/rules/listfront.md": "---\nkind: rule\nid: listfront\ndisplayName: Listfront\napi_key: [one, two]\n---\n\nSafe body.\n",
    }
    with pytest.raises(RulesProjectionCredentialError):
        adapter.compile_rules(list_frontmatter)
    placeholder_frontmatter = {
        ".farna/resources/rules/placeholderfront.md": "---\nkind: rule\nid: placeholderfront\ndisplayName: Placeholderfront\napi_key: <your-key>\n---\n\nSafe body.\n",
    }
    assert "placeholderfront" in {document.document_id for document in adapter.compile_rules(placeholder_frontmatter).documents}


def test_projected_rules_are_reported_detection_only_data() -> None:
    adapter = _adapter()
    projected = adapter.project_rules(adapter.compile_rules(clean_reference_source()))
    assert projected.provenance_class == ProvenanceClass.REPORTED.value
    assert projected.detection_only is True
    assert projected.label == DETECTION_ONLY_LABEL
    assert projected.files
    for file in projected.files:
        assert file.provenance_class == ProvenanceClass.REPORTED.value
        assert file.detection_only is True
        assert file.label == DETECTION_ONLY_LABEL
        assert file.author == adapter.adapter_identity
    assert len(projected.detection_only_outputs) == len(projected.files)
    assert all(output.source_kind is DetectionSourceKind.PROJECTED_RULE_FILE for output in projected.detection_only_outputs)
    assert all(output.provenance_class is ProvenanceClass.REPORTED for output in projected.detection_only_outputs)
    assert all(output.author == adapter.adapter_identity for output in projected.detection_only_outputs)
    assert all(output.label == DETECTION_ONLY_LABEL for output in projected.detection_only_outputs)
    assert all(output.summary is not None and not find_prevention_claims(output.summary) for output in projected.detection_only_outputs)
    assert not check_detection_only_evidence(projected.detection_only_outputs)


def test_projection_keeps_enforcement_boundary_properties_unchanged() -> None:
    baked_bytes_before = BAKED_CONTROL_PLANE_POLICY_BUNDLE
    bundle = parse_baked_bundle(baked_bytes_before)
    point = PolicyEnforcementPoint(bundle)
    workspace = _enforcement_workspace()
    isolation = _enforcement_isolation()
    before = _inspect_enforcement_boundary(bundle, point, workspace, isolation)
    adapter = _adapter()
    projected = adapter.project_rules(adapter.compile_rules(clean_reference_source()))
    after = _inspect_enforcement_boundary(bundle, point, workspace, isolation)
    assert after == before
    assert baked_bytes_before == BAKED_CONTROL_PLANE_POLICY_BUNDLE
    assert parse_baked_bundle(BAKED_CONTROL_PLANE_POLICY_BUNDLE) == bundle
    assert after["policy_bundle_id"] == "farna-control-floor"
    assert after["enforced_action"] == CONTROL_PLANE_DISPATCH_ACTION
    assert after["enforced_outcome"] == PolicyOutcome.ALLOW.value
    assert after["unlisted_action_refusal"] == ("unlisted.action", "outcome_disagrees_with_bundle")
    assert after["disagreeing_outcome_refusal"] == (CONTROL_PLANE_DISPATCH_ACTION, "outcome_disagrees_with_bundle")
    assert after["allow_root_user"] is False
    assert after["read_only"] is True
    assert after["egress_policy"] == "none"
    assert after["secret_values"] == ("provider-credential-value",)
    assert after["egress_broker_enabled"] is True
    projected_paths = {file.path for file in projected.files}
    policy_rule_ids = cast("tuple[str, ...]", after["policy_rule_ids"])
    policy_rule_actions = cast("tuple[str, ...]", after["policy_rule_actions"])
    assert not projected_paths & set(policy_rule_ids)
    assert not projected_paths & set(policy_rule_actions)
    assert all(_refusal_for_action(point, path) == (path, "outcome_disagrees_with_bundle") for path in projected_paths)
    assert projected.provenance_class == ProvenanceClass.REPORTED.value
    assert projected.detection_only is True


def test_unsafe_document_id_and_compiled_target_path_are_refused() -> None:
    adapter = _adapter()
    with pytest.raises(RulesProjectionInputError, match="id must contain only"):
        adapter.compile_rules(
            {
                ".farna/resources/rules/evil.md": "---\nkind: rule\nid: ../../evil\ndisplayName: Evil\n---\n\nBody.\n",
            },
        )
    compiled = adapter.compile_rules(clean_reference_source())
    escaped_document = replace(compiled.documents[0], target_path="../evil.md")
    escaped = replace(compiled, documents=(escaped_document, *compiled.documents[1:]))
    escaped = replace(escaped, digest=compiled_artefact_digest(escaped))
    with pytest.raises(RulesProjectionInputError, match="outside the projected workspace rule paths"):
        adapter.project_rules(escaped)
    absolute_document = replace(compiled.documents[0], target_path="/tmp/evil.md")
    absolute = replace(compiled, documents=(absolute_document, *compiled.documents[1:]))
    absolute = replace(absolute, digest=compiled_artefact_digest(absolute))
    with pytest.raises(RulesProjectionInputError, match="outside the projected workspace rule paths"):
        adapter.project_rules(absolute)


def test_project_rules_rejects_a_tampered_compiled_artefact_digest() -> None:
    adapter = _adapter()
    compiled = adapter.compile_rules(clean_reference_source())
    tampered = replace(compiled, digest="sha256:" + "2" * 64)
    with pytest.raises(RulesProjectionIntegrityError, match="does not match its content digest") as exc_info:
        adapter.project_rules(tampered)
    assert exc_info.value.error_code == "rules_projection.artefact_integrity"
    stale_content_digest = replace(compiled, documents=(replace(compiled.documents[0], content_digest="sha256:" + "3" * 64), *compiled.documents[1:]))
    stale_content_digest = replace(stale_content_digest, digest=compiled_artefact_digest(stale_content_digest))
    with pytest.raises(RulesProjectionIntegrityError, match="content digest does not match"):
        adapter.pin_compiled_digest(stale_content_digest)
    tampered_source_digests = replace(
        compiled,
        source_digests=(("tampered-path", compiled.source_digests[0][1]), *compiled.source_digests[1:]),
    )
    with pytest.raises(RulesProjectionIntegrityError, match="does not match its content digest"):
        adapter.project_rules(tampered_source_digests)
    with pytest.raises(RulesProjectionIntegrityError, match="does not match its content digest"):
        adapter.pin_compiled_digest(tampered_source_digests)
    assert adapter.detect_drift(clean_reference_source(), tampered_source_digests).state is DriftState.COMPILED_STALE


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ({}, "rule source is empty"),
        ({".farna/resources/rules/x.md": "no frontmatter"}, "missing YAML frontmatter"),
        ({".farna/resources/rules/x.md": "---\nkind: rule\nid: x\n"}, "unterminated YAML frontmatter"),
        ({".farna/resources/rules/x.md": "---\nkind: guidance\nid: x\ndisplayName: X\nload: scoped\n---\nbody"}, "must declare kind 'rule'"),
        ({".farna/config.jsonc": "{}"}, "no rule or guidance documents"),
        (
            {".farna/resources/guidance/x.md": "---\nkind: guidance\nid: x\ndisplayName: X\nload: invalid\n---\nbody"},
            "load must be one of",
        ),
        (
            {".farna/resources/rules/x.md": "---\nkind: rule\nid: \ndisplayName: X\n---\nbody"},
            "non-empty 'id'",
        ),
        (
            {
                ".farna/resources/guidance/first.md": "---\nkind: guidance\nid: x\ndisplayName: First\nload: scoped\n---\nbody",
                ".farna/resources/guidance/second.md": "---\nkind: guidance\nid: x\ndisplayName: Second\nload: scoped\n---\nbody",
            },
            "duplicate target path",
        ),
        (
            {
                ".farna/resources/guidance/first.md": "---\nkind: guidance\nid: x\ndisplayName: First\nload: always\n---\nbody",
                ".farna/resources/guidance/second.md": "---\nkind: guidance\nid: x\ndisplayName: Second\nload: always\n---\nbody",
            },
            "duplicate always-guidance id",
        ),
    ],
    ids=[
        "empty-source",
        "missing-frontmatter",
        "unterminated-frontmatter",
        "wrong-kind",
        "no-documents",
        "invalid-load",
        "missing-id",
        "duplicate-target",
        "duplicate-always-guidance-id",
    ],
)
def test_compile_rejects_malformed_rule_sources(source: dict[str, str], message: str) -> None:
    with pytest.raises(RulesProjectionInputError, match=message) as exc_info:
        _adapter().compile_rules(source)
    assert exc_info.value.error_code == "rules_projection.invalid_input"


def test_rule_source_and_artefact_loader_validation() -> None:
    with pytest.raises(RulesProjectionInputError, match="must be a mapping"):
        RuleSource.from_mapping(cast("Any", ["not", "a", "mapping"]))
    with pytest.raises(RulesProjectionInputError, match="non-empty strings"):
        RuleSource.from_mapping({" ": "content"})
    with pytest.raises(RulesProjectionInputError, match="repeats path"):
        RuleSource.from_mapping({" a ": "content", "a": "other"})
    with pytest.raises(RulesProjectionInputError, match="content must be text"):
        RuleSource.from_mapping({".farna/resources/rules/x.md": cast("Any", 7)})
    with pytest.raises(RulesProjectionInputError, match="RuleSource or a path-to-content mapping"):
        _adapter().compile_rules(cast("Any", 7))
    with pytest.raises(RulesProjectionInputError, match="requires a compiled rule artefact"):
        _adapter().project_rules(cast("Any", 7))
    with pytest.raises(RulesProjectionInputError, match="documents list"):
        compiled_artefact_from_dict({"stack_tuple": "python-uv-pytest"})
    with pytest.raises(RulesProjectionInputError, match="source_digests list"):
        compiled_artefact_from_dict({"stack_tuple": "python-uv-pytest", "documents": []})
    with pytest.raises(RulesProjectionInputError, match="source digest #1 must be a mapping"):
        compiled_artefact_from_dict({"stack_tuple": "python-uv-pytest", "documents": [], "source_digests": ["bad"]})
    with pytest.raises(RulesProjectionInputError, match="document #1 must be a mapping"):
        compiled_artefact_from_dict(
            {
                "stack_tuple": "python-uv-pytest",
                "source_digest": "sha256:" + "0" * 64,
                "digest": "sha256:" + "0" * 64,
                "documents": ["bad"],
                "source_digests": [],
            },
        )


def test_rule_source_with_yaml_parse_error_and_invalid_frontmatter_is_refused() -> None:
    with pytest.raises(RulesProjectionInputError, match="not valid YAML") as exc_info:
        _adapter().compile_rules({".farna/resources/rules/x.md": "---\nkind: [unclosed\n---\nbody"})
    assert exc_info.value.error_code == "rules_projection.invalid_input"
    with pytest.raises(RulesProjectionInputError, match="frontmatter must be a mapping"):
        _adapter().compile_rules({".farna/resources/rules/x.md": "---\n- not-a-mapping\n---\nbody"})
    with pytest.raises(RulesProjectionInputError, match="non-empty 'displayName'"):
        _adapter().compile_rules({".farna/resources/rules/x.md": "---\nkind: rule\nid: x\ndisplayName: 7\n---\nbody"})
    with pytest.raises(RulesProjectionInputError, match="non-empty 'kind'"):
        _adapter().compile_rules({".farna/resources/rules/x.md": "---\nid: x\n---\nbody"})


def test_compiled_artefact_with_invalid_document_fields_is_refused() -> None:
    artefact = _adapter().compile_rules(clean_reference_source())
    payload = compiled_artefact_to_dict(artefact)
    document = payload["documents"][0]
    payload["documents"][0] = {**document, "target_path": ""}
    with pytest.raises(RulesProjectionInputError, match="non-empty 'target_path'"):
        compiled_artefact_from_dict(payload)
    payload = compiled_artefact_to_dict(artefact)
    payload["documents"][0] = {**payload["documents"][0], "content": 7}
    with pytest.raises(RulesProjectionInputError, match="must record a text 'content'"):
        compiled_artefact_from_dict(payload)
    payload = compiled_artefact_to_dict(artefact)
    payload["digest"] = ""
    with pytest.raises(RulesProjectionInputError, match="non-empty 'digest'"):
        compiled_artefact_from_dict(payload)


def test_compiled_artefact_type_and_detection_only_output_serialisation() -> None:
    adapter = _adapter()
    artefact = adapter.compile_rules(clean_reference_source())
    assert isinstance(artefact, CompiledRuleArtefact)
    assert artefact.documents[0].content_digest.startswith("sha256:")
    projected = adapter.project_rules(artefact)
    serialised = projected_rules_to_dict(projected)
    assert serialised["detection_only"] is True
    assert serialised["files"][0]["provenance_class"] == "reported"
    assert serialised["detection_only_outputs"][0]["label"] == DETECTION_ONLY_LABEL
    assert serialised["detection_only_outputs"][0]["source_kind"] == DetectionSourceKind.PROJECTED_RULE_FILE.value


def test_bootstrapper_fixture_sources_compile_and_project() -> None:
    fixture_root = Path(__file__).resolve().parent / "fixtures" / "farna"
    files = {f".farna/{path.relative_to(fixture_root).as_posix()}": path.read_text(encoding="utf-8") for path in sorted(fixture_root.glob("resources/**/*.md"))}
    adapter = _adapter()
    artefact = adapter.compile_rules(files)
    assert artefact.documents
    projected = adapter.project_rules(artefact)
    assert projected.files
    assert not check_detection_only_evidence(projected.detection_only_outputs)
