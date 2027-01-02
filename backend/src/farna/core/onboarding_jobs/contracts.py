"""Least-privilege credential contracts for onboarding starter jobs."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from farna.db.bundled_runner_template import BUNDLED_RUNNER_HARNESS_CAPABILITY


class CredentialScopeError(ValueError):
    """Raised when credentials exceed the selected job's allowlist."""

    def __init__(self, job: str, excess: frozenset[str]) -> None:
        self.job = job
        self.excess = excess
        super().__init__(f"onboarding credential scope exceeds {job}: {', '.join(sorted(excess))}")


class JobKind(StrEnum):
    FIND_AND_FIX = "find-and-fix"
    REVIEW_A_PR = "review-a-pr"
    DELIVER_A_TICKET = "deliver-a-ticket"


_REPOSITORY_READ: Final[str] = "repository.read"
_REVIEW_SCOPE: Final[str] = "pr.review"
_READ_AND_LOCAL_WRITE: Final[frozenset[str]] = frozenset({_REPOSITORY_READ, "contents.write", "branch.create", "commit.create"})
_PUSH_SCOPE: Final[frozenset[str]] = frozenset({"push"})
_PR_SCOPE: Final[frozenset[str]] = frozenset({"pr.create"})
_PUBLISH_PAIR: Final[frozenset[str]] = _PUSH_SCOPE | _PR_SCOPE
FORBIDDEN_DELIVERY_SCOPES: Final[frozenset[str]] = frozenset(
    {
        "merge",
        "tag.create",
        "release.create",
        "workflow.write",
        "actions.write",
        "settings.write",
        "member.write",
        "secret.read",
        "secret.write",
    }
)


def allowed_scopes_for(job: JobKind | str, *, open_pr: bool = True) -> frozenset[str]:
    """Return the complete allowlist for a job and its PR-open setting."""
    selected = JobKind(job)
    if selected is JobKind.FIND_AND_FIX:
        return _READ_AND_LOCAL_WRITE | (_PUBLISH_PAIR if open_pr else frozenset())
    if selected is JobKind.REVIEW_A_PR:
        return frozenset({_REVIEW_SCOPE})
    return _READ_AND_LOCAL_WRITE | _PUSH_SCOPE | (_PR_SCOPE if open_pr else frozenset())


_JOB_REQUIRED_CAPABILITIES: Final[dict[JobKind, frozenset[str]]] = {
    JobKind.FIND_AND_FIX: frozenset({BUNDLED_RUNNER_HARNESS_CAPABILITY}),
    JobKind.REVIEW_A_PR: frozenset({BUNDLED_RUNNER_HARNESS_CAPABILITY}),
    JobKind.DELIVER_A_TICKET: frozenset({BUNDLED_RUNNER_HARNESS_CAPABILITY}),
}

_JOB_REQUIRED_CREDENTIAL_SCOPES: Final[dict[JobKind, frozenset[str]]] = {
    JobKind.FIND_AND_FIX: frozenset({_REPOSITORY_READ}),
    JobKind.REVIEW_A_PR: frozenset({_REVIEW_SCOPE}),
    JobKind.DELIVER_A_TICKET: frozenset({_REPOSITORY_READ}),
}


def required_capabilities_for(job: JobKind | str) -> frozenset[str]:
    """Return the runner capability tokens the selected job requires."""
    return _JOB_REQUIRED_CAPABILITIES[JobKind(job)]


def required_credential_scopes_for(job: JobKind | str) -> frozenset[str]:
    """Return the credential scopes the selected job requires."""
    return _JOB_REQUIRED_CREDENTIAL_SCOPES[JobKind(job)]


def validate_credential_scopes(
    job: JobKind | str,
    granted: frozenset[str] | set[str],
    *,
    open_pr: bool = True,
) -> frozenset[str]:
    """Return an immutable validated scope set; over-scoping fails closed.

    The granted set is never narrowed. Any capability outside the selected
    job's allowlist raises :class:`CredentialScopeError`.
    """
    selected = JobKind(job)
    granted_set = frozenset(granted)
    allowed = allowed_scopes_for(selected, open_pr=open_pr)
    excess = granted_set - allowed
    if selected is JobKind.DELIVER_A_TICKET:
        excess |= granted_set & FORBIDDEN_DELIVERY_SCOPES
    if excess:
        raise CredentialScopeError(selected.value, excess)
    return granted_set
