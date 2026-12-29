"""Credential scope contract tests for each onboarding job."""

from __future__ import annotations

import pytest

from farna.core.onboarding_jobs import (
    FORBIDDEN_DELIVERY_SCOPES,
    CredentialScopeError,
    JobKind,
    allowed_scopes_for,
    validate_credential_scopes,
)


def test_find_and_fix_scopes() -> None:
    with_pr = validate_credential_scopes(
        JobKind.FIND_AND_FIX,
        {"repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"},
        open_pr=True,
    )
    assert with_pr == frozenset({"repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"})
    with pytest.raises(CredentialScopeError) as caught:
        validate_credential_scopes(JobKind.FIND_AND_FIX, {"repository.read", "push", "pr.create"}, open_pr=False)
    assert caught.value.excess == {"push", "pr.create"}
    assert caught.value.job == "find-and-fix"


def test_review_job_allows_only_review_permission() -> None:
    assert validate_credential_scopes(JobKind.REVIEW_A_PR, {"pr.review"}) == frozenset({"pr.review"})
    for forbidden in ("push", "branch.create", "contents.write", "issue.write", "merge"):
        with pytest.raises(CredentialScopeError):
            validate_credential_scopes(JobKind.REVIEW_A_PR, {"pr.review", forbidden})


def test_deliver_job_allows_writes_but_forbids_dangerous_scopes() -> None:
    allowed = {"repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"}
    assert validate_credential_scopes(JobKind.DELIVER_A_TICKET, allowed) == frozenset(allowed)
    for forbidden in FORBIDDEN_DELIVERY_SCOPES:
        with pytest.raises(CredentialScopeError) as caught:
            validate_credential_scopes(JobKind.DELIVER_A_TICKET, {"repository.read", forbidden})
        assert caught.value.excess == {forbidden}


def test_deliver_job_open_pr_false_excludes_pr_create_only() -> None:
    assert allowed_scopes_for(JobKind.DELIVER_A_TICKET, open_pr=False) == frozenset({"repository.read", "contents.write", "branch.create", "commit.create", "push"})
    assert validate_credential_scopes(JobKind.DELIVER_A_TICKET, {"repository.read", "push"}, open_pr=False) == frozenset({"repository.read", "push"})
    with pytest.raises(CredentialScopeError) as caught:
        validate_credential_scopes(JobKind.DELIVER_A_TICKET, {"repository.read", "push", "pr.create"}, open_pr=False)
    assert caught.value.excess == {"pr.create"}


def test_valid_validation_returns_frozen_set_and_unknown_job_fails() -> None:
    result = validate_credential_scopes("review-a-pr", {"pr.review"})
    assert isinstance(result, frozenset)
    assert allowed_scopes_for(JobKind.REVIEW_A_PR) == frozenset({"pr.review"})
    assert "merge" in FORBIDDEN_DELIVERY_SCOPES
    with pytest.raises(ValueError, match="not-a-job"):
        validate_credential_scopes("not-a-job", {"repository.read"})


def test_unknown_capability_is_treated_as_excess() -> None:
    with pytest.raises(CredentialScopeError) as caught:
        validate_credential_scopes(JobKind.REVIEW_A_PR, {"pr.review", "made.up"})
    assert caught.value.excess == {"made.up"}
