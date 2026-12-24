from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_GATE_CORE_PATH = Path(__file__).resolve().parents[4] / "scripts" / "scim_conformance" / "gate_core.py"


def _load_gate_core() -> Any:
    spec = importlib.util.spec_from_file_location("scim_conformance_gate_core", _GATE_CORE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GATE_CORE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate_core = _load_gate_core()


def _outcome(
    title: str,
    status: str = "ERROR",
    resource_type: str | None = "User",
    attribute: str | None = None,
    reason: str = "",
) -> Any:
    return gate_core.CheckOutcome(
        title=title,
        status=status,
        resource_type=resource_type,
        attribute=attribute,
        reason=reason,
    )


@pytest.mark.parametrize(
    ("ticket", "outcome"),
    [
        (
            "FAR-3549",
            _outcome(
                "check_remove_attribute",
                attribute="externalId",
                reason="Failed to query resource after remove on 'externalId': User 42f not found",
            ),
        ),
        (
            "FAR-3549",
            _outcome(
                "object_replacement",
                attribute="active",
                reason="The GET after PUT returned another value for 'active'.",
            ),
        ),
        (
            "FAR-3549",
            _outcome(
                "object_list_with_attributes",
                resource_type="User",
                attribute=None,
                reason="GET /Resource: the User[EnterpriseUser] 1234 is not in the response",
            ),
        ),
        (
            "FAR-3550",
            _outcome(
                "object_query_with_attributes",
                attribute="externalId",
                reason="GET /Resource/{id} with attributes=externalId: unexpected userName, name",
            ),
        ),
        (
            "FAR-3550",
            _outcome(
                "object_list_with_excluded_attributes",
                attribute="emails",
                reason="GET /Resource with excludedAttributes=emails: unexpected emails",
            ),
        ),
        (
            "FAR-3552",
            _outcome(
                "search_with_attributes",
                resource_type="Group",
                attribute=None,
                reason="Not Found",
            ),
        ),
        (
            "FAR-3552",
            _outcome(
                "object_creation_with_invalid_syntax",
                status="DEVIATION",
                attribute=None,
                reason="POST /Users with invalid JSON: the server answered 400 invalidValue instead of invalidSyntax",
            ),
        ),
        (
            "FAR-3552",
            _outcome(
                "check_remove_required_attribute",
                status="DEVIATION",
                attribute="userName",
                reason="PATCH /Users/x removing userName: the server answered 400 invalidValue instead of mutability",
            ),
        ),
    ],
    ids=[
        "far-3549-vanished-after-remove",
        "far-3549-active-replacement",
        "far-3549-not-in-list-response",
        "far-3550-query-attributes",
        "far-3550-list-excluded-attributes",
        "far-3552-search-not-found",
        "far-3552-invalid-syntax-scimtype",
        "far-3552-remove-required-mutability",
    ],
)
def test_known_ticket_failure_is_expected(ticket: str, outcome: Any) -> None:
    assert gate_core.marker_for(outcome) == ticket
    report = gate_core.classify_outcomes("crudpatch", [outcome])
    assert report.ok
    assert not report.unexpected
    assert report.expected_by_ticket == {ticket: 1}


@pytest.mark.parametrize(
    "outcome",
    [
        _outcome("object_query", attribute=None, reason="Internal Server Error"),
        _outcome(
            "check_remove_attribute",
            attribute="userName",
            reason="Failed to remove attribute 'userName': Internal Server Error",
        ),
        _outcome(
            "object_creation_with_invalid_syntax",
            status="ERROR",
            attribute=None,
            reason="POST /Users with invalid JSON created the resource",
        ),
        _outcome(
            "check_remove_required_attribute",
            status="ERROR",
            attribute="userName",
            reason="the server removed the required attribute",
        ),
        _outcome("object_query", status="DEVIATION", attribute=None, reason="Unexpected new deviation"),
    ],
)
def test_unknown_failure_fails_the_gate(outcome: Any) -> None:
    assert gate_core.marker_for(outcome) is None
    report = gate_core.classify_outcomes("crudpatch", [outcome])
    assert not report.ok
    assert len(report.unexpected) == 1
    assert not report.expected_by_ticket


def test_discovery_failures_are_never_expected() -> None:
    outcome = _outcome("service_provider_config_endpoint", resource_type=None, reason="HTTP 500")
    report = gate_core.classify_outcomes("discovery", [outcome], markers=())
    assert not report.ok
    assert len(report.unexpected) == 1


def test_no_marker_matches_passing_or_skipped_results() -> None:
    passed = _outcome("check_remove_attribute", status="SUCCESS", attribute="name", reason="PATCH modify() did not remove attribute 'name'")
    skipped = _outcome("check_remove_attribute", status="SKIPPED", attribute="name", reason="PATCH modify() did not remove attribute 'name'")
    assert gate_core.marker_for(passed) is None
    assert gate_core.marker_for(skipped) is None


def test_classification_counts_pass_skip_and_expected() -> None:
    outcomes = [
        _outcome("object_creation", status="SUCCESS", attribute=None, reason="created"),
        _outcome("object_creation", status="ACCEPTABLE", attribute=None, reason="acceptable"),
        _outcome("object_creation_without_required_attribute", status="COMPLIANT", attribute=None, reason="compliant"),
        _outcome("random_url", status="SKIPPED", resource_type=None, attribute=None, reason="skipped"),
        _outcome(
            "object_query_with_attributes",
            attribute="externalId",
            reason="GET /Resource/{id} with attributes=externalId: unexpected userName, name",
        ),
        _outcome("object_query", attribute=None, reason="500 Internal Server Error"),
    ]
    report = gate_core.classify_outcomes("mixed", outcomes)
    assert report.total == 6
    assert report.passed == 3
    assert report.skipped == 1
    assert report.expected_by_ticket == {"FAR-3550": 1}
    assert len(report.unexpected) == 1
    assert not report.ok


def test_capability_helpers_exclude_only_declared_unsupported_tags() -> None:
    available = {"crud", "bulk", "sort", "etag", "change_password"}
    support = {"bulk": False, "sort": False, "etag": False, "change_password": False}
    assert gate_core.unsupported_capability_tags(support, available) == {"bulk", "sort", "etag", "change_password"}
    assert not gate_core.supported_capabilities_declared_unsupported(support)

    with_sort = {"bulk": False, "sort": True, "etag": False, "change_password": False}
    assert gate_core.unsupported_capability_tags(with_sort, available) == {"bulk", "etag", "change_password"}
    assert gate_core.supported_capabilities_declared_unsupported(with_sort) == ["sort"]


def test_capability_support_reads_supported_flags() -> None:
    config = SimpleNamespace(
        bulk=SimpleNamespace(supported=False),
        sort=SimpleNamespace(supported=False),
        etag=SimpleNamespace(supported=False),
        change_password=SimpleNamespace(supported=True),
    )
    assert gate_core.capability_support(config) == {
        "bulk": False,
        "sort": False,
        "etag": False,
        "change_password": True,
    }


def test_pacing_enforces_interval_and_window_without_real_sleeping() -> None:
    now = [0.0]
    slept: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    pacing = gate_core.Pacing(
        min_interval=1.0,
        window_seconds=60.0,
        max_in_window=3,
        clock=clock,
        sleep=sleep,
    )
    pacing.wait()
    assert not slept
    pacing.wait()
    pacing.wait()
    assert slept == pytest.approx([1.0, 1.0])
    pacing.wait()
    assert slept[2] == pytest.approx(58.15)
    assert len(slept) == 3


def test_send_with_retry_honours_retry_after_header() -> None:
    now = [0.0]
    slept: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    responses = [
        SimpleNamespace(status_code=429, headers={"retry-after": "2"}),
        SimpleNamespace(status_code=200, headers={"retry-after": None}),
    ]
    sent_methods: list[str] = []

    def send(method: str, url: str, **_kwargs: Any) -> Any:
        sent_methods.append(method)
        return responses.pop(0)

    pacing = gate_core.Pacing(min_interval=0.0, clock=clock, sleep=sleep)
    seen: list[int] = []

    def on_response(response: Any, attempt: int) -> None:
        seen.append(attempt)

    result = gate_core.send_with_retry(
        send,
        pacing,
        "GET",
        "https://example.test/scim/v2/Users",
        max_attempts=3,
        on_response=on_response,
    )
    assert result.status_code == 200
    assert sent_methods == ["GET", "GET"]
    assert seen == [1, 2]
    assert slept == pytest.approx([2.5])


def test_send_with_retry_is_bounded_and_defaults_bad_retry_after() -> None:
    now = [0.0]
    slept: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    def send(_method: str, _url: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(status_code=429, headers={"retry-after": "not-a-number"})

    pacing = gate_core.Pacing(min_interval=0.0, clock=clock, sleep=sleep)
    result = gate_core.send_with_retry(send, pacing, "GET", "https://example.test/x", max_attempts=2)
    assert result.status_code == 429
    assert len(slept) == 2
    assert slept == pytest.approx([2.5, 2.5])


def test_parse_retry_after_clamps_and_defaults() -> None:
    assert gate_core.parse_retry_after(None) == 2.0
    assert gate_core.parse_retry_after("3") == 3.0
    assert gate_core.parse_retry_after("-4") == 2.0
    assert gate_core.parse_retry_after("bogus") == 2.0
    assert gate_core.parse_retry_after("9999") == 120.0


def test_media_type_problems_flags_non_scim_responses_only() -> None:
    records = [
        gate_core.ResponseRecord("GET", "/scim/v2/Users", 200, "application/scim+json"),
        gate_core.ResponseRecord("GET", "/scim/v2/Users/1", 200, "application/scim+json; charset=utf-8"),
        gate_core.ResponseRecord("DELETE", "/scim/v2/Users/1", 204, None),
        gate_core.ResponseRecord("GET", "/scim/v2/Users", 500, "text/html"),
    ]
    problems = gate_core.media_type_problems(records)
    assert len(problems) == 1
    assert "text/html" in problems[0]


def test_validate_scim_error_response_accepts_a_valid_envelope() -> None:
    body = {
        "schemas": [gate_core.ERROR_SCHEMA_URN],
        "status": "404",
        "detail": "User missing",
        "scimType": "noTarget",
    }
    problems = gate_core.validate_scim_error_response(
        404,
        "application/scim+json; charset=utf-8",
        body,
        expected_scim_type="noTarget",
        www_authenticate="Bearer realm=scim",
        require_www_authenticate=True,
    )
    assert not problems


def test_validate_scim_error_response_reports_each_contract_breach() -> None:
    body = {"schemas": ["wrong"], "status": "500", "detail": ""}
    problems = gate_core.validate_scim_error_response(
        401,
        "text/html",
        body,
        expected_scim_type="noTarget",
        www_authenticate="Basic",
        require_www_authenticate=True,
    )
    joined = " | ".join(problems)
    assert "content-type" in joined
    assert "schemas" in joined
    assert "does not match HTTP 401" in joined
    assert "detail" in joined
    assert "scimType" in joined
    assert "WWW-Authenticate" in joined


def test_validate_list_response_accepts_and_rejects_envelopes() -> None:
    valid = {
        "schemas": [gate_core.LIST_RESPONSE_SCHEMA_URN],
        "Resources": [],
        "totalResults": 0,
    }
    assert not gate_core.validate_list_response("application/scim+json", valid)
    invalid = {"schemas": ["wrong"], "Resources": {}, "totalResults": "0"}
    problems = gate_core.validate_list_response("text/html", invalid)
    assert len(problems) == 4


_EXTENSION_URN = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"


class _Dumpable:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def model_dump(self) -> dict[str, Any]:
        return dict(self._payload)


def _reference_payload(display_name: str | None = None) -> dict[str, Any]:
    manager: dict[str, Any] = {"value": "manager-id", "$ref": "https://example.test/scim/v2/Users/manager-id"}
    if display_name is not None:
        manager["displayName"] = display_name
    return {"department": "Platform", "manager": manager}


@pytest.mark.parametrize("title", ["check_add_attribute", "check_replace_attribute"])
@pytest.mark.parametrize("actual_key", ["modify_actual", "actual"])
def test_reference_display_only_mismatch_accepts_a_server_filled_reference_display_name(title: str, actual_key: str) -> None:
    data = {
        "urn": _EXTENSION_URN,
        "expected": _Dumpable(_reference_payload()),
        actual_key: _Dumpable(_reference_payload("Manager Name")),
    }

    assert gate_core.is_reference_display_only_mismatch(title, data)


@pytest.mark.parametrize(
    ("title", "data"),
    [
        (
            "check_add_attribute",
            {"expected": _reference_payload(), "modify_actual": {**_reference_payload("Manager Name"), "department": "Other"}},
        ),
        (
            "check_add_attribute",
            {"expected": {"displayName": None}, "modify_actual": {"displayName": "Name"}},
        ),
        (
            "check_add_attribute",
            {"expected": {"manager": {"value": "a"}}, "modify_actual": {"manager": {"value": "b", "displayName": "M"}}},
        ),
        (
            "check_add_attribute",
            {"expected": _reference_payload("Old"), "modify_actual": _reference_payload("New")},
        ),
        (
            "check_add_attribute",
            {"expected": _reference_payload(), "modify_actual": {"department": "Platform"}},
        ),
        (
            "check_add_attribute",
            {"expected": _reference_payload(), "actual": [_reference_payload("Manager Name")]},
        ),
        (
            "object_query",
            {"expected": _reference_payload(), "modify_actual": _reference_payload("Manager Name")},
        ),
        ("check_add_attribute", {"expected": _reference_payload()}),
        ("check_add_attribute", None),
    ],
    ids=[
        "another-field-differs",
        "extra-display-name-outside-reference",
        "reference-value-differs",
        "nested-display-name-differs",
        "actual-missing-reference",
        "list-versus-object",
        "unrelated-title",
        "expected-without-actual",
        "no-result-data",
    ],
)
def test_reference_display_only_mismatch_rejects_any_other_difference(title: str, data: Any) -> None:
    assert not gate_core.is_reference_display_only_mismatch(title, data)
