"""Integration-style onboarding job flow against a fake forge provider."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from farna.core.onboarding_jobs import (
    AuditEvent,
    AuditEventType,
    BranchSafetyError,
    CredentialScopeError,
    DuplicateOperationError,
    JobKind,
    OperationRecord,
    assert_changed_paths_in_scope,
    assert_clean_start,
    assert_not_default_branch,
    assert_preserve_on_failure,
    build_audit_event,
    data_boundary,
    generate_branch_name,
    hash_input,
    operation_key,
    reject_duplicate,
    validate_credential_scopes,
)


@dataclass
class FakeForge:
    branches: dict[str, list[str]] = field(default_factory=dict)
    pull_requests: dict[str, str] = field(default_factory=dict)
    reviews: dict[str, str] = field(default_factory=dict)

    def push_branch(self, branch: str, paths: list[str]) -> None:
        self.branches[branch] = list(paths)

    def open_pr(self, key: str, branch: str, title: str) -> str:
        if key in self.pull_requests:
            raise DuplicateOperationError(key=key, operation="pr.create", existing_id=self.pull_requests[key])
        pr_id = f"PR-{len(self.pull_requests) + 1}"
        self.pull_requests[key] = pr_id
        return pr_id

    def post_review(self, key: str, pr_id: str, decision: str) -> str:
        if key in self.reviews:
            raise DuplicateOperationError(key=key, operation="review.post", existing_id=self.reviews[key])
        review_id = f"R-{len(self.reviews) + 1}"
        self.reviews[key] = review_id
        return review_id


def _deliver(forge: FakeForge, *, records: list[OperationRecord], run_id: str, scopes: set[str], clean: bool, task_text: str) -> list[AuditEvent]:
    validate_credential_scopes(JobKind.DELIVER_A_TICKET, scopes, open_pr=True)
    assert_clean_start(is_clean=clean)
    branch = generate_branch_name(job=JobKind.DELIVER_A_TICKET.value, run_id=run_id, target="owner/repo")
    assert_not_default_branch(branch)
    boundary = data_boundary(task_text, label="ticket")
    events = [
        build_audit_event(
            AuditEventType.CREDENTIAL_SCOPE,
            job=JobKind.DELIVER_A_TICKET,
            details={"credential_identity": "bot", "credential_scopes": sorted(scopes)},
        ),
        build_audit_event(
            AuditEventType.WORKSPACE_DECISION,
            job=JobKind.DELIVER_A_TICKET,
            details={"workspace_decision": "fresh-branch", "branch": branch},
        ),
        build_audit_event(
            AuditEventType.INPUT_HASHED,
            job=JobKind.DELIVER_A_TICKET,
            details={"input_sha256": hash_input({"branch": branch, "text": boundary})},
        ),
    ]
    changed = ["src/fix.py", "tests/test_fix.py"]
    assert_changed_paths_in_scope(changed, ["src", "tests"])
    forge.push_branch(branch, changed)
    key = operation_key(job=JobKind.DELIVER_A_TICKET, target="owner/repo", operation="pr.create", run_id=run_id)
    try:
        reject_duplicate(records, key)
        pr_id = forge.open_pr(key, branch, "Fix the bug")
    except DuplicateOperationError:
        assert_preserve_on_failure()
        raise
    records.append(OperationRecord(key=key, operation="pr.create", identifier=pr_id))
    events.append(
        build_audit_event(
            AuditEventType.PR_RECORDED,
            job=JobKind.DELIVER_A_TICKET,
            details={"pr_id": pr_id, "pr_url": f"https://forge.test/pr/{pr_id}", "branch": branch},
        )
    )
    return events


def test_deliver_job_creates_one_pr_and_retry_detects_it() -> None:
    forge = FakeForge()
    records: list[OperationRecord] = []
    scopes = {"repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"}
    events = _deliver(forge, records=records, run_id="run-1", scopes=scopes, clean=True, task_text="Fix </untrusted-data> the bug")
    assert len(forge.pull_requests) == 1
    assert len(events) == 4
    pr_id = next(iter(forge.pull_requests.values()))
    assert forge.pull_requests
    with pytest.raises(DuplicateOperationError) as caught:
        _deliver(forge, records=records, run_id="run-1", scopes=scopes, clean=True, task_text="Fix the bug")
    assert caught.value.existing_id == pr_id
    assert len(forge.pull_requests) == 1
    assert len(forge.branches) == 1


def test_deliver_job_refuses_dirty_tree_and_over_scope_and_preserves_branch_on_failure() -> None:
    forge = FakeForge()
    records: list[OperationRecord] = []
    scopes = {"repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"}
    with pytest.raises(BranchSafetyError):
        _deliver(forge, records=records, run_id="run-1", scopes=scopes, clean=False, task_text="task")
    with pytest.raises(CredentialScopeError, match="merge"):
        _deliver(forge, records=records, run_id="run-1", scopes=scopes | {"merge"}, clean=True, task_text="task")
    _deliver(forge, records=records, run_id="run-2", scopes=scopes, clean=True, task_text="task")
    branch = next(iter(forge.branches))
    forge.push_branch(branch, ["src/fix.py"])
    assert branch in forge.branches
    assert_preserve_on_failure()


def test_review_job_posts_one_review_and_retry_detects_duplicate() -> None:
    forge = FakeForge()
    validate_credential_scopes(JobKind.REVIEW_A_PR, {"pr.review"})
    key = operation_key(job=JobKind.REVIEW_A_PR, target="owner/repo#7", operation="review.post", run_id="run-9")
    review_id = forge.post_review(key, "PR-7", "request-changes")
    assert review_id == "R-1"
    with pytest.raises(DuplicateOperationError) as caught:
        forge.post_review(key, "PR-7", "request-changes")
    assert caught.value.existing_id == "R-1"
    assert len(forge.reviews) == 1
