"""Evidence check tests for detection-only hook and projected-rule outputs (FLOOR-03)."""

from __future__ import annotations

from typing import Any

import pytest

from farna.detection_only import (
    DETECTION_ONLY_DISCLOSURE,
    DETECTION_ONLY_LABEL,
    DetectionOnlyEvidenceError,
    assert_detection_only_evidence,
    check_detection_only_evidence,
    record_hook_output,
    record_projected_rule_output,
)
from farna.provenance_classes import ProvenanceClass


def _wire_record(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source_kind": "in_harness_hook",
        "source_name": "pre-commit",
        "output": {"violations": 1},
        "summary": "Hook reported one finding.",
        "author": "harness-runner",
        "provenance_class": ProvenanceClass.REPORTED,
        "detection_only": True,
        "label": DETECTION_ONLY_LABEL,
        "disclosure": DETECTION_ONLY_DISCLOSURE,
    }
    payload.update(overrides)
    return payload


def test_evidence_check_accepts_valid_hook_and_projected_rule_records() -> None:
    hook = record_hook_output(hook_name="pre-commit", output={"violations": 0}, author="harness-runner")
    rule = record_projected_rule_output(rule_path="AGENTS.md", output={"bytes": 64}, author="rule-projector")
    records = [hook, rule, _wire_record()]
    assert not check_detection_only_evidence(records)
    assert_detection_only_evidence(records)


@pytest.mark.parametrize(
    ("source_kind", "source_name"),
    [
        ("in_harness_hook", "pre-commit"),
        ("projected_rule_file", "AGENTS.md"),
    ],
    ids=["hook", "projected-rule"],
)
def test_evidence_check_accepts_both_detection_source_kinds(source_kind: str, source_name: str) -> None:
    payload = _wire_record(source_kind=source_kind, source_name=source_name)
    assert not check_detection_only_evidence([payload])


@pytest.mark.parametrize(
    "overrides",
    [
        {"summary": "The hook prevents secret commits."},
        {"output": {"message": "Projected AGENTS.md blocks dangerous commands."}},
        {"output": {"nested": [{"note": "rules enforce the boundary"}]}},
        {"source_name": "hook that is a security control"},
    ],
    ids=["summary-claim", "output-claim", "nested-claim", "source-name-claim"],
)
def test_evidence_check_rejects_a_prevention_claim_attached_to_a_record(overrides: dict[str, Any]) -> None:
    problems = check_detection_only_evidence([_wire_record(**overrides)])
    assert problems
    assert any("prevention claim" in problem for problem in problems)
    with pytest.raises(DetectionOnlyEvidenceError) as exc_info:
        assert_detection_only_evidence([_wire_record(**overrides)])
    error = exc_info.value
    assert error.error_code == "detection_only.evidence_check_failed"
    assert "prevention claim" in str(error)


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"provenance_class": "observed"}, "provenance_class must be 'reported'"),
        ({"provenance_class": "derived"}, "provenance_class must be 'reported'"),
        ({"provenance_class": "unavailable"}, "provenance_class must be 'reported'"),
        ({"detection_only": False}, "detection_only must be true"),
        ({"label": "prevention"}, "label must be 'detection-only'"),
        ({"label": "detection"}, "label must be 'detection-only'"),
        ({"author": ""}, "must name an author"),
        ({"author": "   "}, "must name an author"),
        ({"source_name": ""}, "source_name must be a non-empty string"),
        ({"source_kind": "policy_hook"}, "unknown detection source kind"),
    ],
    ids=[
        "observed",
        "derived",
        "unavailable",
        "not-detection-only",
        "prevention-label",
        "non-canonical-label",
        "empty-author",
        "blank-author",
        "empty-source-name",
        "unknown-source-kind",
    ],
)
def test_evidence_check_rejects_collapsed_provenance_labels_or_missing_author(
    overrides: dict[str, Any],
    expected_fragment: str,
) -> None:
    problems = check_detection_only_evidence([_wire_record(**overrides)])
    assert any(expected_fragment in problem for problem in problems)
    with pytest.raises(DetectionOnlyEvidenceError):
        assert_detection_only_evidence([_wire_record(**overrides)])


def test_evidence_check_rejects_missing_required_keys_and_non_records() -> None:
    missing_provenance = {key: value for key, value in _wire_record().items() if key not in {"provenance_class", "label"}}
    problems = check_detection_only_evidence([missing_provenance, "not-a-record"])
    assert any("provenance_class must be" in problem for problem in problems)
    assert any("label must be" in problem for problem in problems)
    assert any("not a detection-only record" in problem for problem in problems)


def test_evidence_check_reports_problems_for_every_record() -> None:
    records = [
        _wire_record(summary="The hook prevents secret commits."),
        _wire_record(provenance_class="observed"),
    ]
    problems = check_detection_only_evidence(records)
    assert any(problem.startswith("record[0]") for problem in problems)
    assert any(problem.startswith("record[1]") for problem in problems)


def test_evidence_check_accepts_a_negated_disclaimer() -> None:
    payload = _wire_record(summary="Detection-only reported data; not prevention.")
    assert not check_detection_only_evidence([payload])


@pytest.mark.parametrize("author", ["security-bot", "prevent-hook-runner", "guard-agent"])
def test_evidence_check_ignores_prevention_words_in_author_metadata(author: str) -> None:
    record = record_hook_output(hook_name="pre-commit", output={"violations": 0}, author=author)
    assert record.author == author
    assert not check_detection_only_evidence([record, _wire_record(author=author)])
