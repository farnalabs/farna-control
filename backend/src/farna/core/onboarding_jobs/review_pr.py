"""Review-a-PR onboarding job: read a pull request, generate findings, post once."""

from __future__ import annotations

import hashlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from farna.connectors.base import ConnectorPartialWriteError, ConnectorPermissionError
from farna.connectors.code_source import (
    CodeSourceAccessDeniedError,
    CodeSourceAdapter,
    CodeSourceCapability,
    CodeSourceError,
    CodeSourceMissingScopeError,
    CodeSourceNotFoundError,
    provider_for_connector,
    require_capability,
)
from farna.core.onboarding_jobs.audit import AuditEvent, AuditEventType, build_audit_event
from farna.core.onboarding_jobs.contracts import JobKind, validate_credential_scopes
from farna.core.onboarding_jobs.idempotency import DuplicateOperationError, OperationRecord, operation_key, reject_duplicate
from farna.core.onboarding_jobs.untrusted import data_boundary, hash_input, mask_prompt_secrets, redact_secrets

_log = logging.getLogger(__name__)

REVIEW_DECISIONS = ("approve", "request_changes", "comment")
FINDING_SEVERITIES = ("critical", "major", "minor")
OPEN_STATES = ("open", "opened", "active", "pending")
CLOSED_STATES = ("closed", "declined", "abandoned", "superseded")
MERGED_STATES = ("merged", "completed")
REVIEW_STATUS_POSTED = "posted"
REVIEW_STATUS_ALREADY_POSTED = "already_posted"
REVIEW_STATUS_GENERATED_NOT_POSTED = "generated_not_posted"
REVIEW_STATUS_PARTIALLY_POSTED = "partially_posted"
REVIEW_GENERATED_NOT_POSTED_MESSAGE = "review generated, not posted"
REVIEW_PARTIALLY_POSTED_MESSAGE = "review partially posted"
REQUIRED_SCOPE = "pr.review"
MARKER_PREFIX = "farna-onboarding-review:"
DEFAULT_MAX_FILES = 10
DEFAULT_MAX_FILE_BYTES = 20000
DEFAULT_MAX_DIFF_BYTES = 40000
_REVIEW_POST_OPERATION = "review.post"
_INVALID_FINDING_LINE_MESSAGE = "finding line must be a positive integer"
_REVIEW_FIELDS = frozenset({"decision", "summary", "findings"})
_FINDING_FIELDS = frozenset({"severity", "file", "line", "comment"})


class ReviewJobError(RuntimeError):
    """Typed refusal from the review-a-PR onboarding job."""

    error_code = "review_job_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        self.error_code = error_code or type(self).error_code
        super().__init__(message)


class ReviewTargetError(ReviewJobError):
    """The selected pull request cannot be reviewed."""

    error_code = "review_target_error"


class ReviewTargetClosedError(ReviewTargetError):
    error_code = "review_target_closed"


class ReviewTargetMergedError(ReviewTargetError):
    error_code = "review_target_merged"


class ReviewTargetAccessError(ReviewTargetError):
    error_code = "review_target_inaccessible"


class ReviewTargetRefError(ReviewTargetError):
    """The selected pull request carries no head ref to read and check."""

    error_code = "review_target_ref_missing"


class ReviewValidationError(ReviewJobError, ValueError):
    error_code = "review_validation_failed"


class ReviewInputError(ReviewValidationError):
    """The review-a-pr job input is missing or invalid."""

    error_code = "review_input_invalid"


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    severity: str
    file: str
    line: int
    comment: str

    def to_dict(self) -> dict[str, Any]:
        return {"severity": self.severity, "file": self.file, "line": self.line, "comment": self.comment}


@dataclass(frozen=True, slots=True)
class GeneratedReview:
    decision: str
    summary: str
    findings: tuple[ReviewFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "summary": self.summary,
            "findings": [finding.to_dict() for finding in self.findings],
        }


@dataclass(frozen=True, slots=True)
class ReviewContext:
    provider: str
    location: str
    number: str
    pull_request: dict[str, Any]
    diff: str
    diff_sha256: str
    files: tuple[dict[str, Any], ...]
    file_contents: tuple[dict[str, Any], ...]
    checks: tuple[dict[str, Any], ...]
    prompt_input: str
    input_sha256: str
    checks_error: str | None = None
    file_read_errors: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewJobOutcome:
    status: str
    message: str
    review: dict[str, Any]
    evidence: dict[str, Any]
    operation_key: str
    review_id: str | None
    review_url: str | None
    operation_record: OperationRecord | None
    audit_event: AuditEvent

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "review": dict(self.review),
            "evidence": dict(self.evidence),
            "operation_key": self.operation_key,
            "review_id": self.review_id,
            "review_url": self.review_url,
        }


def _normalise_decision(value: Any) -> str:
    if not isinstance(value, str):
        raise ReviewValidationError("review decision must be a string")
    decision = value.strip().lower().replace("-", "_").replace(" ", "_")
    if decision not in REVIEW_DECISIONS:
        raise ReviewValidationError(f"review decision must be one of {REVIEW_DECISIONS}, got {value!r}")
    return decision


def _parse_line(value: Any) -> int:
    if isinstance(value, bool):
        raise ReviewValidationError(_INVALID_FINDING_LINE_MESSAGE)
    if isinstance(value, int):
        line = value
    elif isinstance(value, str) and value.strip().isdigit():
        line = int(value.strip())
    else:
        raise ReviewValidationError(_INVALID_FINDING_LINE_MESSAGE)
    if line < 1:
        raise ReviewValidationError(_INVALID_FINDING_LINE_MESSAGE)
    return line


def _validate_finding(raw: Any) -> ReviewFinding:
    if not isinstance(raw, Mapping):
        raise ReviewValidationError("each review finding must be a mapping")
    extra_finding_fields = set(raw) - _FINDING_FIELDS
    if extra_finding_fields:
        raise ReviewValidationError(f"finding has unknown fields: {sorted(extra_finding_fields, key=str)}")
    severity = str(raw.get("severity", "")).strip().lower()
    if severity not in FINDING_SEVERITIES:
        raise ReviewValidationError(f"finding severity must be one of {FINDING_SEVERITIES}")
    file_path = raw.get("file")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ReviewValidationError("each finding requires a file path")
    comment = raw.get("comment")
    if not isinstance(comment, str) or not comment.strip():
        raise ReviewValidationError("each finding requires a comment")
    return ReviewFinding(
        severity=severity,
        file=file_path.strip(),
        line=_parse_line(raw.get("line")),
        comment=comment.strip(),
    )


def validate_generated_review(payload: GeneratedReview | Mapping[str, Any]) -> GeneratedReview:
    if isinstance(payload, GeneratedReview):
        return validate_generated_review(payload.to_dict())
    if not isinstance(payload, Mapping):
        raise ReviewValidationError("review payload must be a mapping")
    extra_review_fields = set(payload) - _REVIEW_FIELDS
    if extra_review_fields:
        raise ReviewValidationError(f"review payload has unknown fields: {sorted(extra_review_fields, key=str)}")
    decision = _normalise_decision(payload.get("decision"))
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ReviewValidationError("review summary must be a non-empty string")
    if "findings" not in payload:
        raise ReviewValidationError("review findings are required")
    raw_findings = payload.get("findings")
    if not isinstance(raw_findings, (list, tuple)):
        raise ReviewValidationError("review findings must be a list")
    findings = tuple(_validate_finding(raw) for raw in raw_findings)
    return GeneratedReview(decision=decision, summary=summary.strip(), findings=findings)


def review_marker(key: str) -> str:
    return f"<!-- {MARKER_PREFIX}{key} -->"


def render_review_body(review: GeneratedReview, marker: str) -> str:
    lines = [review.summary.strip(), ""]
    if review.findings:
        lines.append("Findings:")
        lines.extend(f"- [{finding.severity}] {finding.file}:{finding.line}: {finding.comment}" for finding in review.findings)
        lines.append("")
    lines.append(marker)
    return "\n".join(lines).strip()


def _target_label(location: str, number: str) -> str:
    return f"{location}#{number}"


def _target_state(pr: Mapping[str, Any], provider: str) -> None:
    state = str(pr.get("state") or "").strip().lower()
    merged = bool(pr.get("merged")) or state in MERGED_STATES
    if merged:
        raise ReviewTargetMergedError(f"{provider} pull request {pr.get('number') or ''} is already merged".strip())
    if state in CLOSED_STATES or state not in OPEN_STATES:
        raise ReviewTargetClosedError(f"{provider} pull request {pr.get('number') or ''} is not open (state={state or 'unknown'})")


async def _pull_request_metadata(adapter: CodeSourceAdapter, number: str, repository: str | None, owner: str | None) -> dict[str, Any]:
    try:
        return await adapter.get_pull_request(number, repository=repository, owner=owner)
    except (CodeSourceNotFoundError, CodeSourceAccessDeniedError, CodeSourceMissingScopeError) as exc:
        raise ReviewTargetAccessError(f"{adapter.provider.value} pull request is not accessible (private or missing): {exc}") from exc


def _bounded_text(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "\n...[truncated]"


def _prompt_sections(
    pull_request: Mapping[str, Any],
    diff: str,
    files: Sequence[Mapping[str, Any]],
    file_contents: Sequence[Mapping[str, Any]],
    checks: Sequence[Mapping[str, Any]],
    *,
    max_diff_bytes: int,
) -> str:
    bounded_diff = _bounded_text(mask_prompt_secrets(diff), max_diff_bytes)
    bounded_files = _bounded_text(mask_prompt_secrets(str([dict(item) for item in files])), max_diff_bytes)
    return "\n\n".join(
        (
            "Pull request metadata:\n" + data_boundary(mask_prompt_secrets(str(dict(pull_request))), label="pull_request"),
            "Diff:\n" + data_boundary(bounded_diff, label="diff"),
            "Changed files:\n" + data_boundary(bounded_files, label="files"),
            "Relevant file contents:\n" + data_boundary(mask_prompt_secrets(str([dict(item) for item in file_contents])), label="file_contents"),
            "Available checks:\n" + data_boundary(mask_prompt_secrets(str([dict(item) for item in checks])), label="checks"),
        )
    )


async def _collect_file_contents(
    adapter: CodeSourceAdapter,
    files: tuple[dict[str, Any], ...],
    *,
    ref: str,
    provider: str,
    repository: str | None,
    owner: str | None,
    max_files: int,
    max_file_bytes: int,
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, str], ...]]:
    file_contents: list[dict[str, Any]] = []
    file_read_errors: list[dict[str, str]] = []
    for item in files[:max_files]:
        path = item.get("path")
        if not isinstance(path, str) or not path:
            continue
        if str(item.get("status") or "").lower() in {"deleted", "removed", "delete"}:
            continue
        try:
            content = await adapter.read_file(path, ref=ref, repository=repository, owner=owner)
        except CodeSourceNotFoundError:
            _log.info("review_pr.file_unavailable", extra={"provider": provider, "path": redact_secrets(path)})
            continue
        except (CodeSourceError, ConnectorPermissionError) as exc:
            error_code = str(getattr(exc, "error_code", "") or type(exc).__name__)
            file_read_errors.append({"path": path, "error_code": error_code})
            _log.warning(
                "review_pr.file_unreadable",
                extra={"provider": provider, "file_error_code": error_code},
            )
            continue
        file_contents.append(
            {
                "path": path,
                "content": _bounded_text(mask_prompt_secrets(str(content.get("content") or "")), max_file_bytes),
            }
        )
    return tuple(file_contents), tuple(file_read_errors)


async def _collect_checks(
    adapter: CodeSourceAdapter,
    number: str,
    ref: str,
    *,
    provider: str,
    repository: str | None,
    owner: str | None,
) -> tuple[tuple[dict[str, Any], ...], str | None]:
    try:
        checks_list = await adapter.list_checks(number, ref, repository=repository, owner=owner)
    except (CodeSourceError, ConnectorPermissionError) as exc:
        checks_error = str(getattr(exc, "error_code", "") or type(exc).__name__)
        _log.warning(
            "review_pr.checks_unavailable",
            extra={"provider": provider, "checks_error_code": checks_error},
        )
        return (), checks_error
    return tuple(checks_list.items), None


async def collect_review_context(
    adapter: CodeSourceAdapter,
    number: str,
    *,
    repository: str | None = None,
    owner: str | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
) -> ReviewContext:
    provider = adapter.provider.value
    repository = repository if repository is not None else getattr(adapter, "default_repository", None)
    owner = owner if owner is not None else getattr(adapter, "default_owner", None)
    pull_request = await _pull_request_metadata(adapter, number, repository, owner)
    _target_state(pull_request, provider)
    ref = str(pull_request.get("head_sha") or pull_request.get("source_branch") or "").strip()
    if not ref:
        raise ReviewTargetRefError(f"{provider} pull request {pull_request.get('number') or number} has no head ref to review")
    diff = await adapter.get_pull_request_diff(number, repository=repository, owner=owner)
    listed_files = await adapter.list_pull_request_files(number, repository=repository, owner=owner)
    files = tuple(listed_files.items)
    file_contents, file_read_errors = await _collect_file_contents(
        adapter,
        files,
        ref=ref,
        provider=provider,
        repository=repository,
        owner=owner,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
    )
    checks, checks_error = await _collect_checks(
        adapter,
        number,
        ref,
        provider=provider,
        repository=repository,
        owner=owner,
    )
    location = f"{owner}/{repository}" if owner and repository else str(repository or "")
    prompt_input = _prompt_sections(pull_request, diff, files, file_contents, checks, max_diff_bytes=max_diff_bytes)
    input_sha256 = hash_input(
        {
            "pull_request": pull_request,
            "diff": diff,
            "files": files,
            "file_contents": file_contents,
            "checks": checks,
        }
    )
    return ReviewContext(
        provider=provider,
        location=location,
        number=str(number),
        pull_request=pull_request,
        diff=diff,
        diff_sha256=hashlib.sha256(diff.encode()).hexdigest(),
        files=files,
        file_contents=file_contents,
        checks=checks,
        prompt_input=prompt_input,
        input_sha256=input_sha256,
        checks_error=checks_error,
        file_read_errors=file_read_errors,
    )


def _extract_review_id(result: Any) -> str | None:
    if not isinstance(result, Mapping):
        return None
    for nested_key in ("note", "comment"):
        nested = result.get(nested_key)
        if isinstance(nested, Mapping) and nested.get("id") is not None:
            return str(nested["id"])
    review_id = result.get("id")
    return str(review_id) if review_id is not None else None


def _review_url(pr_url: str | None, review_id: str | None, provider: str) -> str:
    base = redact_secrets(pr_url or "")
    if not base or not review_id:
        return ""
    if provider == "github":
        return f"{base}#pullrequestreview-{review_id}"
    if provider == "gitlab" and review_id.isdigit():
        return f"{base}#note_{review_id}"
    return base


def _redact_evidence(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {str(key): _redact_evidence(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_evidence(item) for item in value]
    return value


def _evidence(
    context: ReviewContext,
    review: GeneratedReview,
    *,
    key: str,
    target: str,
    marker: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "operation_key": key,
        "target": target,
        "provider": context.provider,
        "pull_request": {
            "number": context.pull_request.get("number"),
            "title": context.pull_request.get("title"),
            "state": context.pull_request.get("state"),
            "url": context.pull_request.get("url"),
            "head_sha": context.pull_request.get("head_sha"),
        },
        "input_sha256": context.input_sha256,
        "diff_sha256": context.diff_sha256,
        "changed_files": [item.get("path") for item in context.files],
        "checks": [dict(item) for item in context.checks],
        "findings": [finding.to_dict() for finding in review.findings],
        "summary": review.summary,
        "decision": review.decision,
        "marker": marker,
    }
    if context.checks_error is not None:
        payload["checks_error"] = context.checks_error
    if context.file_read_errors:
        payload["file_read_errors"] = [dict(item) for item in context.file_read_errors]
    return cast("dict[str, Any]", _redact_evidence(payload))


def _generated_not_posted(
    context: ReviewContext,
    review: GeneratedReview,
    *,
    key: str,
    target: str,
    marker: str,
    exc: Exception,
) -> ReviewJobOutcome:
    error_code = str(getattr(exc, "error_code", "") or type(exc).__name__)
    evidence = _evidence(context, review, key=key, target=target, marker=marker)
    evidence["error_code"] = error_code
    evidence["error_message"] = redact_secrets(str(exc))
    operation_record: OperationRecord | None = None
    if isinstance(exc, ConnectorPartialWriteError):
        posted_id = redact_secrets(str(exc.posted_id)) if exc.posted_id else None
        evidence["posted_id"] = posted_id
        status = REVIEW_STATUS_PARTIALLY_POSTED
        message = f"{REVIEW_PARTIALLY_POSTED_MESSAGE}: {redact_secrets(str(exc))}"
        refusal_reason = f"review_partially_posted:{error_code}"
        if posted_id:
            operation_record = OperationRecord(key=key, operation=_REVIEW_POST_OPERATION, identifier=posted_id)
    else:
        status = REVIEW_STATUS_GENERATED_NOT_POSTED
        message = REVIEW_GENERATED_NOT_POSTED_MESSAGE
        refusal_reason = f"review_not_posted:{error_code}"
    audit_event = build_audit_event(
        AuditEventType.REFUSAL,
        job=JobKind.REVIEW_A_PR,
        details={"refusal_reason": refusal_reason},
    )
    return ReviewJobOutcome(
        status=status,
        message=message,
        review=review.to_dict(),
        evidence=evidence,
        operation_key=key,
        review_id=None,
        review_url=None,
        operation_record=operation_record,
        audit_event=audit_event,
    )


def _already_posted(
    context: ReviewContext,
    review: GeneratedReview,
    *,
    key: str,
    target: str,
    marker: str,
    review_id: str | None,
    record: OperationRecord | None,
) -> ReviewJobOutcome:
    evidence = _evidence(context, review, key=key, target=target, marker=marker)
    pr_url = str(context.pull_request.get("url") or "")
    safe_review_id = redact_secrets(str(review_id)) if review_id else None
    safe_record = record
    if record is not None and record.identifier is not None:
        safe_identifier = redact_secrets(str(record.identifier))
        if safe_identifier != record.identifier:
            safe_record = OperationRecord(key=record.key, operation=record.operation, identifier=safe_identifier)
    review_url = _review_url(pr_url, safe_review_id, context.provider)
    audit_event = build_audit_event(
        AuditEventType.REVIEW_RECORDED,
        job=JobKind.REVIEW_A_PR,
        details={"review_id": safe_review_id or "", "review_url": review_url},
    )
    return ReviewJobOutcome(
        status=REVIEW_STATUS_ALREADY_POSTED,
        message="review already posted; duplicate review not posted",
        review=review.to_dict(),
        evidence=evidence,
        operation_key=key,
        review_id=safe_review_id,
        review_url=review_url or None,
        operation_record=safe_record,
        audit_event=audit_event,
    )


async def _find_existing_review(
    adapter: CodeSourceAdapter,
    *,
    number: str,
    repository: str | None,
    owner: str | None,
    marker: str,
) -> Mapping[str, Any] | None:
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        page = await adapter.list_pull_request_reviews(number, repository=repository, owner=owner, cursor=cursor)
        for existing in page.items:
            if marker in str(existing.get("body") or ""):
                return existing
        next_cursor = page.next_cursor
        if not next_cursor or next_cursor in seen_cursors:
            return None
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def _post_review(
    adapter: CodeSourceAdapter,
    review: GeneratedReview,
    *,
    number: str,
    body: str,
    repository: str | None,
    owner: str | None,
) -> dict[str, Any]:
    return await adapter.post_pull_request_review(number, review.decision, body=body, repository=repository, owner=owner)


def _mask_review(review: GeneratedReview) -> GeneratedReview:
    return GeneratedReview(
        decision=review.decision,
        summary=mask_prompt_secrets(review.summary),
        findings=tuple(
            ReviewFinding(
                severity=finding.severity,
                file=mask_prompt_secrets(finding.file),
                line=finding.line,
                comment=mask_prompt_secrets(finding.comment),
            )
            for finding in review.findings
        ),
    )


async def execute_review_job(
    adapter: CodeSourceAdapter,
    *,
    connector_type: str,
    number: str,
    run_id: str,
    generate_review: Callable[[ReviewContext], GeneratedReview | Mapping[str, Any] | Awaitable[GeneratedReview | Mapping[str, Any]]],
    credential_scopes: Iterable[str] = (REQUIRED_SCOPE,),
    repository: str | None = None,
    owner: str | None = None,
    records: Sequence[OperationRecord] = (),
    max_files: int = DEFAULT_MAX_FILES,
) -> ReviewJobOutcome:
    scopes = validate_credential_scopes(JobKind.REVIEW_A_PR, frozenset(credential_scopes))
    if REQUIRED_SCOPE not in scopes:
        raise ReviewJobError(f"review-a-pr requires the {REQUIRED_SCOPE} credential scope", error_code="missing_credential_scope")
    provider = provider_for_connector(connector_type)
    require_capability(provider, CodeSourceCapability.POST_PULL_REQUEST_REVIEW)
    if adapter.provider is not provider:
        raise ReviewJobError(
            f"connector type {connector_type!r} does not match adapter provider {adapter.provider.value!r}",
            error_code="provider_mismatch",
        )
    context = await collect_review_context(adapter, number, repository=repository, owner=owner, max_files=max_files)
    generated = generate_review(context)
    if inspect.isawaitable(generated):
        generated = await generated
    review = _mask_review(validate_generated_review(generated))
    target = _target_label(context.location, context.number)
    key = operation_key(job=JobKind.REVIEW_A_PR, target=target, operation=_REVIEW_POST_OPERATION, run_id=run_id)
    marker = review_marker(key)
    body = render_review_body(review, marker)
    try:
        reject_duplicate(records, key)
    except DuplicateOperationError as exc:
        existing_record = next((record for record in records if record.key == key), None)
        return _already_posted(context, review, key=key, target=target, marker=marker, review_id=exc.existing_id, record=existing_record)
    try:
        existing = await _find_existing_review(adapter, number=number, repository=repository, owner=owner, marker=marker)
    except (CodeSourceError, ConnectorPermissionError) as exc:
        return _generated_not_posted(context, review, key=key, target=target, marker=marker, exc=exc)
    if existing is not None:
        existing_id = str(existing.get("id")) if existing.get("id") is not None else None
        record = OperationRecord(key=key, operation=_REVIEW_POST_OPERATION, identifier=existing_id)
        return _already_posted(context, review, key=key, target=target, marker=marker, review_id=existing_id, record=record)
    try:
        result = await _post_review(adapter, review, number=number, body=body, repository=repository, owner=owner)
    except (CodeSourceError, ConnectorPermissionError, ConnectorPartialWriteError) as exc:
        return _generated_not_posted(context, review, key=key, target=target, marker=marker, exc=exc)
    raw_review_id = _extract_review_id(result)
    review_id = redact_secrets(str(raw_review_id)) if raw_review_id else None
    record = OperationRecord(key=key, operation=_REVIEW_POST_OPERATION, identifier=review_id)
    evidence = _evidence(context, review, key=key, target=target, marker=marker)
    pr_url = str(context.pull_request.get("url") or "")
    review_url = _review_url(pr_url, review_id, context.provider)
    audit_event = build_audit_event(
        AuditEventType.REVIEW_RECORDED,
        job=JobKind.REVIEW_A_PR,
        details={"review_id": review_id or "", "review_url": review_url},
    )
    return ReviewJobOutcome(
        status=REVIEW_STATUS_POSTED,
        message="review posted",
        review=review.to_dict(),
        evidence=evidence,
        operation_key=key,
        review_id=review_id,
        review_url=review_url or None,
        operation_record=record,
        audit_event=audit_event,
    )


__all__ = [
    "CLOSED_STATES",
    "DEFAULT_MAX_DIFF_BYTES",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "FINDING_SEVERITIES",
    "MARKER_PREFIX",
    "MERGED_STATES",
    "OPEN_STATES",
    "REQUIRED_SCOPE",
    "REVIEW_DECISIONS",
    "REVIEW_GENERATED_NOT_POSTED_MESSAGE",
    "REVIEW_PARTIALLY_POSTED_MESSAGE",
    "REVIEW_STATUS_ALREADY_POSTED",
    "REVIEW_STATUS_GENERATED_NOT_POSTED",
    "REVIEW_STATUS_PARTIALLY_POSTED",
    "REVIEW_STATUS_POSTED",
    "GeneratedReview",
    "ReviewContext",
    "ReviewFinding",
    "ReviewInputError",
    "ReviewJobError",
    "ReviewJobOutcome",
    "ReviewTargetAccessError",
    "ReviewTargetClosedError",
    "ReviewTargetError",
    "ReviewTargetMergedError",
    "ReviewTargetRefError",
    "ReviewValidationError",
    "collect_review_context",
    "execute_review_job",
    "render_review_body",
    "review_marker",
    "validate_generated_review",
]
