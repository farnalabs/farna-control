"""Idempotency key and duplicate detection tests."""

from __future__ import annotations

import pytest

from farna.core.onboarding_jobs import (
    OPERATIONS,
    DuplicateOperationError,
    JobKind,
    OperationRecord,
    operation_key,
    reject_duplicate,
)


def test_operation_key_is_stable_across_job_representations() -> None:
    first = operation_key(job=JobKind.DELIVER_A_TICKET, target="repo#12", operation="pr.create", run_id="run-1")
    second = operation_key(job="deliver-a-ticket", target=" repo#12 ", operation="pr.create", run_id=" run-1 ")
    assert first == second
    assert len(first) == 64


def test_operation_key_changes_with_every_trusted_input() -> None:
    base = operation_key(job="deliver-a-ticket", target="repo", operation="pr.create", run_id="run-1")
    variants = {
        operation_key(job="find-and-fix", target="repo", operation="pr.create", run_id="run-1"),
        operation_key(job="deliver-a-ticket", target="other", operation="pr.create", run_id="run-1"),
        operation_key(job="deliver-a-ticket", target="repo", operation="branch.push", run_id="run-1"),
        operation_key(job="deliver-a-ticket", target="repo", operation="pr.create", run_id="run-2"),
    }
    assert base not in variants
    assert len(variants) == 4


def test_supports_all_named_creation_operations() -> None:
    for operation in OPERATIONS:
        key = operation_key(job="review-a-pr", target="pr#1", operation=operation, run_id="run-1")
        assert len(key) == 64


def test_operation_key_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        operation_key(job="review-a-pr", target="pr#1", operation="merge", run_id="run-1")
    with pytest.raises(ValueError, match="target and run_id"):
        operation_key(job="review-a-pr", target=" ", operation="review.post", run_id="run-1")
    with pytest.raises(ValueError, match="target and run_id"):
        operation_key(job="review-a-pr", target="pr#1", operation="review.post", run_id="")
    with pytest.raises(ValueError, match="bad-job"):
        operation_key(job="bad-job", target="pr#1", operation="review.post", run_id="run-1")


def test_reject_duplicate_passes_for_new_key_and_fails_for_existing() -> None:
    key = operation_key(job="deliver-a-ticket", target="repo", operation="pr.create", run_id="run-1")
    reject_duplicate([], key)
    records = [OperationRecord(key="different", operation="pr.create", identifier="PR-0")]
    reject_duplicate(records, key)
    records.append(OperationRecord(key=key, operation="pr.create", identifier="PR-1"))
    with pytest.raises(DuplicateOperationError) as caught:
        reject_duplicate(records, key)
    assert caught.value.key == key
    assert caught.value.operation == "pr.create"
    assert caught.value.existing_id == "PR-1"
    assert "PR-1" in str(caught.value)


def test_duplicate_error_without_identifier_is_honest() -> None:
    key = operation_key(job="review-a-pr", target="pr#1", operation="review.post", run_id="run-1")
    with pytest.raises(DuplicateOperationError) as caught:
        reject_duplicate((OperationRecord(key=key, operation="review.post"),), key)
    assert caught.value.existing_id is None
    assert "unknown" in str(caught.value)
