"""Unit tests for provenance-labelled ticket linkage and pull-request evidence (TRK-02)."""

from __future__ import annotations

from typing import Any

from farna.core.capability_manifest.provenance import ProvenanceClass
from farna.core.ticket_to_pr.evidence import (
    METHOD_BRANCH_NAME,
    METHOD_DEDUPE_LOOKUP,
    build_dedupe_outcome_evidence,
    build_pull_request_evidence,
    build_ticket_linkage_evidence,
)


def _provenance(evidence: dict[str, Any]) -> dict[str, dict[str, Any]]:
    records = evidence["provenance"]
    return {record["field"]: record for record in records}


def test_ticket_linkage_evidence_observes_provider_fields_without_collapsing_classes() -> None:
    evidence = build_ticket_linkage_evidence(
        kind="linear",
        ticket_ref="FAR-3388",
        ticket={
            "id": "issue-uuid",
            "identifier": "FAR-3388",
            "title": "Record evidence",
            "status": "In Progress",
            "link": "https://linear.app/acme/issue/FAR-3388",
        },
        link={"comment_id": "comment-1", "body": "[Farna Control] Linked pull request: https://github.com/acme/repo/pull/7"},
    )
    assert evidence["kind"] == "linear"
    assert evidence["ticket_ref"] == "FAR-3388"
    records = _provenance(evidence)
    for field, value in {
        "ticket_identifier": "FAR-3388",
        "ticket_title": "Record evidence",
        "ticket_status": "In Progress",
        "ticket_url": "https://linear.app/acme/issue/FAR-3388",
        "link_comment_id": "comment-1",
        "link_body": "[Farna Control] Linked pull request: https://github.com/acme/repo/pull/7",
    }.items():
        assert records[field]["provenance_class"] == ProvenanceClass.OBSERVED.value
        assert records[field]["value"] == value
        assert "method" not in records[field]
        assert "author" not in records[field]
        assert "reason" not in records[field]


def test_ticket_linkage_evidence_records_unavailable_with_reason_for_missing_fields() -> None:
    evidence = build_ticket_linkage_evidence(kind="linear", ticket_ref="FAR-3388", ticket={}, link={})
    records = _provenance(evidence)
    for field in ("ticket_identifier", "ticket_title", "ticket_status", "ticket_url", "link_comment_id", "link_body"):
        record = records[field]
        assert record["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
        assert record["reason"]
        assert "value" not in record
        assert "method" not in record
        assert "author" not in record


def test_pull_request_evidence_records_derived_branch_and_observed_provider_fields() -> None:
    evidence = build_pull_request_evidence(
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        branch={"ref": "refs/heads/farna/ticket/far-3388", "object": {"sha": "a" * 40}},
        pull_request={
            "html_url": "https://github.com/acme/repo/pull/7",
            "number": 7,
            "state": "open",
            "head": {"ref": "farna/ticket/far-3388"},
            "base": {"ref": "main", "repo": {"full_name": "acme/repo"}},
        },
    )
    assert evidence["repository"] == "acme/repo"
    records = _provenance(evidence)
    branch = records["branch_name"]
    assert branch["provenance_class"] == ProvenanceClass.DERIVED.value
    assert branch["value"] == "farna/ticket/far-3388"
    assert branch["method"] == METHOD_BRANCH_NAME
    assert "author" not in branch
    assert "reason" not in branch
    assert records["branch_ref"]["provenance_class"] == ProvenanceClass.OBSERVED.value
    assert records["branch_head_sha"]["value"] == "a" * 40
    assert records["pull_request_url"]["value"] == "https://github.com/acme/repo/pull/7"
    assert records["pull_request_number"]["value"] == "7"
    assert records["pull_request_state"]["value"] == "open"
    assert records["pull_request_head_branch"]["value"] == "farna/ticket/far-3388"
    assert records["pull_request_base_branch"]["value"] == "main"
    assert records["repository"]["value"] == "acme/repo"


def test_pull_request_evidence_handles_alternative_url_number_and_missing_fields() -> None:
    evidence = build_pull_request_evidence(
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        branch={"ref": "  ", "object": "not-a-mapping"},
        pull_request={
            "url": "https://api.github.com/repos/acme/repo/pulls/8",
            "number": "8",
            "state": "   ",
            "head": "not-a-mapping",
            "base": {"ref": "", "repo": {}},
        },
    )
    records = _provenance(evidence)
    assert records["branch_ref"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["branch_head_sha"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["pull_request_url"]["value"] == "https://api.github.com/repos/acme/repo/pulls/8"
    assert records["pull_request_number"]["value"] == "8"
    assert records["pull_request_state"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["pull_request_head_branch"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["pull_request_base_branch"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["repository"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value


def test_pull_request_evidence_treats_boolean_number_as_unavailable() -> None:
    evidence = build_pull_request_evidence(
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        branch={},
        pull_request={"number": True},
    )
    records = _provenance(evidence)
    assert records["pull_request_number"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["pull_request_number"]["reason"]


def test_pull_request_evidence_treats_non_numeric_number_as_unavailable() -> None:
    evidence = build_pull_request_evidence(
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        branch={},
        pull_request={"number": 1.5},
    )
    records = _provenance(evidence)
    assert records["pull_request_number"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["pull_request_number"]["reason"]


def test_dedupe_outcome_evidence_records_derived_outcome_and_observed_delivery() -> None:
    evidence = build_dedupe_outcome_evidence(
        outcome="deduplicated",
        ticket_ref="FAR-3388",
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        delivery_id="delivery-1",
        first_run_id="run-1",
        pull_request_url="https://github.com/acme/repo/pull/7",
    )
    records = _provenance(evidence)
    outcome = records["outcome"]
    assert outcome["provenance_class"] == ProvenanceClass.DERIVED.value
    assert outcome["value"] == "deduplicated"
    assert outcome["method"] == METHOD_DEDUPE_LOOKUP
    assert records["branch_name"]["method"] == METHOD_BRANCH_NAME
    assert records["delivery_id"]["provenance_class"] == ProvenanceClass.OBSERVED.value
    assert records["delivery_id"]["value"] == "delivery-1"
    assert records["first_run_id"]["value"] == "run-1"
    assert evidence["outcome"] == "deduplicated"
    assert evidence["pull_request_url"] == "https://github.com/acme/repo/pull/7"


def test_dedupe_outcome_evidence_records_unavailable_when_delivery_has_no_first_run() -> None:
    evidence = build_dedupe_outcome_evidence(
        outcome="created",
        ticket_ref="FAR-3388",
        repository="acme/repo",
        branch_name="farna/ticket/far-3388",
        delivery_id="delivery-1",
        first_run_id=None,
        pull_request_url=None,
    )
    records = _provenance(evidence)
    assert records["first_run_id"]["provenance_class"] == ProvenanceClass.UNAVAILABLE.value
    assert records["first_run_id"]["reason"]
    assert "value" not in records["first_run_id"]
