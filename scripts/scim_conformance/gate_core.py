"""Pure logic for the python-scim conformance gate (FAR-3553).

Expected-failure markers are keyed per ticket in ``KNOWN_FAILURE_MARKERS``;
delete a ticket's markers when its fix lands so the check must pass.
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
KNOWN_TICKETS: dict[str, str] = {
    "FAR-3549": "active=false lifecycle: deactivation must stay readable, separate from DELETE",
    "FAR-3550": "attributes / excludedAttributes response projection",
    "FAR-3552": "POST /.search must answer 501 (not 404) and scimType error codes",
}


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


_REFERENCE_PATCH_TITLES = frozenset({"check_add_attribute", "check_replace_attribute"})
_REFERENCE_DISPLAY_KEY = "displayName"
_REFERENCE_ANCHOR_KEYS = frozenset({"value", "$ref"})


def _dump_model_value(value: Any) -> Any:
    """Serialise a scim2-models value to plain data when it supports model_dump."""
    dump = getattr(value, "model_dump", None)
    return dump() if callable(dump) else value


def _only_extra_reference_display(expected: Any, actual: Any) -> bool:
    """True when *actual* equals *expected* except for a reference's displayName.

    scim2-models parses an embedded reference (for example ``manager`` with
    ``value`` and ``$ref``) into a model whose server-resolved read-only
    ``displayName`` appears in the actual value but not in the sent patch
    value. RFC 7643 section 2.4 lets the server fill ``display``, and
    scim2-tester's ``fields_equality`` tolerates that on references - but only
    when the reference is the top-level value, not nested inside a resource
    object. This comparison applies the same tolerance one level deeper without
    accepting any other difference.
    """
    expected = _dump_model_value(expected)
    actual = _dump_model_value(actual)
    if isinstance(expected, list) or isinstance(actual, list):
        return isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual) and all(_only_extra_reference_display(e, a) for e, a in zip(expected, actual, strict=True))
    if isinstance(expected, Mapping) or isinstance(actual, Mapping):
        if not (isinstance(expected, Mapping) and isinstance(actual, Mapping)):
            return False
        if set(expected) - set(actual):
            return False
        extra = set(actual) - set(expected)
        if extra == {_REFERENCE_DISPLAY_KEY} and any(key in expected for key in _REFERENCE_ANCHOR_KEYS):
            return all(_only_extra_reference_display(value, actual[key]) for key, value in expected.items())
        if extra:
            return False
        return all(_only_extra_reference_display(value, actual[key]) for key, value in expected.items())
    return expected == actual


def is_reference_display_only_mismatch(title: str | None, data: Any) -> bool:
    """Whether a PATCH add/replace error is only a server-filled displayName.

    Requires the tester result's ``expected`` and ``modify_actual`` (or
    ``actual``) payloads and a mismatch confined to a reference's read-only
    ``displayName``; any other raw value difference returns False.
    """
    if title not in _REFERENCE_PATCH_TITLES or not isinstance(data, Mapping):
        return False
    expected = data.get("expected")
    actual = data.get("modify_actual")
    if actual is None:
        actual = data.get("actual")
    if expected is None or actual is None:
        return False
    return _only_extra_reference_display(expected, actual)


@dataclass(frozen=True)
class ExpectedFailureMarker:
    """A narrow, ticket-keyed expectation for a known failing check."""

    ticket: str
    titles: frozenset[str] = frozenset()
    resource_types: frozenset[str] = frozenset()
    attributes: frozenset[str] = frozenset()
    statuses: frozenset[str] = frozenset({"ERROR", "CRITICAL", "DEVIATION"})
    reason_any: tuple[str, ...] = ()
    reason_all: tuple[str, ...] = ()

    def matches(self, outcome: CheckOutcome) -> bool:
        if outcome.status not in self.statuses:
            return False
        if self.titles and outcome.title not in self.titles:
            return False
        if self.resource_types and (outcome.resource_type or "") not in self.resource_types:
            return False
        if self.attributes and (outcome.attribute or "") not in self.attributes:
            return False
        reason = outcome.reason.lower()
        if any(needle.lower() not in reason for needle in self.reason_all):
            return False
        return not self.reason_any or any(needle.lower() in reason for needle in self.reason_any)


_PROJECTION_TITLES = frozenset(
    {
        "object_query_with_attributes",
        "object_query_with_excluded_attributes",
        "object_list_with_attributes",
        "object_list_with_excluded_attributes",
    }
)
_SEARCH_TITLES = frozenset({"search_with_attributes", "search_with_excluded_attributes"})
_PATCH_TITLES = frozenset({"check_add_attribute", "check_remove_attribute", "check_replace_attribute"})
_VANISHABLE_TITLES = (
    _PROJECTION_TITLES
    | _PATCH_TITLES
    | frozenset(
        {
            "object_creation",
            "object_creation_without_required_attribute",
            "object_query",
            "object_query_without_id",
            "object_replacement",
            "object_replacement_without_required_attribute",
        }
    )
)

KNOWN_FAILURE_MARKERS: tuple[ExpectedFailureMarker, ...] = (
    ExpectedFailureMarker(
        ticket="FAR-3549",
        titles=_VANISHABLE_TITLES,
        reason_any=("not found", "is not in the response"),
    ),
    ExpectedFailureMarker(
        ticket="FAR-3549",
        titles=frozenset({"check_add_attribute", "check_replace_attribute", "object_replacement"}),
        attributes=frozenset({"active"}),
    ),
    ExpectedFailureMarker(
        ticket="FAR-3550",
        titles=_PROJECTION_TITLES | _SEARCH_TITLES,
        reason_any=(": unexpected ", ": missing "),
    ),
    ExpectedFailureMarker(
        ticket="FAR-3552",
        titles=_SEARCH_TITLES,
        reason_any=("not found", "not implemented", "not supported", "404", "501"),
    ),
    ExpectedFailureMarker(
        ticket="FAR-3552",
        titles=frozenset({"object_creation_with_invalid_syntax", "object_replacement_with_invalid_syntax"}),
        statuses=frozenset({"DEVIATION"}),
        reason_any=("invalidsyntax", "invalid syntax"),
    ),
    ExpectedFailureMarker(
        ticket="FAR-3552",
        titles=frozenset({"check_remove_required_attribute"}),
        statuses=frozenset({"DEVIATION"}),
        reason_any=("mutability",),
    ),
)


def marker_for(outcome: CheckOutcome, markers: Sequence[ExpectedFailureMarker] = KNOWN_FAILURE_MARKERS) -> str | None:
    """Return the ticket id of the first marker matching a failed outcome, else None."""
    if not outcome.failed:
        return None
    for marker in markers:
        if marker.matches(outcome):
            return marker.ticket
    return None


@dataclass
class ClassifiedSuite:
    """Classification summary for one ``scim2-tester`` run."""

    suite: str
    passed: int = 0
    skipped: int = 0
    expected_by_ticket: dict[str, int] = field(default_factory=dict)
    unexpected: list[CheckOutcome] = field(default_factory=list)
    total: int = 0

    @property
    def expected_total(self) -> int:
        return sum(self.expected_by_ticket.values())

    @property
    def ok(self) -> bool:
        return not self.unexpected

    def add_expected(self, ticket: str) -> None:
        self.expected_by_ticket[ticket] = self.expected_by_ticket.get(ticket, 0) + 1


def classify_outcomes(
    suite: str,
    outcomes: Iterable[CheckOutcome],
    markers: Sequence[ExpectedFailureMarker] = KNOWN_FAILURE_MARKERS,
) -> ClassifiedSuite:
    """Classify every outcome as pass, skip, expected (ticket-keyed) or unexpected."""
    report = ClassifiedSuite(suite=suite)
    for outcome in outcomes:
        report.total += 1
        if outcome.passed:
            report.passed += 1
            continue
        if outcome.skipped:
            report.skipped += 1
            continue
        ticket = marker_for(outcome, markers)
        if ticket is not None:
            report.add_expected(ticket)
        else:
            report.unexpected.append(outcome)
    return report


def format_suite_report(report: ClassifiedSuite) -> str:
    """Render the human-readable counts for one suite."""
    lines = [
        f"=== scim2-tester {report.suite} ===",
        (f"total={report.total} passed={report.passed} expected={report.expected_total} skipped={report.skipped} unexpected={len(report.unexpected)}"),
    ]
    if report.expected_by_ticket:
        expected = ", ".join(f"{ticket}={count}" for ticket, count in sorted(report.expected_by_ticket.items()))
        lines.append(f"expected by ticket: {expected}")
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
