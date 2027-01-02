"""Tests for the Review a Pull Request onboarding job."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import pytest

from farna.connectors.base import ConnectorPartialWriteError, ConnectorPermissionError
from farna.connectors.code_source import (
    CodeSourceAccessDeniedError,
    CodeSourceCapability,
    CodeSourceError,
    CodeSourceMissingScopeError,
    CodeSourceNotFoundError,
    CodeSourceProvider,
    UnsupportedCodeSourceCapabilityError,
)
from farna.core.onboarding_jobs import CredentialScopeError, JobKind, OperationRecord, operation_key
from farna.core.onboarding_jobs.review_pr import (
    REVIEW_GENERATED_NOT_POSTED_MESSAGE,
    REVIEW_STATUS_ALREADY_POSTED,
    REVIEW_STATUS_GENERATED_NOT_POSTED,
    REVIEW_STATUS_PARTIALLY_POSTED,
    REVIEW_STATUS_POSTED,
    GeneratedReview,
    ReviewFinding,
    ReviewInputError,
    ReviewJobError,
    ReviewTargetAccessError,
    ReviewTargetClosedError,
    ReviewTargetMergedError,
    ReviewTargetRefError,
    ReviewValidationError,
    _review_url,
    collect_review_context,
    execute_review_job,
    render_review_body,
    review_marker,
    validate_generated_review,
)

VALID_REVIEW: dict[str, Any] = {
    "decision": "request_changes",
    "summary": "Found a blocking bug.",
    "findings": [
        {
            "severity": "critical",
            "file": "src/app.py",
            "line": 12,
            "comment": "Unvalidated input reaches the query.",
        }
    ],
}


@dataclass
class FakeReviewAdapter:
    provider: CodeSourceProvider = CodeSourceProvider.GITHUB
    pull_request: dict[str, Any] | Exception = field(
        default_factory=lambda: {
            "number": "7",
            "title": "Add feature",
            "state": "open",
            "merged": False,
            "head_sha": "abc1234",
            "source_branch": "feature",
            "url": "https://forge.test/owner/repo/pull/7",
        }
    )
    diff: str = "diff --git a/src/app.py b/src/app.py\n+value = input()\n"
    files: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"path": "src/app.py", "status": "modified"},
            {"path": "src/deleted.py", "status": "deleted"},
        ]
    )
    file_contents: dict[str, str] = field(default_factory=lambda: {"src/app.py": "value = input()\n"})
    checks: list[dict[str, Any]] = field(default_factory=lambda: [{"name": "unit", "status": "completed", "conclusion": "failure"}])
    reviews: list[dict[str, Any]] = field(default_factory=list)
    review_pages: dict[str | None, tuple[list[dict[str, Any]], str | None]] | None = None
    post_result: Any = field(default_factory=lambda: {"id": 77})
    post_error: Exception | None = None
    list_reviews_error: Exception | None = None
    list_checks_error: Exception | None = None
    read_error_paths: set[str] = field(default_factory=set)
    read_errors: dict[str, Exception] = field(default_factory=dict)
    default_owner: str | None = None
    default_repository: str | None = None
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def get_pull_request(self, number: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_pull_request", number, kwargs))
        if isinstance(self.pull_request, Exception):
            raise self.pull_request
        return dict(self.pull_request)

    async def get_pull_request_diff(self, number: str, **kwargs: Any) -> str:
        self.calls.append(("get_pull_request_diff", number, kwargs))
        return self.diff

    async def list_pull_request_files(self, number: str, **kwargs: Any) -> Any:
        self.calls.append(("list_pull_request_files", number, kwargs))
        return _List(self.provider, list(self.files))

    async def read_file(self, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("read_file", path, kwargs))
        if path in self.read_errors:
            raise self.read_errors[path]
        if path in self.read_error_paths:
            raise CodeSourceNotFoundError("file not found")
        return {"path": path, "content": self.file_contents.get(path, "")}

    async def list_checks(self, number: str, ref: str, **kwargs: Any) -> Any:
        self.calls.append(("list_checks", number, ref, kwargs))
        if self.list_checks_error is not None:
            raise self.list_checks_error
        return _List(self.provider, list(self.checks))

    async def list_pull_request_reviews(self, number: str, **kwargs: Any) -> Any:
        self.calls.append(("list_pull_request_reviews", number, kwargs))
        if self.list_reviews_error is not None:
            raise self.list_reviews_error
        if self.review_pages is not None:
            cursor = kwargs.get("cursor")
            items, next_cursor = self.review_pages[cursor]
            return _List(self.provider, list(items), next_cursor=next_cursor)
        return _List(self.provider, list(self.reviews))

    async def post_pull_request_review(self, number: str, decision: str, **kwargs: Any) -> Any:
        self.calls.append(("post_pull_request_review", number, decision, kwargs))
        if self.post_error is not None:
            raise self.post_error
        return self.post_result


@dataclass
class _List:
    provider: CodeSourceProvider
    items: list[dict[str, Any]]
    next_cursor: str | None = None
    limit: int = 100


def _generator(payload: dict[str, Any]) -> Any:
    async def _generate(_context: Any) -> dict[str, Any]:
        return payload

    return _generate


async def test_execute_review_job_posts_review_with_evidence_and_only_review_access() -> None:
    adapter = FakeReviewAdapter(diff=f"diff --git a/src/app.py b/src/app.py\n+token={SECRET_TOKEN}\n")
    adapter.read_error_paths.add("src/missing.py")
    adapter.files.append({"path": "src/missing.py", "status": "modified"})
    adapter.files.append({"path": None, "status": "modified"})

    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )

    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.message == "review posted"
    assert outcome.review_id == "77"
    assert outcome.review_url == "https://forge.test/owner/repo/pull/7#pullrequestreview-77"
    assert outcome.operation_record is not None
    assert outcome.operation_record.identifier == "77"
    assert outcome.evidence["diff_sha256"]
    assert outcome.evidence["checks"] == [{"name": "unit", "status": "completed", "conclusion": "failure"}]
    assert outcome.evidence["findings"][0]["file"] == "src/app.py"
    assert outcome.to_dict()["status"] == REVIEW_STATUS_POSTED
    assert outcome.audit_event.event_type.value == "review_recorded"
    assert SECRET_TOKEN not in repr(outcome.evidence)
    post_calls = [call for call in adapter.calls if call[0] == "post_pull_request_review"]
    assert len(post_calls) == 1
    assert post_calls[0][2] == "request_changes"
    posted_body = post_calls[0][3]["body"]
    assert "src/app.py:12" in posted_body
    assert review_marker(outcome.operation_key) in posted_body
    call_names = {call[0] for call in adapter.calls}
    assert "create_branch" not in call_names
    assert "push_branch" not in call_names
    assert "create_pull_request" not in call_names
    assert "get_pull_request_diff" in call_names
    assert "read_file" in call_names
    assert "list_checks" in call_names


async def test_execute_review_job_accepts_sync_generator_and_generated_review() -> None:
    adapter = FakeReviewAdapter()
    review = GeneratedReview(
        decision="approve",
        summary="Looks good.",
        findings=(ReviewFinding(severity="minor", file="src/app.py", line=1, comment="Nit."),),
    )
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-2",
        repository="repo",
        owner="owner",
        generate_review=lambda _context: review,
    )
    assert outcome.status == REVIEW_STATUS_POSTED


async def test_execute_review_job_accepts_comment_decision() -> None:
    adapter = FakeReviewAdapter()
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-3",
        repository="repo",
        owner="owner",
        generate_review=_generator({"decision": "comment", "summary": "A note.", "findings": []}),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.review["decision"] == "comment"


async def test_execute_review_job_refuses_over_scoped_and_missing_credentials() -> None:
    adapter = FakeReviewAdapter()
    with pytest.raises(CredentialScopeError, match=r"contents\.write"):
        await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-1",
            generate_review=_generator(VALID_REVIEW),
            credential_scopes={"pr.review", "contents.write"},
        )
    with pytest.raises(ReviewJobError) as caught:
        await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-1",
            generate_review=_generator(VALID_REVIEW),
            credential_scopes=set(),
        )
    assert caught.value.error_code == "missing_credential_scope"
    assert not adapter.calls


async def test_execute_review_job_refuses_forge_without_review_capability() -> None:
    adapter = FakeReviewAdapter(provider=CodeSourceProvider.AZURE_REPOS)
    with pytest.raises(UnsupportedCodeSourceCapabilityError) as caught:
        await execute_review_job(
            adapter,
            connector_type="azure_repos",
            number="7",
            run_id="run-1",
            generate_review=_generator(VALID_REVIEW),
        )
    assert caught.value.capability is CodeSourceCapability.POST_PULL_REQUEST_REVIEW
    assert caught.value.error_code == "unsupported_capability"
    assert not adapter.calls


async def test_execute_review_job_refuses_mismatched_adapter_provider() -> None:
    adapter = FakeReviewAdapter(provider=CodeSourceProvider.GITHUB)
    with pytest.raises(ReviewJobError) as caught:
        await execute_review_job(
            adapter,
            connector_type="gitlab",
            number="7",
            run_id="run-1",
            generate_review=_generator(VALID_REVIEW),
        )
    assert caught.value.error_code == "provider_mismatch"
    assert not adapter.calls


async def test_execute_review_job_refuses_closed_and_merged_pull_requests() -> None:
    adapter = FakeReviewAdapter()
    adapter.pull_request = {
        "number": "7",
        "state": "closed",
        "merged": False,
        "head_sha": "abc",
        "url": "https://forge.test/owner/repo/pull/7",
    }
    with pytest.raises(ReviewTargetClosedError):
        await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-1",
            repository="repo",
            owner="owner",
            generate_review=_generator(VALID_REVIEW),
        )
    for state, merged in (("closed", True), ("merged", False)):
        adapter.pull_request = {
            "number": "7",
            "state": state,
            "merged": merged,
            "head_sha": "abc",
            "url": "https://forge.test/owner/repo/pull/7",
        }
        with pytest.raises(ReviewTargetMergedError):
            await execute_review_job(
                adapter,
                connector_type="github",
                number="7",
                run_id="run-1",
                repository="repo",
                owner="owner",
                generate_review=_generator(VALID_REVIEW),
            )
    adapter.pull_request = {"number": "7", "state": "", "merged": False, "head_sha": "abc"}
    with pytest.raises(ReviewTargetClosedError):
        await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-1",
            repository="repo",
            owner="owner",
            generate_review=_generator(VALID_REVIEW),
        )


@pytest.mark.parametrize(
    "error",
    [
        CodeSourceNotFoundError("private"),
        CodeSourceAccessDeniedError("denied"),
        CodeSourceMissingScopeError("scope"),
    ],
)
async def test_execute_review_job_refuses_inaccessible_private_pull_request(error: Exception) -> None:
    adapter = FakeReviewAdapter(pull_request=error)
    with pytest.raises(ReviewTargetAccessError):
        await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-1",
            repository="repo",
            owner="owner",
            generate_review=_generator(VALID_REVIEW),
        )


SECRET_TOKEN = "ghp_" + "A" * 36


async def test_execute_review_job_preserves_generated_review_when_posting_fails() -> None:
    adapter = FakeReviewAdapter(post_error=CodeSourceError(f"HTTP 500 with {SECRET_TOKEN}"))
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_GENERATED_NOT_POSTED
    assert outcome.message == REVIEW_GENERATED_NOT_POSTED_MESSAGE
    assert outcome.review == VALID_REVIEW
    assert outcome.review_id is None
    assert outcome.operation_record is None
    assert outcome.evidence["findings"] == VALID_REVIEW["findings"]
    assert outcome.evidence["diff_sha256"]
    assert outcome.evidence["error_code"] == "code_source_error"
    assert SECRET_TOKEN not in outcome.evidence["error_message"]
    assert outcome.audit_event.event_type.value == "refusal"
    assert adapter.calls[-1][0] == "post_pull_request_review"


async def test_execute_review_job_preserves_generated_review_when_existing_review_check_fails() -> None:
    adapter = FakeReviewAdapter(list_reviews_error=CodeSourceError("review list failed"))
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_GENERATED_NOT_POSTED
    assert outcome.message == REVIEW_GENERATED_NOT_POSTED_MESSAGE
    assert outcome.review == VALID_REVIEW
    assert "post_pull_request_review" not in {call[0] for call in adapter.calls}


async def test_execute_review_job_reports_partial_post_without_false_state() -> None:
    adapter = FakeReviewAdapter(post_error=ConnectorPartialWriteError("approval posted; note failed", posted_id="12"))
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_PARTIALLY_POSTED
    assert outcome.message.startswith("review partially posted")
    assert outcome.message != REVIEW_GENERATED_NOT_POSTED_MESSAGE
    assert outcome.evidence["error_code"] == "partial_write"
    assert outcome.evidence["posted_id"] == "12"
    assert outcome.review == VALID_REVIEW
    assert outcome.audit_event.event_type.value == "refusal"
    assert outcome.operation_record is not None
    assert outcome.operation_record.identifier == "12"
    adapter.post_error = None
    retry = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
        records=[outcome.operation_record],
    )
    assert retry.status == REVIEW_STATUS_ALREADY_POSTED
    assert retry.review_id == "12"
    assert [call[0] for call in adapter.calls].count("post_pull_request_review") == 1


async def test_execute_review_job_partial_without_posted_id_has_no_operation_record() -> None:
    adapter = FakeReviewAdapter(post_error=ConnectorPartialWriteError("request-changes note failed"))
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_PARTIALLY_POSTED
    assert outcome.operation_record is None
    assert outcome.evidence["posted_id"] is None


async def test_execute_review_job_redacts_secrets_from_evidence() -> None:
    adapter = FakeReviewAdapter()
    adapter.pull_request = {
        "number": "7",
        "title": f"Fix {SECRET_TOKEN}",
        "state": "open",
        "merged": False,
        "head_sha": "abc",
        "url": f"https://forge.test/owner/repo/pull/7?token={SECRET_TOKEN}",
    }
    adapter.checks = [{"name": "ci", "url": f"https://checks.test/{SECRET_TOKEN}"}]
    payload = {
        "decision": "comment",
        "summary": f"Summary with {SECRET_TOKEN}",
        "findings": [{"severity": "minor", "file": "src/app.py", "line": 2, "comment": f"Echo {SECRET_TOKEN}"}],
    }
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        generate_review=_generator(payload),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert SECRET_TOKEN not in repr(outcome.evidence)
    assert outcome.evidence["target"].endswith("#7")
    assert "[REDACTED]" in str(outcome.evidence["summary"])
    assert outcome.review_url is not None
    assert SECRET_TOKEN not in outcome.review_url
    assert SECRET_TOKEN not in repr(outcome.to_dict())


async def test_execute_review_job_uses_adapter_default_location() -> None:
    adapter = FakeReviewAdapter(default_owner="owner", default_repository="repo")
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.evidence["target"] == "owner/repo#7"
    read_call = next(call for call in adapter.calls if call[0] == "get_pull_request")
    assert read_call[2]["repository"] == "repo"
    assert read_call[2]["owner"] == "owner"


async def test_execute_review_job_stops_on_repeating_review_cursor() -> None:
    adapter = FakeReviewAdapter(review_pages={None: ([], "loop"), "loop": ([], "loop")})
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    review_calls = [call for call in adapter.calls if call[0] == "list_pull_request_reviews"]
    assert len(review_calls) == 2


async def test_execute_review_job_dedupe_paginates_existing_reviews() -> None:
    adapter = FakeReviewAdapter()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="owner/repo#7", operation="review.post", run_id="run-1")
    marker = review_marker(key)
    adapter.review_pages = {
        None: ([{"id": 1, "body": "unrelated"}], "page-2"),
        "page-2": ([{"id": 2, "body": f"summary\n\n{marker}"}], None),
    }
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_ALREADY_POSTED
    assert outcome.review_id == "2"
    review_calls = [call for call in adapter.calls if call[0] == "list_pull_request_reviews"]
    assert len(review_calls) == 2
    assert "post_pull_request_review" not in {call[0] for call in adapter.calls}


async def test_execute_review_job_dedupes_existing_review_from_marker() -> None:
    adapter = FakeReviewAdapter()
    first = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    marker = review_marker(first.operation_key)
    adapter.reviews = [{"id": 5, "body": "unrelated"}, {"id": 88, "body": f"summary\n\n{marker}"}]
    second = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert second.status == REVIEW_STATUS_ALREADY_POSTED
    assert second.review_id == "88"
    assert second.operation_record is not None
    assert second.operation_record.identifier == "88"
    assert [call[0] for call in adapter.calls].count("post_pull_request_review") == 1


async def test_execute_review_job_dedupes_local_operation_record() -> None:
    adapter = FakeReviewAdapter()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="owner/repo#7", operation="review.post", run_id="run-1")
    records = [OperationRecord(key=key, operation="review.post", identifier="9")]
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
        records=records,
    )
    assert outcome.status == REVIEW_STATUS_ALREADY_POSTED
    assert outcome.review_id == "9"
    assert outcome.operation_record is records[0]
    assert "list_pull_request_reviews" not in {call[0] for call in adapter.calls}


async def test_execute_review_job_extracts_note_review_id_and_handles_missing_id() -> None:
    adapter = FakeReviewAdapter(post_result={"note": {"id": 44}})
    note_outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert note_outcome.review_id == "44"
    adapter.post_result = {"comment": {"id": 55}}
    adapter.reviews = []
    adapter.calls.clear()
    comment_outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-3",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert comment_outcome.review_id == "55"
    for post_result, expected_id in (
        ({"note": {"id": None}, "comment": {"id": 56}}, "56"),
        ({"note": None, "comment": None}, None),
    ):
        adapter.post_result = post_result
        adapter.reviews = []
        adapter.calls.clear()
        outcome = await execute_review_job(
            adapter,
            connector_type="github",
            number="7",
            run_id="run-4",
            repository="repo",
            owner="owner",
            generate_review=_generator(VALID_REVIEW),
        )
        assert outcome.review_id == expected_id
    adapter.post_result = None
    adapter.reviews = []
    adapter.calls.clear()
    missing_outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-2",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert missing_outcome.review_id is None
    assert missing_outcome.review_url is None


async def test_execute_review_job_uses_source_branch_when_head_sha_missing_and_truncates_content() -> None:
    adapter = FakeReviewAdapter()
    adapter.pull_request = {
        "number": "7",
        "title": "Add feature",
        "state": "open",
        "merged": False,
        "head_sha": None,
        "source_branch": "feature",
        "url": "https://forge.test/owner/repo/pull/7",
    }
    adapter.files = [{"path": "src/app.py", "status": "modified"}]
    adapter.file_contents = {"src/app.py": "x" * 50}
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
        max_files=10,
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    read_call = next(call for call in adapter.calls if call[0] == "read_file")
    assert read_call[2]["ref"] == "feature"
    checks_call = next(call for call in adapter.calls if call[0] == "list_checks")
    assert checks_call[2] == "feature"


def test_review_url_uses_provider_specific_fragment_only_when_valid() -> None:
    assert not _review_url(None, "1", "github")
    assert not _review_url("https://forge/pr/1", None, "github")
    assert _review_url("https://forge/pr/1", "1", "github") == "https://forge/pr/1#pullrequestreview-1"
    redacted = _review_url(f"https://forge/pr/1?token={SECRET_TOKEN}", "1", "github")
    assert SECRET_TOKEN not in redacted
    assert redacted.endswith("#pullrequestreview-1")
    assert _review_url("https://forge/pr/1", "2", "gitlab") == "https://forge/pr/1#note_2"
    assert _review_url("https://forge/pr/1", "mr-2-request-changes", "gitlab") == "https://forge/pr/1"
    assert _review_url("https://forge/pr/1", "3", "bitbucket") == "https://forge/pr/1"


async def test_execute_review_job_gitlab_review_url_uses_note_id() -> None:
    adapter = FakeReviewAdapter(provider=CodeSourceProvider.GITLAB, post_result={"id": 42, "note": {"id": 900}})
    adapter.pull_request = {
        "number": "7",
        "title": "Add feature",
        "state": "opened",
        "merged": False,
        "head_sha": "abc1234",
        "source_branch": "feature",
        "url": "https://gitlab.com/group/repo/-/merge_requests/7",
    }
    outcome = await execute_review_job(
        adapter,
        connector_type="gitlab",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="group",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.review_id == "900"
    assert outcome.review_url == "https://gitlab.com/group/repo/-/merge_requests/7#note_900"


async def test_execute_review_job_bitbucket_review_url_is_pr_url() -> None:
    adapter = FakeReviewAdapter(provider=CodeSourceProvider.BITBUCKET, post_result={"id": 77})
    adapter.pull_request = {
        "number": "7",
        "title": "Add feature",
        "state": "OPEN",
        "merged": False,
        "head_sha": "abc1234",
        "source_branch": "feature",
        "url": "https://bitbucket.org/team/repo/pull-requests/7",
    }
    outcome = await execute_review_job(
        adapter,
        connector_type="bitbucket",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="team",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.review_url == "https://bitbucket.org/team/repo/pull-requests/7"


def test_validate_generated_review_coverage() -> None:
    valid = validate_generated_review(VALID_REVIEW)
    assert valid.findings[0].line == 12
    assert validate_generated_review(valid).decision == "request_changes"
    for bad in (
        {"decision": 1, "summary": "x", "findings": []},
        {"decision": "maybe", "summary": "x", "findings": []},
        {"decision": "approve", "summary": " "},
        {"decision": "approve", "summary": "x"},
        {"decision": "approve", "summary": "x", "findings": [], "extra": True},
        {"decision": "approve", "summary": "x", "findings": "not-a-list"},
        {"decision": "approve", "summary": "x", "findings": ["not-a-mapping"]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "bad", "file": "a", "line": 1, "comment": "c"}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": "a", "line": 1, "comment": "c", "extra": True}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": " ", "line": 1, "comment": "c"}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": "a", "line": 1, "comment": " "}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": "a", "line": True, "comment": "c"}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": "a", "line": 0, "comment": "c"}]},
        {"decision": "approve", "summary": "x", "findings": [{"severity": "minor", "file": "a", "line": "nope", "comment": "c"}]},
    ):
        with pytest.raises(ReviewValidationError):
            validate_generated_review(bad)
    with pytest.raises(ReviewValidationError):
        validate_generated_review("not-a-mapping")
    parsed = validate_generated_review({"decision": "APPROVE", "summary": "ok", "findings": [{"severity": "Minor", "file": "a", "line": "3", "comment": "c"}]})
    assert parsed.decision == "approve"
    assert parsed.findings[0].line == 3
    assert parsed.findings[0].severity == "minor"


def test_render_review_body_without_findings_and_with_findings() -> None:
    review = GeneratedReview(decision="approve", summary="Looks good.", findings=())
    body = render_review_body(review, "MARKER")
    assert body == "Looks good.\n\nMARKER"
    with_findings = GeneratedReview(
        decision="request_changes",
        summary="Fix it.",
        findings=(ReviewFinding(severity="major", file="a.py", line=2, comment="Bug."),),
    )
    rendered = render_review_body(with_findings, "MARKER")
    assert "Findings:" in rendered
    assert "- [major] a.py:2: Bug." in rendered


async def test_collect_review_context_skips_deleted_and_invalid_paths_and_truncates() -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [
        {"path": "src/app.py", "status": "modified"},
        {"path": "gone.py", "status": "deleted"},
        {"path": None, "status": "modified"},
    ]
    adapter.file_contents = {"src/app.py": "y" * 60}
    adapter.diff = f"diff --git a/src/app.py b/src/app.py\n+{SECRET_TOKEN}\n"
    context = await collect_review_context(adapter, "7", repository="repo", owner="owner", max_files=10, max_file_bytes=10)
    assert context.files == tuple(adapter.files)
    assert len(context.file_contents) == 1
    assert "...[truncated]" in context.file_contents[0]["content"]
    assert "<untrusted-data" in context.prompt_input
    assert SECRET_TOKEN not in context.prompt_input
    assert context.location == "owner/repo"
    assert context.diff_sha256


async def test_collect_review_context_without_owner_uses_repository_location() -> None:
    adapter = FakeReviewAdapter(provider=CodeSourceProvider.GITLAB)
    context = await collect_review_context(adapter, "7", repository="group/repo")
    assert context.location == "group/repo"
    assert context.prompt_input


async def test_collect_review_context_bounds_the_diff_in_prompt_input() -> None:
    adapter = FakeReviewAdapter()
    adapter.diff = "x" * 80
    context = await collect_review_context(
        adapter,
        "7",
        repository="repo",
        owner="owner",
        max_diff_bytes=10,
    )
    assert context.diff == "x" * 80
    assert "[truncated]" in context.prompt_input
    assert len(context.diff_sha256) == 64
    diff_block = context.prompt_input.split('label="diff"', 1)[1].split("</untrusted-data>", 1)[0]
    assert "x" * 80 not in diff_block


async def test_collect_review_context_refuses_a_pull_request_without_a_head_ref() -> None:
    adapter = FakeReviewAdapter()
    adapter.pull_request = {
        "number": "7",
        "title": "No ref",
        "state": "open",
        "merged": False,
        "head_sha": None,
        "source_branch": None,
    }
    with pytest.raises(ReviewTargetRefError) as caught:
        await collect_review_context(adapter, "7", repository="repo", owner="owner")
    assert caught.value.error_code == "review_target_ref_missing"
    assert {call[0] for call in adapter.calls} == {"get_pull_request"}
    assert ReviewInputError("bad input").error_code == "review_input_invalid"


async def test_collect_review_context_preserves_source_identifiers_while_masking_secrets() -> None:
    adapter = FakeReviewAdapter()
    source = "def connect(api_key: str, token_budget: int = 1000):\n    return '" + SECRET_TOKEN + "'\n"
    adapter.diff = "diff --git a/src/db.py b/src/db.py\n+def connect(api_key: str, token_budget: int = 1000):\n+    return '" + SECRET_TOKEN + "'\n"
    adapter.files = [{"path": "src/db.py", "status": "modified"}]
    adapter.file_contents = {"src/db.py": source}
    context = await collect_review_context(adapter, "7", repository="repo", owner="owner")
    diff_block = context.prompt_input.split('label="diff"', 1)[1].split("</untrusted-data>", 1)[0]
    contents_block = context.prompt_input.split('label="file_contents"', 1)[1].split("</untrusted-data>", 1)[0]
    assert "def connect(api_key: str, token_budget: int = 1000):" in diff_block
    assert "def connect(api_key: str, token_budget: int = 1000):" in contents_block
    assert SECRET_TOKEN not in context.prompt_input
    assert "[REDACTED]" in diff_block
    assert "[REDACTED]" in contents_block


async def test_collect_review_context_degrades_when_checks_read_fails(caplog: pytest.LogCaptureFixture) -> None:
    adapter = FakeReviewAdapter(list_checks_error=CodeSourceMissingScopeError("checks: read permission missing"))
    with caplog.at_level(logging.WARNING, logger="farna.core.onboarding_jobs.review_pr"):
        context = await collect_review_context(adapter, "7", repository="repo", owner="owner")
    assert not context.checks
    assert context.checks_error == "missing_scope"
    assert "Available checks:" in context.prompt_input
    record = next(record for record in caplog.records if record.message == "review_pr.checks_unavailable")
    assert record.checks_error_code == "missing_scope"


async def test_execute_review_job_posts_when_checks_read_fails() -> None:
    adapter = FakeReviewAdapter(list_checks_error=ConnectorPermissionError("checks denied"))
    generated_contexts: list[Any] = []

    async def _generate(context: Any) -> dict[str, Any]:
        generated_contexts.append(context)
        return VALID_REVIEW

    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generate,
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert not outcome.evidence["checks"]
    assert outcome.evidence["checks_error"] == "ConnectorPermissionError"
    assert generated_contexts
    assert not generated_contexts[0].checks
    assert [call[0] for call in adapter.calls].count("post_pull_request_review") == 1


async def test_collect_review_context_bounds_the_changed_files_section_in_prompt_input() -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [{"path": "src/app.py", "status": "modified", "patch": "p" * 5000}]
    adapter.file_contents = {}
    context = await collect_review_context(adapter, "7", repository="repo", owner="owner", max_diff_bytes=100)
    files_block = context.prompt_input.split('label="files"', 1)[1].split("</untrusted-data>", 1)[0]
    assert "[truncated]" in files_block
    assert "p" * 5000 not in files_block
    assert context.files[0]["patch"] == "p" * 5000


async def test_collect_review_context_degrades_when_a_file_read_fails(caplog: pytest.LogCaptureFixture) -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [
        {"path": "src/app.py", "status": "modified"},
        {"path": "src/big.py", "status": "modified"},
        {"path": "src/denied.py", "status": "modified"},
    ]
    adapter.file_contents = {"src/app.py": "ok = 1\n"}
    adapter.read_errors["src/big.py"] = CodeSourceAccessDeniedError("file too large")
    adapter.read_errors["src/denied.py"] = ConnectorPermissionError("denied")
    with caplog.at_level(logging.WARNING, logger="farna.core.onboarding_jobs.review_pr"):
        context = await collect_review_context(adapter, "7", repository="repo", owner="owner")
    assert [item["path"] for item in context.file_contents] == ["src/app.py"]
    assert context.file_read_errors == (
        {"path": "src/big.py", "error_code": "no_access"},
        {"path": "src/denied.py", "error_code": "ConnectorPermissionError"},
    )
    assert "Diff:" in context.prompt_input
    records = [record for record in caplog.records if record.message == "review_pr.file_unreadable"]
    assert {record.file_error_code for record in records} == {"no_access", "ConnectorPermissionError"}


async def test_execute_review_job_posts_when_a_file_read_fails() -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [{"path": "src/app.py", "status": "modified"}]
    adapter.read_errors["src/app.py"] = CodeSourceAccessDeniedError("file too large")
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.evidence["file_read_errors"] == [{"path": "src/app.py", "error_code": "no_access"}]
    assert [call[0] for call in adapter.calls].count("post_pull_request_review") == 1


async def test_execute_review_job_masks_generated_review_content_before_persisting_and_posting() -> None:
    adapter = FakeReviewAdapter()
    payload = {
        "decision": "comment",
        "summary": f"Summary with {SECRET_TOKEN}",
        "findings": [
            {
                "severity": "minor",
                "file": "src/app.py",
                "line": 2,
                "comment": f"Prefer api_key: str here, never echo {SECRET_TOKEN}",
            },
            {
                "severity": "minor",
                "file": f"src/{SECRET_TOKEN}.py",
                "line": 3,
                "comment": "Rename this file.",
            },
        ],
    }
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(payload),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert SECRET_TOKEN not in repr(outcome.to_dict())
    assert "api_key: str" in outcome.review["findings"][0]["comment"]
    masked_path = outcome.review["findings"][1]["file"]
    assert SECRET_TOKEN not in masked_path
    assert "[REDACTED]" in masked_path
    posted_body = next(call for call in adapter.calls if call[0] == "post_pull_request_review")[3]["body"]
    assert SECRET_TOKEN not in posted_body
    assert "api_key: str" in posted_body
    assert masked_path in posted_body
    assert SECRET_TOKEN not in repr(outcome.evidence)


async def test_collect_review_context_masks_secrets_before_truncation() -> None:
    adapter = FakeReviewAdapter()
    adapter.diff = "a" * 17 + SECRET_TOKEN
    adapter.files = [{"path": "src/app.py", "status": "modified"}]
    adapter.file_contents = {"src/app.py": "x" * 10 + SECRET_TOKEN + "tail"}
    context = await collect_review_context(
        adapter,
        "7",
        repository="repo",
        owner="owner",
        max_diff_bytes=25,
        max_file_bytes=20,
    )
    diff_block = context.prompt_input.split('label="diff"', 1)[1].split("</untrusted-data>", 1)[0]
    contents_block = context.prompt_input.split('label="file_contents"', 1)[1].split("</untrusted-data>", 1)[0]
    assert "ghp_" not in diff_block
    assert "ghp_" not in contents_block


async def test_collect_review_context_masks_changed_files_before_truncation() -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [{"path": f"{SECRET_TOKEN}.py", "status": "modified"}]
    adapter.file_contents = {}
    context = await collect_review_context(adapter, "7", repository="repo", owner="owner", max_diff_bytes=25)
    files_block = context.prompt_input.split('label="files"', 1)[1].split("</untrusted-data>", 1)[0]
    assert "ghp_" not in files_block


async def test_collect_review_context_skips_missing_file_with_log(caplog: pytest.LogCaptureFixture) -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [{"path": "src/missing.py", "status": "modified"}]
    adapter.read_error_paths.add("src/missing.py")
    with caplog.at_level(logging.INFO, logger="farna.core.onboarding_jobs.review_pr"):
        context = await collect_review_context(adapter, "7", repository="repo", owner="owner")
    assert not context.file_contents
    assert not context.file_read_errors
    assert "Diff:" in context.prompt_input
    record = next(record for record in caplog.records if record.message == "review_pr.file_unavailable")
    assert record.path == "src/missing.py"


async def test_execute_review_job_redacts_secret_shaped_posted_id() -> None:
    adapter = FakeReviewAdapter(post_error=ConnectorPartialWriteError("partial review failure", posted_id=SECRET_TOKEN))
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_PARTIALLY_POSTED
    assert outcome.operation_record is not None
    assert SECRET_TOKEN not in outcome.operation_record.identifier
    assert SECRET_TOKEN not in repr(outcome.evidence)
    assert SECRET_TOKEN not in repr(outcome.to_dict())


async def test_execute_review_job_redacts_secret_shaped_review_id() -> None:
    adapter = FakeReviewAdapter(post_result={"id": SECRET_TOKEN})
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.review_id is not None
    assert SECRET_TOKEN not in outcome.review_id
    assert SECRET_TOKEN not in repr(outcome.to_dict())


async def test_execute_review_job_redacts_secret_shaped_existing_review_id() -> None:
    adapter = FakeReviewAdapter()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="owner/repo#7", operation="review.post", run_id="run-1")
    marker = review_marker(key)
    adapter.reviews = [{"id": SECRET_TOKEN, "body": f"summary\n\n{marker}"}]
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
    )
    assert outcome.status == REVIEW_STATUS_ALREADY_POSTED
    assert outcome.review_id is not None
    assert SECRET_TOKEN not in outcome.review_id
    assert outcome.operation_record is not None
    assert outcome.operation_record.identifier is not None
    assert SECRET_TOKEN not in outcome.operation_record.identifier
    assert SECRET_TOKEN not in repr(outcome.to_dict())


async def test_execute_review_job_redacts_secret_shaped_recorded_review_id() -> None:
    adapter = FakeReviewAdapter()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="owner/repo#7", operation="review.post", run_id="run-1")
    records = [OperationRecord(key=key, operation="review.post", identifier=SECRET_TOKEN)]
    outcome = await execute_review_job(
        adapter,
        connector_type="github",
        number="7",
        run_id="run-1",
        repository="repo",
        owner="owner",
        generate_review=_generator(VALID_REVIEW),
        records=records,
    )
    assert outcome.status == REVIEW_STATUS_ALREADY_POSTED
    assert outcome.operation_record is not None
    assert outcome.operation_record.identifier is not None
    assert SECRET_TOKEN not in outcome.operation_record.identifier
    assert SECRET_TOKEN not in repr(outcome.to_dict())


async def test_collect_review_context_skips_removed_and_delete_statuses() -> None:
    adapter = FakeReviewAdapter()
    adapter.files = [
        {"path": "removed.py", "status": "removed"},
        {"path": "deleted.py", "status": "Delete"},
        {"path": "kept.py", "status": "modified"},
    ]
    adapter.file_contents = {"kept.py": "content"}
    context = await collect_review_context(adapter, "7", repository="repo", owner="owner")
    read_paths = [call[1] for call in adapter.calls if call[0] == "read_file"]
    assert read_paths == ["kept.py"]
    assert [item["path"] for item in context.file_contents] == ["kept.py"]
