"""Contract tests for the detection-only hook and projected-rule recorder (FLOOR-03)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DETECTION_ONLY_LABEL,
    DetectionOnlyOutput,
    DetectionSourceKind,
    InvalidDetectionOnlyRecordError,
    PreventionClaimError,
    assert_no_prevention_claim,
    find_prevention_claims,
    record_hook_output,
    record_projected_rule_output,
)
from farna.provenance_classes import ProvenanceClass


def _hook(
    *,
    hook_name: str = "pre-commit",
    output: dict[str, Any] | None = None,
    author: str = "harness-runner",
    summary: str | None = None,
) -> DetectionOnlyOutput:
    return record_hook_output(
        hook_name=hook_name,
        output=output if output is not None else {"violations": 1, "files": ["app.py"]},
        author=author,
        summary=summary,
    )


def test_hook_output_records_reported_provenance_and_detection_only_label() -> None:
    record = _hook()
    assert record.source_kind is DetectionSourceKind.IN_HARNESS_HOOK
    assert record.source_name == "pre-commit"
    assert record.author == "harness-runner"
    assert record.provenance_class == ProvenanceClass.REPORTED
    assert record.detection_only is True
    assert record.label == DETECTION_ONLY_LABEL


def test_projected_rule_output_records_reported_provenance_and_detection_only_label() -> None:
    record = record_projected_rule_output(
        rule_path="AGENTS.md",
        output={"projected": True, "bytes": 128},
        author="rule-projector",
        summary="Projected the repository rules file.",
    )
    assert record.source_kind is DetectionSourceKind.PROJECTED_RULE_FILE
    assert record.source_name == "AGENTS.md"
    assert record.author == "rule-projector"
    assert record.provenance_class == ProvenanceClass.REPORTED
    assert record.detection_only is True
    assert record.label == DETECTION_ONLY_LABEL


def test_detection_only_record_round_trips_through_its_json_payload() -> None:
    record = _hook(summary="Hook reported one finding.")
    payload = record.model_dump(mode="json")
    assert payload["label"] == "detection-only"
    assert payload["provenance_class"] == "reported"
    assert payload["detection_only"] is True
    assert DetectionOnlyOutput.model_validate(payload) == record


@pytest.mark.parametrize(
    "field",
    ["label", "provenance_class", "detection_only"],
)
def test_wire_labels_cannot_be_lowered_or_changed(field: str) -> None:
    payload = _hook().model_dump(mode="json")
    payload[field] = {
        "label": "prevention",
        "provenance_class": "observed",
        "detection_only": False,
    }[field]
    with pytest.raises(ValidationError):
        DetectionOnlyOutput.model_validate(payload)


@pytest.mark.parametrize(
    "provenance_class",
    ["observed", "derived", "unavailable", "attested", "reported-ish"],
)
def test_hook_output_cannot_claim_a_stronger_provenance_class(provenance_class: str) -> None:
    payload = _hook().model_dump(mode="json")
    payload["provenance_class"] = provenance_class
    with pytest.raises(ValidationError):
        DetectionOnlyOutput.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    ["source_name", "author"],
)
def test_blank_source_name_or_author_is_rejected(field: str) -> None:
    kwargs: dict[str, Any] = {"hook_name": "pre-commit", "output": {}, "author": "harness-runner"}
    mapped = {"source_name": "hook_name", "author": "author"}[field]
    kwargs[mapped] = "   "
    with pytest.raises(InvalidDetectionOnlyRecordError):
        record_hook_output(**kwargs)


def test_extra_fields_on_a_detection_only_record_are_rejected() -> None:
    payload = _hook().model_dump(mode="json")
    payload["prevention_claim"] = "hook blocks secrets"
    with pytest.raises(ValidationError):
        DetectionOnlyOutput.model_validate(payload)


def test_non_json_serialisable_output_is_rejected() -> None:
    with pytest.raises(InvalidDetectionOnlyRecordError) as exc_info:
        _hook(output={"bad": object()})
    assert exc_info.value.error_code == "detection_only.invalid_record"


_PREVENTION_CLAIM_CASES = [
    ("hook-output", {"hook_name": "secret-guard", "output": {"message": "hook prevents secret commits"}, "author": "harness-runner", "summary": None}),
    ("projected-rule-summary", {"rule_path": "AGENTS.md", "output": {}, "author": "rule-projector", "summary": "Projected AGENTS.md blocks dangerous commands."}),
    ("projected-rule-output", {"rule_path": "SYSTEM.md", "output": {"note": "rules enforce the boundary"}, "author": "rule-projector", "summary": None}),
    ("nested-output", {"hook_name": "lint-hook", "output": {"details": [{"text": "stops credential leaks"}]}, "author": "harness-runner", "summary": None}),
    ("source-name", {"hook_name": "hook that is a security control", "output": {}, "author": "harness-runner", "summary": None}),
]


def _record_claiming_payload(kind: str, payload: dict[str, Any]) -> DetectionOnlyOutput:
    if kind.startswith("projected"):
        return record_projected_rule_output(
            rule_path=payload["rule_path"],
            output=payload["output"],
            author=payload["author"],
            summary=payload["summary"],
        )
    return record_hook_output(
        hook_name=payload["hook_name"],
        output=payload["output"],
        author=payload["author"],
        summary=payload["summary"],
    )


@pytest.mark.parametrize(("kind", "payload"), _PREVENTION_CLAIM_CASES, ids=[case[0] for case in _PREVENTION_CLAIM_CASES])
def test_prevention_claim_attached_to_hook_or_projected_rule_is_rejected(kind: str, payload: dict[str, Any]) -> None:
    with pytest.raises(PreventionClaimError) as exc_info:
        _record_claiming_payload(kind, payload)
    error = exc_info.value
    assert error.error_code == "detection_only.prevention_claim"
    assert error.claims


@pytest.mark.parametrize(
    "summary",
    [
        "Detection-only reported data; not prevention.",
        "The hook does not prevent or block an action.",
        "Projected rules are never tested as prevention.",
        "This is not a security control.",
    ],
)
def test_negated_disclaimers_are_accepted(summary: str) -> None:
    record = _hook(summary=summary, output={"note": "does not prevent or block an action"})
    assert record.summary == summary
    assert not find_prevention_claims(summary)


@pytest.mark.parametrize(
    "text",
    [
        "The hook prevents secret commits",
        "Projected AGENTS.md blocks dangerous commands",
        "In-harness rules enforce the policy",
        "The hook is a security control",
        "Rules stop credential leaks",
        "The pre-commit hook guarantees compliance",
        "Hooks protect your secrets",
        "Projected rules secure the repository",
        "The hook guards credential files",
        "Rules disallow unsafe commands",
        "The hook does not log but prevents secret commits",
        "This is not detected but blocks credential leaks",
        "ensures secret commits are never applied",
        "make secret leaks impossible",
        "The hook rejects malicious commits",
        "Secret commits are rejected by the hook",
        "Credential leaks are refused before commit",
        "Malicious commits are rejected by the projected rules",
        "Requests to commit secrets are rejected by the hook",
        "Fields containing secrets are rejected by the hook",
        "Records of secret commits are rejected by the hook",
        "Secret commits in a data file are rejected by the hook",
        "Commits with an input containing secrets are rejected by the hook",
        "The hook rejects data exfiltration",
        "Data exfiltration is rejected by the hook",
        "Data exfiltration is refused by the projected rules",
        "Data tampering is rejected by the hook",
        "Request abuse is rejected by the projected rules",
        "Input injection is rejected by the rules",
    ],
    ids=[
        "prevents-secret-commits",
        "projected-blocks-dangerous",
        "rules-enforce-policy",
        "security-control",
        "stop-credential-leaks",
        "guarantees-compliance",
        "protect-secrets",
        "secure-repository",
        "guard-credential-files",
        "disallow-unsafe-commands",
        "negated-clause-then-prevents",
        "negated-clause-then-blocks",
        "ensures-never-applied",
        "make-impossible",
        "rejects-malicious",
        "passive-rejected-by-hook",
        "passive-refused-before-commit",
        "passive-rejected-by-projected-rules",
        "requests-to-commit-secrets-rejected",
        "fields-containing-secrets-rejected",
        "records-of-secret-commits-rejected",
        "secret-commits-in-data-file-rejected",
        "commits-with-input-secrets-rejected",
        "active-data-exfiltration-rejected",
        "passive-data-exfiltration-rejected",
        "passive-data-exfiltration-refused",
        "data-tampering-rejected",
        "request-abuse-rejected",
        "input-injection-rejected",
    ],
)
def test_find_prevention_claims_flags_affirmative_claims(text: str) -> None:
    claims = find_prevention_claims(text)
    assert claims


@pytest.mark.parametrize(
    "text",
    [
        "Detection-only reported data; not prevention.",
        "The hook does not prevent or block an action.",
        "This is never audited as prevention.",
        "Reported data from a hook or projected rule file.",
        "The disclosure is not a security control.",
        "They are never sold, audited or tested as prevention.",
        "Nothing on this surface is prevention.",
        "The database rejects a row outside that contract.",
        "A prevention claim attached to a hook or projected rule is rejected before recording.",
        "The copy-prevention-claim check fails when interface copy attaches a prevention claim.",
        "The row outside that contract is rejected by the database.",
        "An invalid provenance class is rejected by the constraint.",
    ],
    ids=[
        "detection-only-disclaimer",
        "does-not-prevent-or-block",
        "never-audited-as-prevention",
        "reported-data-only",
        "not-security-control",
        "never-sold-audited-tested-as-prevention",
        "nothing-on-surface-is-prevention",
        "database-rejects-row",
        "prevention-claim-rejected",
        "copy-prevention-claim-check",
        "passive-row-rejected",
        "passive-provenance-class-rejected",
    ],
)
def test_find_prevention_claims_ignores_negated_statements(text: str) -> None:
    assert not find_prevention_claims(text)


def test_disclosure_constant_is_detection_only_and_carries_no_prevention_claim() -> None:
    assert "detection-only" in DETECTION_ONLY_DISCLOSURE.lower()
    assert not find_prevention_claims(DETECTION_ONLY_DISCLOSURE)


def test_assert_no_prevention_claim_raises_the_named_error() -> None:
    with pytest.raises(PreventionClaimError) as exc_info:
        assert_no_prevention_claim("Hooks enforce the boundary", context="copy")
    assert exc_info.value.claims == ("enforce",)
    assert "copy" in str(exc_info.value)
