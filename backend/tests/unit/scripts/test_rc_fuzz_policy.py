"""Tests for the RC fuzz status policy (FAR-2800).

The policy is the only thing that decides whether an RC fuzz response is a
finding, and it is the only place the two passes differ, so every row of the
table has its own test AND the table's structure is pinned (no rule may allow a
5xx, no rule may allow a 401 with the credential, every rule carries a reason,
and no route allowance is a wildcard). A silent edit to the table fails here
rather than turning a release red (or green) for the wrong reason.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rc_fuzz_policy import (
    AUTHENTICATED,
    EXCLUDED_OPERATIONS,
    ORG_ID_ENV_VAR,
    ORG_SCOPED_OPERATIONS,
    PASS_NAMES,
    PASS_WIDE_OPERATION,
    RATE_LIMIT_SHARE_CAP_PERCENT,
    RATE_LIMITED,
    REDACTED,
    RULES,
    SHARED_RATE_LIMIT_BUDGETS,
    UNAUTHENTICATED,
    URI_TOO_LONG,
    AllowanceHit,
    Finding,
    OperationShare,
    ShareAllowance,
    Verdict,
    capped_rules,
    classify,
    credential_matches,
    exclude_args,
    expected_status_codes,
    finding_explanation,
    findings_payload,
    leaked_paths,
    main,
    matching_rule,
    minimum_share_sample,
    org_scoped_target,
    render_report,
    route_allowances,
    scrub_text,
    scrub_tree,
    share_allowance_from_payload,
    share_allowance_payload,
    share_allowance_summary,
    share_cap_findings,
    shared_budget_for,
)

# ---------------------------------------------------------------------------
# The structural invariants: the table may never weaken these
# ---------------------------------------------------------------------------

_ALL_CREDENTIAL_STATES = [(UNAUTHENTICATED, False), (AUTHENTICATED, False), (AUTHENTICATED, True)]


@pytest.mark.parametrize("status_code", [500, 501, 502, 503, 504])
@pytest.mark.parametrize(("pass_name", "credential_sent"), _ALL_CREDENTIAL_STATES)
def test_a_5xx_is_always_a_finding(pass_name: str, credential_sent: bool, status_code: int) -> None:
    assert classify(pass_name, status_code, credential_sent=credential_sent, operation="GET /api/v1/x") is Verdict.FINDING


@pytest.mark.parametrize("pass_name", PASS_NAMES)
def test_no_rule_allows_a_server_error(pass_name: str) -> None:
    rules_for_pass = [rule for rule in RULES if rule.pass_name == pass_name]
    offenders = [rule for rule in rules_for_pass if any(500 <= code < 600 for code in rule.status_codes)]
    assert rules_for_pass, f"no rules for the {pass_name} pass — the 5xx scan would be vacuous"
    assert offenders == [], "no rule may allow a 5xx"


def test_a_401_with_the_credential_is_always_a_finding() -> None:
    # The invariant this policy exists for.
    assert classify(AUTHENTICATED, 401, credential_sent=True, operation="GET /api/v1/x") is Verdict.FINDING


def test_no_rule_allows_a_401_with_the_credential() -> None:
    offenders = [rule for rule in RULES if rule.credential_sent and 401 in rule.status_codes]
    assert offenders == [], "a rule allowing 401 with the credential presented would weaken the invariant"


@pytest.mark.parametrize(("pass_name", "credential_sent"), _ALL_CREDENTIAL_STATES)
def test_403_is_a_finding_unless_a_route_allowance_names_it(pass_name: str, credential_sent: bool) -> None:
    # The fixture seeds a system admin so role denials are not noise; a 403 on any
    # ordinary route then means a fixture regression or a real authorisation
    # defect. Only the named, documented developer-mode gate may answer 403.
    assert classify(pass_name, 403, credential_sent=credential_sent, operation="GET /api/v1/admin/audit") is Verdict.FINDING
    for rule in RULES:
        if 403 in rule.status_codes:
            assert rule.operations, "a 403 allowance must name the operations it covers"
            assert "developer mode" in rule.reason


def test_the_developer_mode_gate_is_the_only_403_allowance() -> None:
    assert classify(AUTHENTICATED, 403, credential_sent=True, operation="GET /api/v1/lifecycle-maps") is Verdict.EXPECTED
    assert classify(AUTHENTICATED, 403, credential_sent=True, operation="GET /api/v1/lifecycle-maps/{lifecycle_map_id}/export") is Verdict.EXPECTED
    # A lifecycle-map operation NOT in the enumerated list is still a finding.
    assert classify(AUTHENTICATED, 403, credential_sent=True, operation="GET /api/v1/lifecycle-maps/{lifecycle_map_id}/stages") is Verdict.FINDING


def test_every_rule_carries_a_reason() -> None:
    assert RULES, "the policy table must not be empty"
    for rule in RULES:
        assert rule.reason, f"{rule} has no reason"
        assert rule.reason.strip(), f"{rule} has a blank reason"


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: f"{rule.pass_name}-{rule.credential_sent}-{rule.describe_codes()}")
def test_every_rule_names_its_status_codes_and_pass(rule: object) -> None:
    from rc_fuzz_policy import Rule

    assert isinstance(rule, Rule)
    assert rule.pass_name in PASS_NAMES
    assert rule.status_codes, "a rule with no statuses would be dead data"
    assert not (rule.pass_name == UNAUTHENTICATED and rule.credential_sent is True), "the unauthenticated pass cannot carry a credential"


def test_route_allowances_are_exact_operation_labels_never_wildcards() -> None:
    allowances = route_allowances()
    assert allowances, "the table must carry the enumerated route allowances this run needs"
    for rule in allowances:
        assert rule.operations, "a route allowance with no operations is a wildcard"
        for operation in rule.operations or ():
            assert "*" not in operation, f"{operation} is a wildcard label"
            assert operation.startswith("GET /api/"), f"{operation} is not an operation label"
            assert " " not in operation[4:], f"{operation} is not a single path template"


def test_every_expected_status_is_reachable_through_classify() -> None:
    for rule in RULES:
        operation = (rule.operations or ("GET /api/v1/probe",))[0]
        for status_code in rule.status_codes:
            assert classify(rule.pass_name, status_code, credential_sent=rule.credential_sent, operation=operation) is Verdict.EXPECTED


# ---------------------------------------------------------------------------
# The pass-wide rows, one test each
# ---------------------------------------------------------------------------


def test_unauthenticated_401_is_expected() -> None:
    assert classify(UNAUTHENTICATED, 401, credential_sent=False) is Verdict.EXPECTED


def test_unauthenticated_402_is_expected() -> None:
    assert classify(UNAUTHENTICATED, 402, credential_sent=False) is Verdict.EXPECTED


def test_unauthenticated_404_is_expected_only_on_the_enumerated_pre_auth_lookups() -> None:
    # A pre-auth lookup answers 404 for a resource that does not exist before
    # any credential is consulted; it is not an authorisation answer. It is an
    # EXACT set of operations, not a pass-wide allowance: on any other operation
    # a credential-less 404 stays a finding.
    pre_auth_lookups = (
        "GET /api/v1/auth/org-login/{slug}",
        "GET /api/v1/auth/saml/{provider_id}/metadata",
        "GET /api/v1/mcp/oauth/consent/context",
        "GET /api/v1/registry/primitives/{slug}",
        "GET /api/v1/registry/pull/{slug}",
    )
    for operation in pre_auth_lookups:
        assert classify(UNAUTHENTICATED, 404, credential_sent=False, operation=operation) is Verdict.EXPECTED
        assert classify(AUTHENTICATED, 404, credential_sent=False, operation=operation) is Verdict.EXPECTED
    assert classify(UNAUTHENTICATED, 404, credential_sent=False, operation="GET /api/v1/pipelines") is Verdict.FINDING
    assert classify(AUTHENTICATED, 404, credential_sent=False, operation="GET /api/v1/pipelines") is Verdict.FINDING


def test_unauthenticated_422_is_expected_and_the_reason_names_the_ordering_wart() -> None:
    assert classify(UNAUTHENTICATED, 422, credential_sent=False) is Verdict.EXPECTED
    rule = matching_rule(UNAUTHENTICATED, 422, credential_sent=False, operation="GET /api/v1/pipelines")
    assert rule is not None
    assert "ordering" in rule.reason.lower()


def test_unauthenticated_403_is_a_finding() -> None:
    assert classify(UNAUTHENTICATED, 403, credential_sent=False) is Verdict.FINDING


def test_unauthenticated_414_is_expected() -> None:
    # The edge refuses an oversized request line (nginx's request-line buffer)
    # before the API sees it, so a 414 is the edge's correct answer, not a defect.
    assert classify(UNAUTHENTICATED, 414, credential_sent=False) is Verdict.EXPECTED


def test_authenticated_414_is_expected_with_the_credential_presented() -> None:
    # The request is discarded at the proxy before any credential is consulted, so
    # a 414 is expected even with the seeded token presented.
    assert classify(AUTHENTICATED, 414, credential_sent=True) is Verdict.EXPECTED


def test_authenticated_414_is_expected_without_the_credential() -> None:
    assert classify(AUTHENTICATED, 414, credential_sent=False) is Verdict.EXPECTED


def test_the_414_reason_names_the_nginx_request_line_limit_and_rfc_9110() -> None:
    # The reason is what a reader sees in the report and a failure message: it must
    # name the edge cause (nginx's request-line buffer) and the standard that
    # permits the status (RFC 9110), not merely assert "expected".
    for pass_name, credential_sent in ((UNAUTHENTICATED, False), (AUTHENTICATED, True)):
        rule = matching_rule(pass_name, 414, credential_sent=credential_sent, operation="GET /api/v1/metrics/web-vitals/timeseries")
        assert rule is not None
        assert "nginx" in rule.reason.lower()
        assert "request line" in rule.reason.lower()
        assert "RFC 9110" in rule.reason
        assert "414" in rule.reason


def test_authenticated_401_without_the_credential_is_expected() -> None:
    assert classify(AUTHENTICATED, 401, credential_sent=False) is Verdict.EXPECTED


def test_authenticated_402_is_expected() -> None:
    assert classify(AUTHENTICATED, 402, credential_sent=True) is Verdict.EXPECTED


def test_authenticated_404_is_expected() -> None:
    assert classify(AUTHENTICATED, 404, credential_sent=True) is Verdict.EXPECTED


def test_authenticated_422_is_expected() -> None:
    assert classify(AUTHENTICATED, 422, credential_sent=True) is Verdict.EXPECTED


@pytest.mark.parametrize(("pass_name", "credential_sent"), _ALL_CREDENTIAL_STATES)
def test_414_uri_too_long_is_a_credential_independent_bounded_input_rejection(pass_name: str, credential_sent: bool) -> None:
    # 414 is emitted by the transport before the request reaches the application,
    # so it is expected on ANY operation in EVERY credential state - it is not a
    # route answer and no route-level bound could change it.
    for operation in ("GET /api/v1/metrics/web-vitals/timeseries", "GET /api/v1/pipelines"):
        assert classify(pass_name, URI_TOO_LONG, credential_sent=credential_sent, operation=operation) is Verdict.EXPECTED
    rule = matching_rule(pass_name, URI_TOO_LONG, credential_sent=credential_sent, operation="GET /api/v1/x")
    assert rule is not None
    assert "transport" in rule.reason.lower()
    assert "bounded input" in rule.reason.lower()
    # The allowance must not weaken the two hard invariants: a 5xx is still a
    # finding in every state, and a 401 with the credential presented still fails.
    assert classify(pass_name, 503, credential_sent=credential_sent, operation="GET /api/v1/metrics/web-vitals/timeseries") is Verdict.FINDING
    assert classify(AUTHENTICATED, 401, credential_sent=True, operation="GET /api/v1/metrics/web-vitals/timeseries") is Verdict.FINDING


@pytest.mark.parametrize("status_code", [200, 201, 204, 299])
@pytest.mark.parametrize(("pass_name", "credential_sent"), _ALL_CREDENTIAL_STATES)
def test_2xx_is_never_a_finding(pass_name: str, credential_sent: bool, status_code: int) -> None:
    assert classify(pass_name, status_code, credential_sent=credential_sent, operation="GET /api/v1/x") is Verdict.EXPECTED


@pytest.mark.parametrize("status_code", [300, 301, 304, 307, 308])
def test_a_redirect_is_a_finding_unless_a_route_allowance_names_it(status_code: int) -> None:
    assert classify(UNAUTHENTICATED, status_code, credential_sent=False, operation="GET /api/v1/pipelines") is Verdict.FINDING


@pytest.mark.parametrize("status_code", [400, 405, 409, 428])
def test_other_4xx_is_a_finding_in_the_unauthenticated_pass(status_code: int) -> None:
    assert classify(UNAUTHENTICATED, status_code, credential_sent=False, operation="GET /api/v1/pipelines") is Verdict.FINDING


@pytest.mark.parametrize("status_code", [400, 405, 409, 428])
def test_other_4xx_is_a_finding_in_the_authenticated_pass(status_code: int) -> None:
    assert classify(AUTHENTICATED, status_code, credential_sent=True, operation="GET /api/v1/pipelines") is Verdict.FINDING


# ---------------------------------------------------------------------------
# The route-specific allowances, one test each
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "operation",
    [
        "GET /api/v1/auth/oidc/{provider}/callback",
        "GET /api/v1/auth/oidc/{provider}/login",
        "GET /api/v1/auth/saml/login",
        "GET /api/v1/auth/saml/{provider_id}/login",
    ],
)
def test_the_sso_navigations_are_excluded_from_the_sweep_not_allowlisted(operation: str) -> None:
    """The four browser navigations are EXCLUDED, not given a status allowance.

    Schemathesis' transport cannot return a redirect un-followed (``--max-redirects
    0`` raises TooManyRedirects, which surfaces as a network error), so a 303
    allowance would never be consulted. The exclusion is the honest form and must
    name each navigation.
    """
    assert operation in {label for label, _reason in EXCLUDED_OPERATIONS}
    # ...and no status rule covers them at all.
    assert classify(UNAUTHENTICATED, 303, credential_sent=False, operation=operation) is Verdict.FINDING


def test_a_303_on_any_other_operation_is_a_finding() -> None:
    assert classify(UNAUTHENTICATED, 303, credential_sent=False, operation="GET /api/v1/auth/login") is Verdict.FINDING


@pytest.mark.parametrize(("pass_name", "credential_sent"), _ALL_CREDENTIAL_STATES)
def test_the_saml_metadata_route_may_report_the_feature_is_not_configured(pass_name: str, credential_sent: bool) -> None:
    # A pre-auth route: the 400 is the same with or without a credential.
    operation = "GET /api/v1/auth/saml/metadata"
    assert classify(pass_name, 400, credential_sent=credential_sent, operation=operation) is Verdict.EXPECTED
    rule = matching_rule(pass_name, 400, credential_sent=credential_sent, operation=operation)
    assert rule is not None
    assert "not input validation" in rule.reason


def test_a_400_on_any_other_route_is_a_finding() -> None:
    # The system-maps overview mutual-exclusion guard was changed to 422, so no
    # other operation is allowed a 400.
    assert classify(UNAUTHENTICATED, 400, credential_sent=False, operation="GET /api/v1/system-maps/{map_id}/overview") is Verdict.FINDING
    assert classify(AUTHENTICATED, 400, credential_sent=True, operation="GET /api/v1/system-maps/{map_id}/overview") is Verdict.FINDING


def test_route_allowances_are_consulted_before_the_pass_rows() -> None:
    rule = matching_rule(UNAUTHENTICATED, 400, credential_sent=False, operation="GET /api/v1/auth/saml/metadata")
    assert rule is not None
    assert rule.operations is not None


# ---------------------------------------------------------------------------
# The share-capped 429 allowance (FAR-2957)
# ---------------------------------------------------------------------------


def _responses(per_operation: dict[str, dict[int, int]], *, credential_sent: bool = True) -> dict[tuple[str, int, bool], int]:
    """Build the recorder's ``(operation, status, credential)`` tally from a readable shape."""
    return {(operation, status_code, credential_sent): count for operation, statuses in per_operation.items() for status_code, count in statuses.items()}


def test_429_with_the_credential_is_expected_in_the_authenticated_pass() -> None:
    # The limiter answering a sweep that outran the analytics budget is the
    # limiter WORKING, so the status is not a per-response finding...
    assert classify(AUTHENTICATED, 429, credential_sent=True, operation="GET /api/v1/analytics/query") is Verdict.EXPECTED
    rule = matching_rule(AUTHENTICATED, 429, credential_sent=True, operation="GET /api/v1/analytics/query")
    assert rule is not None
    # ...and the rule that expected it carries the cap (see the structural tests).
    assert rule.share_cap_percent == RATE_LIMIT_SHARE_CAP_PERCENT


def test_429_is_expected_without_a_credential_in_the_unauthenticated_pass() -> None:
    assert classify(UNAUTHENTICATED, 429, credential_sent=False, operation="GET /api/v1/auth/login-context") is Verdict.EXPECTED
    rule = matching_rule(UNAUTHENTICATED, 429, credential_sent=False, operation="GET /api/v1/auth/login-context")
    assert rule is not None
    assert rule.share_cap_percent == RATE_LIMIT_SHARE_CAP_PERCENT


def test_the_429_reason_says_the_limiter_is_answering_and_names_the_measured_share() -> None:
    # The reason is what a reader sees in the report: it must say what is TRUE
    # (the sweep outran the credential's budget and the limiter answered), not
    # "known noise".
    rule = matching_rule(AUTHENTICATED, 429, credential_sent=True, operation="GET /api/v1/analytics/query")
    assert rule is not None
    assert "limiter is answering correctly" in rule.reason
    assert "60 requests per organisation per 60-second window" in rule.reason
    assert "5 429s in 9563 recorded responses" in rule.reason
    assert "0.05%" in rule.reason
    assert f"{RATE_LIMIT_SHARE_CAP_PERCENT}%" in rule.reason


def test_429_without_the_credential_in_the_authenticated_pass_is_a_finding() -> None:
    # The allowance is the CREDENTIAL's budget. A credential-less 429 in the
    # authenticated pass is not covered, so the allowance cannot be widened by a
    # coverage-phase header strip.
    assert classify(AUTHENTICATED, 429, credential_sent=False, operation="GET /api/v1/analytics/query") is Verdict.FINDING


def test_no_rule_allows_429_without_a_share_cap_and_a_named_credential_state() -> None:
    offenders = [rule for rule in RULES if RATE_LIMITED in rule.status_codes and not rule.is_capped()]
    assert offenders == [], "a rule may only allow 429 with a stated share cap"
    for rule in RULES:
        if RATE_LIMITED not in rule.status_codes:
            continue
        assert rule.credential_sent is not None, "a capped rule must name whose budget the allowance covers"
        assert rule.status_codes == frozenset({RATE_LIMITED}), "the 429 allowance must not cover any other status"
        assert rule.share_cap_percent is not None
        assert 0 < rule.share_cap_percent <= 30, "the cap must stay under the 30% ceiling"


def test_the_cap_is_pinned_and_has_headroom_over_the_measurement() -> None:
    # 5 of 9563 recorded responses (0.05%) on v0.3.334-rc1; 5% is ~95x that, and
    # deliberately far below the 30% ceiling. Pinned so widening it is a
    # reviewed change with a fresh measurement behind it.
    assert RATE_LIMIT_SHARE_CAP_PERCENT == 5


def test_the_minimum_operation_sample_is_derived_from_the_cap() -> None:
    # ceil(100 / cap): the smallest denominator in which ONE match reaches the
    # cap. Derived, so there is no second number to keep in sync.
    assert minimum_share_sample(5) == 20
    assert minimum_share_sample(4) == 25
    assert minimum_share_sample(30) == 4
    for invalid in (0, -5, 101):
        with pytest.raises(ValueError, match="between 1 and 100"):
            minimum_share_sample(invalid)


def test_a_429_share_below_the_cap_produces_no_finding() -> None:
    shares = share_allowance_summary(AUTHENTICATED, _responses({"GET /api/v1/analytics/query": {200: 75, 429: 5, 422: 20}}))

    assert not share_cap_findings(shares)


def test_a_429_share_above_the_cap_is_a_finding_that_names_the_cap() -> None:
    # 12% of 100 recorded responses - far above the 5% cap. The throttled
    # responses sit one each on thinly-fuzzed operations (8 responses apiece), so
    # no single operation is judged: this finding is the PASS-WIDE share alone.
    per_operation = {f"GET /api/v1/thin/{index}": {200: 7, 429: 1} for index in range(12)}
    per_operation["GET /api/v1/steady"] = {200: 4}
    shares = share_allowance_summary(AUTHENTICATED, _responses(per_operation))

    findings = share_cap_findings(shares)

    assert len(findings) == 1
    described = findings[0].describe()
    assert findings[0].operation == PASS_WIDE_OPERATION
    assert findings[0].status_code == 429
    assert "12 of 100 recorded responses" in described
    assert f"above the {RATE_LIMIT_SHARE_CAP_PERCENT}% share cap" in described
    assert "the allowance is withdrawn" in described
    assert "12.00%" in described


@pytest.mark.parametrize(("matched", "total", "expected_finding"), [(1, 20, False), (1, 19, True), (5, 100, False), (6, 100, True)])
def test_the_share_arithmetic_is_exact_at_the_boundary(matched: int, total: int, expected_finding: bool) -> None:
    # At the cap (5.00%) the allowance still holds; one response more is over it.
    # Integer arithmetic, so the boundary cannot flip on a float rounding error.
    share = OperationShare(operation="GET /api/v1/analytics/query", matched=matched, total=total)

    assert share.exceeds_cap(RATE_LIMIT_SHARE_CAP_PERCENT) is expected_finding
    assert share.exceeds_cap(RATE_LIMIT_SHARE_CAP_PERCENT) is (matched * 100 > RATE_LIMIT_SHARE_CAP_PERCENT * total)


def test_the_pass_wide_share_is_judged_on_the_same_arithmetic() -> None:
    at_cap = ShareAllowance(
        status_codes=frozenset({429}),
        credential_sent=True,
        cap_percent=RATE_LIMIT_SHARE_CAP_PERCENT,
        reason="why",
        matched=1,
        total=20,
    )
    over_cap = ShareAllowance(
        status_codes=frozenset({429}),
        credential_sent=True,
        cap_percent=RATE_LIMIT_SHARE_CAP_PERCENT,
        reason="why",
        matched=2,
        total=20,
    )

    assert at_cap.exceeds_cap() is False
    assert over_cap.exceeds_cap() is True
    assert "within the 5% cap" in at_cap.describe()
    assert "ABOVE the 5% cap" in over_cap.describe()


def test_one_endpoint_throttled_disproportionately_is_a_finding_even_when_the_pass_wide_share_is_small() -> None:
    # A hot endpoint answering 429 on a quarter of its own responses while the
    # rest of the sweep is fine: the pass-wide share is 2%, but the operation is
    # throttled far beyond the cap and must still fail. The endpoint here is a
    # DEDICATED-budget operation (a GET rule with its own per-client budget), not
    # one of the shared analytics reads - a shared member is judged pass-wide.
    responses = _responses(
        {
            "GET /api/v1/auth/login-context": {200: 75, 429: 25},
            **{f"GET /api/v1/other/{index}": {200: 50} for index in range(50)},
        }
    )
    shares = share_allowance_summary(AUTHENTICATED, responses)

    findings = share_cap_findings(shares)

    assert [finding.operation for finding in findings] == ["GET /api/v1/auth/login-context"]
    assert "25 of this operation's 100 recorded responses" in findings[0].describe()
    assert "throttled disproportionately" in findings[0].describe()
    # The pass-wide share alone was inside the cap - this is the per-operation guard.
    assert shares[0].exceeds_cap() is False


def test_an_operation_below_the_minimum_sample_is_not_judged() -> None:
    # One 429 out of six responses is 16.7%, but six responses cannot distinguish
    # a burst from a badly tuned limiter. The operation is reported, not judged.
    # A DEDICATED-budget operation (not a shared analytics member).
    responses = _responses({"GET /api/v1/auth/login-context": {200: 5, 429: 1}, **{f"GET /api/v1/other/{index}": {200: 200} for index in range(10)}})
    shares = share_allowance_summary(AUTHENTICATED, responses)

    assert not share_cap_findings(shares)
    report = render_report(AUTHENTICATED, [], {200: 2005, 429: 1}, (), shares)
    assert "GET /api/v1/auth/login-context: 1 of 6 (16.67%) - not judged: fewer than the 20-response minimum sample" in report


# The shared-budget exemption (FAR-2996)
# ---------------------------------------------------------------------------


def test_the_shared_budget_members_are_the_exact_analytics_reads() -> None:
    # Membership is exact, not a pattern: a new analytics read must be added
    # deliberately. The six operations are the analytics routes whose handlers
    # reach farna.core.analytics.service._rate_limited (service.py itself plus
    # guardrails.py and capacity.py).
    assert len(SHARED_RATE_LIMIT_BUDGETS) == 1
    budget = SHARED_RATE_LIMIT_BUDGETS[0]
    assert budget.name == "analytics"
    assert budget.operations == (
        "GET /api/v1/analytics/query",
        "GET /api/v1/analytics/concurrency",
        "GET /api/v1/analytics/capacity",
        "GET /api/v1/analytics/guardrails",
        "GET /api/v1/analytics/export",
        "GET /api/v1/analytics/scan",
    )
    assert budget.reason.strip()
    for operation in budget.operations:
        assert operation.startswith("GET /api/v1/analytics/")
        assert shared_budget_for(operation) is budget


def test_a_non_shared_operation_has_no_shared_budget() -> None:
    assert shared_budget_for("GET /api/v1/analytics/not-a-real-read") is None
    assert shared_budget_for("GET /api/v1/pipelines") is None


def _rc2_authenticated_responses() -> dict[tuple[str, int, bool], int]:
    """The exact v0.3.334-rc2 authenticated pass, from RC Validation run 47003417430.

    Five analytics operations answered 429 at 20.11%-37.84% of their OWN
    responses (280 429s of 10353 responses overall = 2.70%), which withdrew the
    per-operation allowance and failed the gate even though the shared budget was
    working and the pass-wide share was well inside its cap.
    """
    analytics = {
        "GET /api/v1/analytics/concurrency": {200: 151, 429: 38},
        "GET /api/v1/analytics/export": {200: 149, 429: 73},
        "GET /api/v1/analytics/guardrails": {200: 36, 429: 17},
        "GET /api/v1/analytics/query": {200: 139, 429: 82},
        "GET /api/v1/analytics/scan": {200: 115, 429: 70},
    }
    return _responses({**analytics, "GET /api/v1/pipelines": {200: 9483}})


def test_the_rc2_wide_operation_shares_would_fail_without_the_shared_budget_exemption() -> None:
    # Prove the regression test is meaningful: every analytics operation is well
    # over the per-operation cap on its own share...
    shares = share_allowance_summary(AUTHENTICATED, _rc2_authenticated_responses())

    judged = {operation.operation: operation for operation in shares[0].operations}
    assert set(judged) == {
        "GET /api/v1/analytics/concurrency",
        "GET /api/v1/analytics/export",
        "GET /api/v1/analytics/guardrails",
        "GET /api/v1/analytics/query",
        "GET /api/v1/analytics/scan",
    }
    for operation in judged.values():
        assert operation.is_judged(minimum_share_sample(RATE_LIMIT_SHARE_CAP_PERCENT))
        assert operation.exceeds_cap(RATE_LIMIT_SHARE_CAP_PERCENT), f"{operation.operation} should be over the per-op cap"


def test_the_rc2_authenticated_pass_is_clean_because_the_analytics_budget_is_shared() -> None:
    # ...yet the pass-wide share (280 of 10353 = 2.70%) is inside the cap, and
    # the 429s are all on operations that draw on the ONE analytics budget, so
    # the fixed policy makes NO finding.
    shares = share_allowance_summary(AUTHENTICATED, _rc2_authenticated_responses())

    assert shares[0].exceeds_cap() is False
    assert not share_cap_findings(shares)


def test_a_shared_budget_still_fails_the_pass_wide_cap_when_the_limiter_saturates_the_pass() -> None:
    # If the shared budget stopped merely being outrun and started refusing a
    # large slice of the WHOLE pass, the pass-wide cap still withdraws the
    # allowance - the exemption removes the per-operation false positive, not the
    # guard against a broken limiter.
    responses = _responses(
        {
            "GET /api/v1/analytics/query": {200: 10, 429: 90},
            **{f"GET /api/v1/other/{index}": {200: 10} for index in range(10)},
        }
    )
    shares = share_allowance_summary(AUTHENTICATED, responses)

    findings = share_cap_findings(shares)

    assert [finding.operation for finding in findings] == [PASS_WIDE_OPERATION]
    assert findings[0].status_code == RATE_LIMITED
    assert "90 of 200 recorded responses" in findings[0].describe()
    assert "the allowance is withdrawn" in findings[0].describe()


def test_the_report_lists_every_operation_that_produced_429_and_its_share() -> None:
    # Requirement: a green run still shows what the allowance leaned on.
    responses = _responses({"GET /api/v1/analytics/query": {200: 30, 429: 1}, "GET /api/v1/analytics/export": {200: 42, 429: 1}})
    shares = share_allowance_summary(AUTHENTICATED, responses)

    report = render_report(AUTHENTICATED, [], {200: 72, 429: 2}, (), shares)

    assert "Conditional allowances under a share cap" in report
    assert "429  (all operations)  (credential presented): 2 of 74 recorded responses (2.70%) - within the 5% cap" in report
    # Both analytics operations are members of the shared analytics budget, so the
    # report shows their share and says they are judged pass-wide, not per op.
    assert "429  GET /api/v1/analytics/query: 1 of 31 (3.23%) - shared 'analytics' budget: judged by the pass-wide share, not per operation" in report
    assert "429  GET /api/v1/analytics/export: 1 of 43 (2.33%) - shared 'analytics' budget: judged by the pass-wide share, not per operation" in report
    # The reason is shown, exactly as the route-specific allowances show theirs.
    assert "The limiter is answering correctly" in report


def test_the_report_states_the_cap_even_when_the_allowance_was_not_relied_on() -> None:
    shares = share_allowance_summary(AUTHENTICATED, _responses({"GET /api/v1/pipelines": {200: 10}}))

    report = render_report(AUTHENTICATED, [], {200: 10}, (), shares)

    assert "429  (all operations)  (credential presented): 0 of 10 recorded responses (0.00%) - within the 5% cap" in report


def test_the_report_says_when_a_pass_has_no_share_capped_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    import rc_fuzz_policy

    monkeypatch.setattr(rc_fuzz_policy, "RULES", tuple(rule for rule in rc_fuzz_policy.RULES if not rule.is_capped()))

    report = rc_fuzz_policy.render_report(AUTHENTICATED, [], {200: 1}, (), rc_fuzz_policy.share_allowance_summary(AUTHENTICATED, _responses({"GET /api/v1/x": {200: 1}})))

    assert "this pass has no share-capped rule" in report


def test_the_conditional_allowance_is_never_promised_as_an_unconditional_expectation() -> None:
    # 429 is expected only WITHIN its cap, so listing it among the pass-wide
    # expectations would be a promise the policy does not make.
    assert 429 not in expected_status_codes(AUTHENTICATED, credential_sent=True)
    assert 429 not in expected_status_codes(UNAUTHENTICATED, credential_sent=False)
    explanation = finding_explanation(AUTHENTICATED, 405, credential_sent=True, operation="GET /api/v1/x")
    assert "429" not in explanation


def test_the_capped_rules_are_one_per_pass() -> None:
    assert [rule.pass_name for rule in capped_rules(AUTHENTICATED)] == [AUTHENTICATED]
    assert [rule.pass_name for rule in capped_rules(UNAUTHENTICATED)] == [UNAUTHENTICATED]
    assert capped_rules(AUTHENTICATED)[0].credential_sent is True
    assert capped_rules(UNAUTHENTICATED)[0].credential_sent is False


def test_the_share_allowance_round_trips_through_its_payload() -> None:
    shares = share_allowance_summary(AUTHENTICATED, _responses({"GET /api/v1/analytics/query": {200: 30, 429: 1}}, credential_sent=True))

    rebuilt = share_allowance_from_payload(json.loads(json.dumps(share_allowance_payload(shares[0]))))

    assert rebuilt == shares[0]
    assert rebuilt.operations == (OperationShare(operation="GET /api/v1/analytics/query", matched=1, total=31),)


def test_the_findings_payload_carries_the_share_allowance_and_the_finding_detail() -> None:
    responses = _responses({"GET /api/v1/analytics/query": {200: 90, 429: 10}})
    shares = share_allowance_summary(AUTHENTICATED, responses)
    findings = share_cap_findings(shares)

    payload = json.loads(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 90, 429: 10}, (), shares)))

    assert payload["share_allowances"][0]["status_codes"] == [429]
    assert payload["share_allowances"][0]["cap_percent"] == RATE_LIMIT_SHARE_CAP_PERCENT
    assert payload["share_allowances"][0]["operations"] == [{"operation": "GET /api/v1/analytics/query", "matched": 10, "total": 100}]
    assert payload["findings"][0]["detail"].startswith("429 accounted for 10 of 100 recorded responses")


def test_a_per_response_finding_carries_no_detail() -> None:
    # The detail field exists for the withdrawn allowance's sentence; a plain
    # misclassified response must not grow one.
    payload = findings_payload(AUTHENTICATED, [Finding(operation="GET /api/v1/x", status_code=500, credential_sent=True)], {500: 1})

    assert "detail" not in payload["findings"][0]


def test_the_report_command_fails_on_a_withdrawn_allowance_in_the_findings_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # This is the gate: Schemathesis exits 0 for a capped allowance, so the
    # withdrawn-allowance finding must make `report` exit non-zero.
    responses = _responses({"GET /api/v1/analytics/query": {200: 90, 429: 10}})
    shares = share_allowance_summary(AUTHENTICATED, responses)
    findings = share_cap_findings(shares)
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 90, 429: 10}, (), shares)), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "above the 5% share cap" in output
    assert "Result: FINDINGS" in output


def test_the_recorder_withdraws_the_allowance_when_the_cap_is_exceeded(tmp_path: Path) -> None:
    # The end-to-end wiring: the extension's recorder measures the whole pass at
    # interpreter exit and writes the withdrawn allowance as a finding. Proven by
    # EXECUTING a small process rather than by reading the two modules.
    findings_file = tmp_path / "findings.json"
    script = """
import os, sys
sys.path.insert(0, os.environ["RC_FUZZ_SCRIPTS"])
import rc_fuzz_reporting
for index in range(40):
    rc_fuzz_reporting.record(operation="GET /api/v1/auth/login-context", status_code=200, credential_sent=True, is_finding=False)
for index in range(10):
    rc_fuzz_reporting.record(operation="GET /api/v1/auth/login-context", status_code=429, credential_sent=True, is_finding=False)
print("recorded", file=sys.stderr)
"""
    env = {
        **os.environ,
        "RC_FUZZ_PASS": AUTHENTICATED,
        "RC_FUZZ_FINDINGS_JSON": str(findings_file),
        "RC_FUZZ_SCRIPTS": str(Path(__file__).resolve().parents[4] / "scripts"),
    }

    completed = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=False, timeout=120)  # noqa: S603 - fixed argv, the repo module under test

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(findings_file.read_text(encoding="utf-8"))
    operations = [finding["operation"] for finding in payload["findings"]]
    # Both the pass-wide share (20% of 50) and this DEDICATED-budget operation's
    # own share are over the cap, so both are findings - neither hides the other.
    # (A shared analytics member would produce only the pass-wide finding.)
    assert operations == [PASS_WIDE_OPERATION, "GET /api/v1/auth/login-context"]
    assert payload["findings"][0]["status_code"] == 429
    assert "above the 5% share cap" in payload["findings"][0]["detail"]
    assert payload["share_allowances"][0]["matched"] == 10
    assert payload["share_allowances"][0]["total"] == 50


def test_the_recorder_is_clean_on_the_rc2_authenticated_distribution(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The gate end-to-end, against the EXACT distribution that failed run
    # 47003417430: five sharing analytics operations over their own 5% share but
    # 2.70% of the pass. The recorder must write no finding, and the `report`
    # command the fuzz step runs must then exit 0 (CLEAN). Executed, not read.
    findings_file = tmp_path / "findings.json"
    analytics = (
        ("GET /api/v1/analytics/concurrency", 151, 38),
        ("GET /api/v1/analytics/export", 149, 73),
        ("GET /api/v1/analytics/guardrails", 36, 17),
        ("GET /api/v1/analytics/query", 139, 82),
        ("GET /api/v1/analytics/scan", 115, 70),
    )
    script = f"""
import os, sys
sys.path.insert(0, os.environ["RC_FUZZ_SCRIPTS"])
import rc_fuzz_reporting
for operation, ok, throttled in {analytics!r}:
    for _ in range(ok):
        rc_fuzz_reporting.record(operation=operation, status_code=200, credential_sent=True, is_finding=False)
    for _ in range(throttled):
        rc_fuzz_reporting.record(operation=operation, status_code=429, credential_sent=True, is_finding=False)
for _ in range(9483):
    rc_fuzz_reporting.record(operation="GET /api/v1/pipelines", status_code=200, credential_sent=True, is_finding=False)
print("recorded", file=sys.stderr)
"""
    env = {
        **os.environ,
        "RC_FUZZ_PASS": AUTHENTICATED,
        "RC_FUZZ_FINDINGS_JSON": str(findings_file),
        "RC_FUZZ_SCRIPTS": str(Path(__file__).resolve().parents[4] / "scripts"),
    }

    completed = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=False, timeout=120)  # noqa: S603 - fixed argv, the repo module under test

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(findings_file.read_text(encoding="utf-8"))
    assert not payload["findings"]
    assert payload["share_allowances"][0]["matched"] == 280
    assert payload["share_allowances"][0]["total"] == 10353
    # The per-operation shares are still recorded for the report...
    recorded = {entry["operation"]: (entry["matched"], entry["total"]) for entry in payload["share_allowances"][0]["operations"]}
    assert recorded["GET /api/v1/analytics/query"] == (82, 221)
    # ...and the command the fuzz step treats as the gate exits clean.
    assert main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)]) == 0
    output = capsys.readouterr().out
    assert "Result: CLEAN" in output
    assert "shared 'analytics' budget: judged by the pass-wide share, not per operation" in output


# ---------------------------------------------------------------------------
# The verdict at the recorded-share boundary (FAR-3006)
# ---------------------------------------------------------------------------


def _rc335_authenticated_responses() -> dict[tuple[str, int, bool], int]:
    """The exact v0.3.335-rc1 authenticated pass from RC Validation run 47082179109.

    Five analytics operations answered 429 (36/75/17/82/70 = 280 of 10458 recorded
    responses overall = 2.68%), all members of the ONE shared analytics budget. The
    pass-wide share is inside the 5% cap, so the 429 group is INFORMATIONAL.
    """
    analytics = {
        "GET /api/v1/analytics/concurrency": {200: 153, 429: 36},
        "GET /api/v1/analytics/export": {200: 147, 429: 75},
        "GET /api/v1/analytics/guardrails": {200: 36, 429: 17},
        "GET /api/v1/analytics/query": {200: 139, 429: 82},
        "GET /api/v1/analytics/scan": {200: 115, 429: 70},
    }
    return _responses({**analytics, "GET /api/v1/pipelines": {200: 9588}})


def test_the_rc335_distribution_is_clean_and_reports_the_429_group_within_cap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The pass-wide share is within the cap and every 429 is on a shared-budget
    # member, so the verdict is CLEAN even though the run is full of 429s. The
    # informational line is NOT removed: the report still states the share and cap.
    responses = _rc335_authenticated_responses()
    shares = share_allowance_summary(AUTHENTICATED, responses)
    assert shares[0].matched == 280
    assert shares[0].total == 10458
    assert shares[0].share_percent() == pytest.approx(2.68, abs=0.01)
    assert shares[0].exceeds_cap() is False
    findings = share_cap_findings(shares)
    assert not findings

    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 10178, 429: 280}, (), shares)), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "Result: CLEAN" in output
    assert "429  (all operations)  (credential presented): 280 of 10458 recorded responses (2.68%) - within the 5% cap" in output
    assert "shared 'analytics' budget: judged by the pass-wide share, not per operation" in output


def test_the_rc335_recorded_finding_was_the_503_not_the_informational_429_group(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # RC Validation run 47082179109's ONE distinct finding was a genuine 5xx
    # (503 GET /api/v1/errors/{error_id}/events), not the 429 group: the 429 group
    # is printed in the informational share section and contributes no finding.
    # A real 5xx still fails the pass alongside a within-cap, shared-budget 429
    # group (pinned so the informational 429 can never mask a 5xx, or vice versa).
    responses = _rc335_authenticated_responses()
    shares = share_allowance_summary(AUTHENTICATED, responses)
    findings = [
        *share_cap_findings(shares),
        Finding(operation="GET /api/v1/errors/{error_id}/events", status_code=503, credential_sent=True),
    ]
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 10178, 429: 280, 503: 1}, (), shares)), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "503  GET /api/v1/errors/{error_id}/events" in output
    assert "429  (all operations)  (credential presented): 280 of 10458 recorded responses (2.68%) - within the 5% cap" in output


def test_the_verdict_fails_when_the_pass_wide_share_is_above_the_cap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A limiter that refuses a large slice of the WHOLE pass - even when every
    # throttled operation shares one budget - still fails the pass-wide guard.
    responses = _responses({"GET /api/v1/analytics/query": {200: 10, 429: 90}, **{f"GET /api/v1/other/{index}": {200: 10} for index in range(10)}})
    shares = share_allowance_summary(AUTHENTICATED, responses)
    findings = share_cap_findings(shares)
    assert [finding.operation for finding in findings] == [PASS_WIDE_OPERATION]
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 110, 429: 90}, (), shares)), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "Result: FINDINGS" in output
    assert "above the 5% share cap" in output


def test_the_verdict_fails_when_a_dedicated_budget_operation_is_above_its_own_cap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # An operation OUTSIDE a shared budget is judged by its own cap: 25 of its 100
    # responses are 429 while the pass-wide share is only 2%. The operation fails.
    responses = _responses(
        {
            "GET /api/v1/auth/login-context": {200: 75, 429: 25},
            **{f"GET /api/v1/other/{index}": {200: 50} for index in range(50)},
        }
    )
    shares = share_allowance_summary(AUTHENTICATED, responses)
    assert shares[0].exceeds_cap() is False
    findings = share_cap_findings(shares)
    assert [finding.operation for finding in findings] == ["GET /api/v1/auth/login-context"]
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps(findings_payload(AUTHENTICATED, findings, {200: 2575, 429: 25}, (), shares)), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "Result: FINDINGS" in output
    assert "throttled disproportionately" in output


def test_the_verdict_fails_closed_on_a_missing_findings_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(tmp_path / "does-not-exist.json")])

    assert exit_code == 2
    assert "unverifiable" in capsys.readouterr().err


def test_the_verdict_fails_closed_on_unparseable_findings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    findings_file = tmp_path / "findings.json"
    findings_file.write_text("{not json", encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    assert exit_code == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_the_verdict_fails_closed_when_the_payload_has_no_findings_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A parseable but INCOMPLETE payload is an unverifiable verdict, not a clean
    # pass: a truncated or older artefact must never read as "no findings".
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps({"pass": AUTHENTICATED, "status_tally": {"200": 5}}), encoding="utf-8")

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    assert exit_code == 2
    assert "no 'findings' list" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The table itself
# ---------------------------------------------------------------------------


def test_the_pass_wide_expectations_are_pinned() -> None:
    # Pinning the data, not just the function: widening any row to make a run
    # green is then a visible test change, reviewed as a policy change.
    # 414 is the transport-layer bounded-input rejection (see
    # _URI_TOO_LONG_REASON); it is credential-independent, so it appears in every
    # state below.
    assert expected_status_codes(UNAUTHENTICATED, credential_sent=False) == frozenset({401, 402, 414, 422})
    assert expected_status_codes(AUTHENTICATED, credential_sent=False) == frozenset({401, 402, 414, 422})
    assert expected_status_codes(AUTHENTICATED, credential_sent=True) == frozenset({402, 404, 414, 422})


def test_the_route_allowance_set_is_pinned() -> None:
    assert {(rule.pass_name, rule.describe_codes(), rule.operations) for rule in route_allowances()} == {
        (UNAUTHENTICATED, "400", ("GET /api/v1/auth/saml/metadata",)),
        (AUTHENTICATED, "400", ("GET /api/v1/auth/saml/metadata",)),
        (
            UNAUTHENTICATED,
            "404",
            (
                "GET /api/v1/auth/org-login/{slug}",
                "GET /api/v1/auth/saml/{provider_id}/metadata",
                "GET /api/v1/mcp/oauth/consent/context",
                "GET /api/v1/registry/primitives/{slug}",
                "GET /api/v1/registry/pull/{slug}",
            ),
        ),
        (
            AUTHENTICATED,
            "404",
            (
                "GET /api/v1/auth/org-login/{slug}",
                "GET /api/v1/auth/saml/{provider_id}/metadata",
                "GET /api/v1/mcp/oauth/consent/context",
                "GET /api/v1/registry/primitives/{slug}",
                "GET /api/v1/registry/pull/{slug}",
            ),
        ),
        (
            AUTHENTICATED,
            "403",
            (
                "GET /api/v1/lifecycle-maps",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/export",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/journeys",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/journeys/{kind}/{ref}",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/versions",
                "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/versions/{version}",
            ),
        ),
    }


def test_an_unknown_pass_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fuzz pass"):
        classify("semi-authenticated", 200, credential_sent=False)


def test_a_credential_in_the_unauthenticated_pass_is_rejected() -> None:
    # Mixing the passes up would silently weaken the 401 invariant, so it is an
    # error rather than a classification.
    with pytest.raises(ValueError, match="must never carry a credential"):
        classify(UNAUTHENTICATED, 401, credential_sent=True)


def test_the_finding_explanation_names_the_operation_status_and_credential() -> None:
    explanation = finding_explanation(AUTHENTICATED, 401, credential_sent=True, operation="GET /api/v1/pipelines")

    assert "GET /api/v1/pipelines" in explanation
    assert "401" in explanation
    assert "seeded credential was presented" in explanation
    assert "always a finding" in explanation


def test_the_finding_explanation_for_a_403_names_the_allowance_rule() -> None:
    explanation = finding_explanation(AUTHENTICATED, 403, credential_sent=True, operation="GET /api/v1/admin/audit")

    assert "No rule names this operation for 403" in explanation
    assert "system admin" in explanation


def test_the_finding_explanation_for_an_unlisted_status_lists_the_pass_wide_codes() -> None:
    explanation = finding_explanation(AUTHENTICATED, 405, credential_sent=True, operation="GET /api/v1/x")

    assert "402/404/414/422" in explanation


# ---------------------------------------------------------------------------
# Fixture identifiers: the org-scoped rewrite and the exclusion table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ORG_SCOPED_OPERATIONS)
def test_org_scoped_operations_are_rewritten_to_the_callers_own_org(operation: str) -> None:
    assert org_scoped_target(operation, "11111111-1111-1111-1111-111111111111") == "11111111-1111-1111-1111-111111111111"


def test_a_non_org_scoped_operation_is_not_rewritten() -> None:
    assert org_scoped_target("GET /api/v1/pipelines", "11111111-1111-1111-1111-111111111111") is None


def test_an_org_scoped_operation_without_an_own_org_fails_loudly() -> None:
    with pytest.raises(ValueError, match=ORG_ID_ENV_VAR):
        org_scoped_target(ORG_SCOPED_OPERATIONS[0], "")


def test_the_exclusion_args_are_derived_from_the_table() -> None:
    args = exclude_args()

    # Schemathesis 4.x `--exclude-path` is an EXACT path-template match, so the
    # template is passed verbatim - no anchors, no regex (see _operation_path).
    assert args == [
        "--exclude-path",
        "/api/v1/events",
        "--exclude-path",
        "/api/v1/auth/oidc/{provider}/login",
        "--exclude-path",
        "/api/v1/auth/oidc/{provider}/callback",
        "--exclude-path",
        "/api/v1/auth/saml/login",
        "--exclude-path",
        "/api/v1/auth/saml/{provider_id}/login",
    ]
    assert all(reason.strip() for _operation, reason in EXCLUDED_OPERATIONS)


def test_an_exclusion_is_the_exact_path_template() -> None:
    from rc_fuzz_policy import _operation_path

    assert _operation_path("GET /api/v1/auth/saml/login") == "/api/v1/auth/saml/login"
    assert _operation_path("GET /api/v1/auth/saml/{provider_id}/login") == "/api/v1/auth/saml/{provider_id}/login"


def test_an_exclusion_refuses_a_regex_style_path() -> None:
    from rc_fuzz_policy import _operation_path

    with pytest.raises(ValueError, match="wildcard"):
        _operation_path("GET /api/v1/*")


def test_the_exclusion_table_refuses_a_non_operation_label(monkeypatch: pytest.MonkeyPatch) -> None:
    import rc_fuzz_policy

    monkeypatch.setattr(rc_fuzz_policy, "EXCLUDED_OPERATIONS", (("/api/v1/events", "too broad"),))
    with pytest.raises(ValueError, match="not a 'GET <path>' operation label"):
        rc_fuzz_policy.exclude_args()


def test_the_exclusion_table_refuses_an_entry_without_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    import rc_fuzz_policy

    monkeypatch.setattr(rc_fuzz_policy, "EXCLUDED_OPERATIONS", (("GET /api/v1/events", "  "),))
    with pytest.raises(ValueError, match="no reason"):
        rc_fuzz_policy.exclude_args()


# ---------------------------------------------------------------------------
# The per-pass report
# ---------------------------------------------------------------------------


def test_the_report_lists_distinct_findings_and_the_status_tally() -> None:
    findings = [
        Finding(operation="GET /api/v1/agents", status_code=500, credential_sent=True, count=2),
        Finding(operation="GET /api/v1/pipelines", status_code=401, credential_sent=True),
    ]

    report = render_report(AUTHENTICATED, findings, {200: 12, 401: 3, 500: 2})

    assert "pass: authenticated" in report
    assert "Distinct findings: 2" in report
    assert "500  GET /api/v1/agents  (credential presented) x2" in report
    assert "401  GET /api/v1/pipelines  (credential presented) x1" in report
    assert "Result: FINDINGS" in report
    assert "401: 3" in report
    assert "500: 2" in report


def test_the_report_is_sorted_so_two_runs_compare_by_eye() -> None:
    findings = [
        Finding(operation="GET /z", status_code=500, credential_sent=True),
        Finding(operation="GET /a", status_code=422, credential_sent=True),
    ]

    report = render_report(AUTHENTICATED, findings, {})

    assert report.index("422  GET /a") < report.index("500  GET /z")


def test_a_clean_pass_says_clean_and_still_shows_the_tally() -> None:
    report = render_report(UNAUTHENTICATED, [], {401: 7610, 402: 28})

    assert "Distinct findings: 0" in report
    assert "Result: CLEAN" in report
    assert "401: 7610" in report


def test_a_clean_pass_says_when_no_route_allowance_was_relied_on() -> None:
    report = render_report(UNAUTHENTICATED, [], {401: 5})

    assert "Route-specific allowances this run relied on: none" in report


def test_the_report_shows_every_allowance_with_its_reason() -> None:
    allowance = AllowanceHit(
        operation="GET /api/v1/auth/saml/metadata",
        status_code=400,
        credential_sent=False,
        reason="Documented pre-auth configuration signal.",
        count=3,
    )

    report = render_report(UNAUTHENTICATED, [], {400: 3}, [allowance])

    assert "400  GET /api/v1/auth/saml/metadata  (no credential) x3  - Documented pre-auth configuration signal." in report


def test_a_pass_with_no_recorded_responses_says_so() -> None:
    report = render_report(UNAUTHENTICATED, [], {})

    assert "(no responses recorded)" in report


def test_the_findings_payload_round_trips_through_json() -> None:
    findings = [Finding(operation="GET /api/v1/agents", status_code=500, credential_sent=True, count=3)]
    allowances = [AllowanceHit(operation="GET /api/v1/auth/saml/metadata", status_code=400, credential_sent=False, reason="why", count=2)]

    payload = json.loads(json.dumps(findings_payload(AUTHENTICATED, findings, {500: 3}, allowances)))

    assert payload["pass"] == AUTHENTICATED
    assert payload["findings"] == [{"operation": "GET /api/v1/agents", "status_code": 500, "credential_sent": True, "count": 3}]
    assert payload["route_allowances"] == [{"operation": "GET /api/v1/auth/saml/metadata", "status_code": 400, "credential_sent": False, "reason": "why", "count": 2}]
    assert payload["status_tally"] == {"500": 3}


def test_the_report_never_mentions_a_credential_value() -> None:
    # The report is built from an operation label, a status and a boolean only -
    # there is no field a token could travel in - so a token-shaped string in an
    # operation label is the only way to get one in, and that is the scrub's job.
    report = render_report(AUTHENTICATED, [Finding(operation="GET /api/v1/x", status_code=401, credential_sent=True)], {401: 1})

    assert "Bearer" not in report
    assert "credential presented" in report


# ---------------------------------------------------------------------------
# Credential scrubbing (Schemathesis writes request headers into its NDJSON)
# ---------------------------------------------------------------------------


def test_scrub_text_replaces_every_occurrence() -> None:
    text, count = scrub_text("Authorization: Bearer TOK\nand TOK again", "TOK")

    assert count == 2
    assert text == f"Authorization: Bearer {REDACTED}\nand {REDACTED} again"


def test_scrub_text_with_an_absent_secret_changes_nothing() -> None:
    text, count = scrub_text("nothing to see", "TOK")

    assert count == 0
    assert text == "nothing to see"


def test_scrub_refuses_an_empty_secret() -> None:
    with pytest.raises(ValueError, match="empty secret"):
        scrub_text("text", "")


def test_scrub_tree_rewrites_files_and_reports_them(tmp_path: Path) -> None:
    leaked = tmp_path / "events.ndjson"
    leaked.write_text('{"headers": {"Authorization": "Bearer TOK-123"}}', encoding="utf-8")
    clean = tmp_path / "junit.xml"
    clean.write_text("<testsuites />", encoding="utf-8")

    rewritten = scrub_tree(tmp_path, "TOK-123")

    assert rewritten == [leaked]
    assert "TOK-123" not in leaked.read_text(encoding="utf-8")
    assert REDACTED in leaked.read_text(encoding="utf-8")
    assert clean.read_text(encoding="utf-8") == "<testsuites />"


def test_scrub_tree_handles_binary_files_without_corrupting_them(tmp_path: Path) -> None:
    binary = tmp_path / "consoles.bin"
    binary.write_bytes(b"\x00\xff" + b"TOK-123" + b"\xfe\x00")

    scrub_tree(tmp_path, "TOK-123")

    assert binary.read_bytes() == b"\x00\xff" + REDACTED.encode() + b"\xfe\x00"


def test_leaked_paths_finds_a_secret_anywhere_in_the_tree(tmp_path: Path) -> None:
    (tmp_path / "stack").mkdir()
    leak = tmp_path / "stack" / "containers.log"
    leak.write_text("Authorization: Bearer TOK-123", encoding="utf-8")
    (tmp_path / "clean.txt").write_text("nothing here", encoding="utf-8")

    assert leaked_paths(tmp_path, "TOK-123") == [leak]


def test_leaked_paths_refuses_an_empty_secret(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="empty secret"):
        leaked_paths(tmp_path, "")


def test_the_scrub_command_rewrites_a_leak_and_proves_it_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "events.ndjson").write_text("Bearer TOK-123", encoding="utf-8")
    monkeypatch.setenv("FUZZ_JWT", "TOK-123")

    assert main(["scrub", "--evidence-dir", str(tmp_path)]) == 0
    assert not leaked_paths(tmp_path, "TOK-123")


def test_the_scrub_command_refuses_to_pass_without_a_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "events.ndjson").write_text("Bearer TOK-123", encoding="utf-8")
    monkeypatch.delenv("FUZZ_JWT", raising=False)

    assert main(["scrub", "--evidence-dir", str(tmp_path)]) == 2


def test_the_scrub_command_is_a_no_op_without_evidence(tmp_path: Path) -> None:
    assert main(["scrub", "--evidence-dir", str(tmp_path / "missing")]) == 0


def test_the_report_command_renders_a_findings_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(
        json.dumps(
            {
                "pass": AUTHENTICATED,
                "findings": [{"operation": "GET /api/v1/x", "status_code": 500, "credential_sent": True, "count": 1}],
                "status_tally": {"500": 1},
            }
        ),
        encoding="utf-8",
    )

    exit_code = main(["report", "--pass-name", AUTHENTICATED, "--findings", str(findings_file)])

    assert exit_code == 1
    assert "500  GET /api/v1/x" in capsys.readouterr().out


def test_the_report_command_renders_the_allowances_it_relied_on(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(
        json.dumps(
            {
                "pass": UNAUTHENTICATED,
                "findings": [],
                "route_allowances": [{"operation": "GET /api/v1/auth/saml/metadata", "status_code": 400, "credential_sent": False, "reason": "why", "count": 2}],
                "status_tally": {"400": 2},
            }
        ),
        encoding="utf-8",
    )

    exit_code = main(["report", "--pass-name", UNAUTHENTICATED, "--findings", str(findings_file)])

    assert exit_code == 0
    assert "why" in capsys.readouterr().out


def test_the_report_command_is_clean_for_an_empty_findings_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    findings_file = tmp_path / "findings.json"
    findings_file.write_text(json.dumps({"pass": UNAUTHENTICATED, "findings": [], "status_tally": {}}), encoding="utf-8")

    exit_code = main(["report", "--pass-name", UNAUTHENTICATED, "--findings", str(findings_file)])

    assert exit_code == 0
    assert "Result: CLEAN" in capsys.readouterr().out


def test_the_exclude_args_command_prints_the_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["exclude-args"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "--exclude-path",
        "/api/v1/events",
        "--exclude-path",
        "/api/v1/auth/oidc/{provider}/login",
        "--exclude-path",
        "/api/v1/auth/oidc/{provider}/callback",
        "--exclude-path",
        "/api/v1/auth/saml/login",
        "--exclude-path",
        "/api/v1/auth/saml/{provider_id}/login",
    ]


def test_the_environment_variable_names_are_the_ones_the_workflow_exports() -> None:
    # The workflow scrubs with FUZZ_JWT and rewrites org ids with RC_FUZZ_ORG_ID;
    # a rename on one side alone would silently scrub nothing (and prove nothing)
    # or silently fuzz a foreign org.
    from rc_fuzz_policy import SECRET_ENV_VAR

    assert SECRET_ENV_VAR == "FUZZ_JWT"
    assert ORG_ID_ENV_VAR == "RC_FUZZ_ORG_ID"


# ---------------------------------------------------------------------------
# Credential presentation: compared as BYTES so a fuzzed header cannot raise
# ---------------------------------------------------------------------------


def test_an_exact_bearer_header_is_the_seeded_credential() -> None:
    assert credential_matches("Bearer TOK-123", "TOK-123") is True


def test_a_mutated_header_is_not_the_seeded_credential() -> None:
    assert credential_matches("Bearer TOK-12", "TOK-123") is False
    assert credential_matches("Bearer TOK-124", "TOK-123") is False
    assert credential_matches("toK-123", "TOK-123") is False
    assert credential_matches("", "TOK-123") is False


def test_an_empty_token_never_matches() -> None:
    # The unauthenticated pass exports no token; nothing may match "".
    assert credential_matches("Bearer ", "") is False
    assert credential_matches("", "") is False


def test_a_non_ascii_header_does_not_raise_and_is_not_the_credential() -> None:
    # hmac.compare_digest refuses str arguments with non-ASCII characters; the
    # string form raised TypeError and left ~243 cases per pass unclassified on
    # v0.3.333-rc1. Compared as bytes, such a header is simply not our token.
    assert credential_matches("Bearer TÖK-123", "TOK-123") is False
    assert credential_matches("Bearer \u4e2d\u6587", "TOK-123") is False


def test_a_lone_surrogate_header_does_not_raise() -> None:
    # A fuzzed value can contain an unpaired surrogate; encoding it with
    # backslashreplace cannot raise, so the case is classified instead of
    # becoming a Schemathesis runtime error.
    assert credential_matches("Bearer \ud800", "TOK-123") is False
