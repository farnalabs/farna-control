"""Least-privilege credential contracts for onboarding starter jobs."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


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


_READ_AND_LOCAL_WRITE: Final[frozenset[str]] = frozenset({"repository.read", "contents.write", "branch.create", "commit.create"})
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
        return frozenset({"pr.review"})
    # Deliver a ticket may publish a branch without opening a pull request
    # (forge open_pr=false), so ``push`` is allowed even when ``open_pr`` is
    # false; ``pr.create`` remains gated on ``open_pr``.
    return _READ_AND_LOCAL_WRITE | _PUSH_SCOPE | (_PR_SCOPE if open_pr else frozenset())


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
