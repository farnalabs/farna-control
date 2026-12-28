"""Pure logic for the strict python-scim conformance gate (FAR-3553, FAR-3574).

Every ERROR, DEVIATION or CRITICAL result is an unexpected failure. There is no
expected-failure registry or marker mechanism: only the declared-unsupported
protocol capabilities are excluded (and asserted unsupported).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PASS_STATUSES: frozenset[str] = frozenset({"SUCCESS", "COMPLIANT", "ACCEPTABLE"})
SKIPPED_STATUS = "SKIPPED"
SCIM_MEDIA_TYPE = "application/scim+json"
ERROR_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:Error"
LIST_RESPONSE_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:ListResponse"


@dataclass(frozen=True)
class CheckOutcome:
    """A normalised ``scim2-tester`` CheckResult, decoupled from the package."""

    title: str
    status: str
    resource_type: str | None = None
    attribute: str | None = None
    reason: str = ""

    @property
    def identifier(self) -> str:
        parts = [self.resource_type or "", self.attribute or ""]
        while parts and not parts[-1]:
            parts.pop()
        return self.title + "".join(f"[{part}]" for part in parts)

    @property
    def passed(self) -> bool:
        return self.status in PASS_STATUSES

    @property
    def skipped(self) -> bool:
        return self.status == SKIPPED_STATUS

    @property
    def failed(self) -> bool:
        return not self.passed and not self.skipped


@dataclass
class ClassifiedSuite:
    """Classification summary for one ``scim2-tester`` run."""

    suite: str
    passed: int = 0
    skipped: int = 0
    unexpected: list[CheckOutcome] = field(default_factory=list)
    total: int = 0

    @property
    def ok(self) -> bool:
        return not self.unexpected


def classify_outcomes(
    suite: str,
    outcomes: Iterable[CheckOutcome],
) -> ClassifiedSuite:
    """Classify every outcome as pass, skip or unexpected failure."""
    report = ClassifiedSuite(suite=suite)
    for outcome in outcomes:
        report.total += 1
        if outcome.passed:
            report.passed += 1
            continue
        if outcome.skipped:
            report.skipped += 1
            continue
        report.unexpected.append(outcome)
    return report


def format_suite_report(report: ClassifiedSuite) -> str:
    """Render the human-readable counts for one suite."""
    lines = [
        f"=== scim2-tester {report.suite} ===",
        (f"total={report.total} passed={report.passed} skipped={report.skipped} unexpected={len(report.unexpected)}"),
    ]
    for outcome in report.unexpected:
        reason = outcome.reason.replace("\n", " ")[:500]
        lines.append(f"UNEXPECTED [{outcome.status}] {outcome.identifier} reason={reason}")
    return "\n".join(lines)


@dataclass
class Pacing:
    """Request pacer with an injectable clock/sleep for deterministic tests."""

    min_interval: float = 0.0
    window_seconds: float = 60.0
    max_in_window: int = 0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _last: float | None = field(default=None, init=False, repr=False)
    _times: deque[float] = field(default_factory=deque, init=False, repr=False)

    def wait(self) -> None:
        now = self.clock()
        wait_for = 0.0
        if self._last is not None:
            wait_for = max(wait_for, self._last + self.min_interval - now)
        if self.max_in_window > 0:
            while self._times and now - self._times[0] > self.window_seconds:
                self._times.popleft()
            if len(self._times) >= self.max_in_window:
                wait_for = max(wait_for, self._times[0] + self.window_seconds + 0.15 - now)
        if wait_for > 0:
            self.sleep(wait_for)
            now = self.clock()
        self._last = now
        if self.max_in_window > 0:
            self._times.append(now)


def parse_retry_after(value: str | None, *, default: float = 2.0, maximum: float = 120.0) -> float:
    """Parse a numeric Retry-After header, falling back defensively."""
    if value is None:
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    if seconds < 0:
        return default
    return min(seconds, maximum)


def send_with_retry(
    send: Callable[..., Any],
    pacer: Pacing,
    method: str,
    url: str,
    *,
    max_attempts: int = 8,
    on_response: Callable[[Any, int], None] | None = None,
    **kwargs: Any,
) -> Any:
    """Send with pacing and bounded Retry-After handling for 429 responses."""
    response: Any = None
    for attempt in range(1, max_attempts + 1):
        pacer.wait()
        response = send(method, url, **kwargs)
        if on_response is not None:
            on_response(response, attempt)
        if getattr(response, "status_code", None) != 429:
            return response
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        pacer.sleep(retry_after + 0.5)
    return response


@dataclass(frozen=True)
class ResponseRecord:
    """Observed response metadata for media-type assertions."""

    method: str
    url: str
    status: int
    content_type: str | None


def media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def is_scim_media_type(content_type: str | None) -> bool:
    return media_type(content_type) == SCIM_MEDIA_TYPE


def media_type_problems(records: Iterable[ResponseRecord]) -> list[str]:
    """Return one problem per SCIM response without ``application/scim+json``.

    204 No Content responses legitimately carry no content type and are
    excluded.
    """
    problems: list[str] = []
    for record in records:
        if record.status == 204:
            continue
        if is_scim_media_type(record.content_type):
            continue
        problems.append(f"{record.method} {record.url} -> HTTP {record.status} content-type={record.content_type!r}")
    return problems


def validate_scim_error_response(
    status_code: int,
    content_type: str | None,
    body: Any,
    *,
    expected_scim_type: str | None = None,
    www_authenticate: str | None = None,
    require_www_authenticate: bool = False,
) -> list[str]:
    """Return the ways a response fails the SCIM error-document contract."""
    problems: list[str] = []
    if not is_scim_media_type(content_type):
        problems.append(f"content-type {content_type!r} is not {SCIM_MEDIA_TYPE}")
    if not isinstance(body, Mapping):
        problems.append(f"error body is not an object: {type(body).__name__}")
        return problems
    schemas = body.get("schemas")
    schemas_ok = isinstance(schemas, Sequence) and not isinstance(schemas, (str, bytes)) and list(schemas) == [ERROR_SCHEMA_URN]
    if not schemas_ok:
        problems.append(f"schemas is {schemas!r}, expected [{ERROR_SCHEMA_URN!r}]")
    if str(body.get("status")) != str(status_code):
        problems.append(f"body status {body.get('status')!r} does not match HTTP {status_code}")
    detail = body.get("detail")
    if not isinstance(detail, str) or not detail:
        problems.append("detail is missing or empty")
    if expected_scim_type is not None and body.get("scimType") != expected_scim_type:
        problems.append(f"scimType is {body.get('scimType')!r}, expected {expected_scim_type!r}")
    if require_www_authenticate and "bearer" not in (www_authenticate or "").lower():
        problems.append(f"WWW-Authenticate {www_authenticate!r} does not advertise Bearer")
    return problems


def validate_list_response(content_type: str | None, body: Any) -> list[str]:
    """Return the ways a response fails the SCIM ListResponse envelope contract."""
    problems: list[str] = []
    if not is_scim_media_type(content_type):
        problems.append(f"content-type {content_type!r} is not {SCIM_MEDIA_TYPE}")
    if not isinstance(body, Mapping):
        problems.append(f"list body is not an object: {type(body).__name__}")
        return problems
    schemas = body.get("schemas")
    if not isinstance(schemas, Sequence) or isinstance(schemas, (str, bytes)) or list(schemas) != [LIST_RESPONSE_SCHEMA_URN]:
        problems.append(f"schemas is {schemas!r}, expected [{LIST_RESPONSE_SCHEMA_URN!r}]")
    if not isinstance(body.get("Resources"), list):
        problems.append("Resources is not a list")
    if not isinstance(body.get("totalResults"), int):
        problems.append("totalResults is not an int")
    return problems


UNSUPPORTED_CAPABILITY_TAGS: dict[str, str] = {
    "bulk": "bulk",
    "sort": "sort",
    "etag": "etag",
    "change_password": "change_password",
}


def capability_support(config: Any) -> dict[str, bool]:
    """Read supported flags for the declared-unsupported capabilities."""
    support: dict[str, bool] = {}
    for name in UNSUPPORTED_CAPABILITY_TAGS:
        capability = getattr(config, name, None)
        support[name] = bool(getattr(capability, "supported", False)) if capability is not None else False
    return support


def unsupported_capability_tags(
    support: Mapping[str, bool],
    available_tags: Iterable[str],
) -> set[str]:
    """Tag names to exclude because the server declares the capability unsupported."""
    tags = set(available_tags)
    excluded: set[str] = set()
    for capability, tag in UNSUPPORTED_CAPABILITY_TAGS.items():
        if not support.get(capability, False) and tag in tags:
            excluded.add(tag)
    return excluded


def supported_capabilities_declared_unsupported(support: Mapping[str, bool]) -> list[str]:
    """Return declared-unsupported capabilities the server claims to support."""
    return sorted(name for name in UNSUPPORTED_CAPABILITY_TAGS if support.get(name, False))
