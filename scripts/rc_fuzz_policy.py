"""The RC validation fuzz leg's HTTP-status policy (FAR-2800).

The fuzz leg sweeps the release candidate's OWN disposable stack twice - once
with no credential at all, once with the seeded account's Bearer token on every
request - and judges each response against :data:`RULES`, the ONE table in this
module. The table lives here, as data plus one small function, so that it is
testable and cannot drift between the two passes, between the workflow's prose
and its behaviour, or between the fixture and what it claims to exercise.

The table
=========

Every rule names the pass, whether the request presented the exact credential,
the status codes it covers, either ``None`` (the rule covers EVERY operation in
that pass - a pass-wide expectation) or an exact tuple of operation labels (a
route-specific allowance), and a ``reason`` a reader sees in the report and in a
failure message.

Pass-wide expectations:

* ``2xx`` is never a finding in either pass: a documented, valid request that is
  answered is exactly what the sweep wants to see.
* A request that carried **no credential** is expected to be refused (the
  coverage phase strips and rewrites the ``Authorization`` header on purpose):
  ``401`` (not authenticated), ``402`` (the plan/entitlement gate) and ``422``
  (see the reason below). ``422`` without a credential is an ORDERING wart, not
  an authorisation answer: FastAPI answers a path or query the schema rejects
  before the route's auth dependency runs. It is expected-for-now, with the
  reason spelled out in the table. A ``404`` without a credential is expected
  ONLY on the enumerated pre-auth lookups (:data:`_PREAUTH_404_OPERATIONS`),
  which resolve a resource before any credential is consulted; on any other
  operation a pre-auth ``404`` is a finding (a protected route that regressed to
  a pre-auth not-found would otherwise go unflagged).
* A request that carried **the seeded token** is expected to get ``402`` (a paid
  feature refusing an unentitled org is not an auth bug), ``404`` (the sweep
  generates identifiers that do not exist) and ``422`` (the sweep generates
  malformed input; whether the REJECTION was appropriate is
  ``negative_data_rejection``'s job, and whether a VALID request was wrongly
  rejected is ``positive_data_acceptance``'s job - both still run).
* ``414`` (URI too long) is expected in **either pass, in every credential
  state**: it is the serving stack rejecting an over-long request line *before*
  the request reaches the application's routing, auth or any handler (see
  :data:`_URI_TOO_LONG_REASON`). It is a bounded-input rejection enforced by the
  transport layer, not a route answer, so no route-level bound can change it and
  it cannot hide a ``5xx`` or a ``401`` with the credential - both are hard
  findings before the table is consulted. RFC 9110 defines ``414`` (URI Too
  Long) as a valid response.

One expectation is **conditional**, and it is the only one:

* ``429`` in either pass - a share-capped allowance. The sweep issues requests at
  a rate far above the API's analytics budget (60 requests per organisation per
  60-second window, shared by every analytics surface), so the limiter answers
  ``429`` instead of serving. That is the limiter working, not a defect; but "the
  limiter answered" is only a correct answer while it stays RARE. The allowance
  therefore carries a cap (:data:`RATE_LIMIT_SHARE_CAP_PERCENT`): it holds only
  while ``429`` stays at or below that share of the responses recorded in the
  pass. For a single operation with at least a minimum sample it must ALSO stay
  at or below the same share of that operation's responses - UNLESS the operation
  belongs to a declared shared-budget group
  (:data:`SHARED_RATE_LIMIT_BUDGETS`), in which case only the pass-wide share is
  judged. Above the applicable cap(s) the allowance is withdrawn and every
  ``429`` becomes a finding (:func:`share_cap_findings`). A limiter that trips on
  ordinary volume, or one dedicated-budget endpoint that is throttled
  disproportionately, therefore still fails the gate.

  The shared-budget exemption (FAR-2996) is not a number being widened; it is
  the per-operation measurement being declared inapplicable where it does not
  measure the thing it claims to. The analytics reads draw on ONE
  per-organisation budget, so whichever member the sweep is currently fuzzing
  absorbs the ``429``; the per-operation share then measures with which member
  the fuzz schedule happened to interleave, not endpoint health. Measured
  consequence: v0.3.334-rc1 recorded 5 ``429`` responses (one per analytics
  operation) and v0.3.334-rc2 recorded 280 (38/73/17/82/70) with NO change to the
  limiter or the analytics code between them - the per-operation share is timing,
  not a defect. The pass-wide share (2.70% on rc2) stays the guard against a limiter
  that fires on ordinary volume, and a ``429`` on any operation outside a
  declared shared budget is still judged per operation.

  A capped row is deliberately NOT part of :func:`expected_status_codes` and is
  never a per-response finding: whether it was earned is decided once, from the
  whole pass's recorded responses, at report time. The fuzz step re-reads that
  verdict from the findings JSON (``report``), so a withdrawn allowance fails the
  leg even though Schemathesis itself exited 0.

Everything else is a finding. In particular:

* ``401`` **with the token presented** is the invariant this policy exists for:
  a valid credential that is rejected is an authorisation bug. NO rule may allow
  it, and :func:`classify` refuses it before consulting the table.
* ``5xx`` is a finding in BOTH passes. NO rule may allow it.
* ``403`` is a finding unless a route-specific rule names that exact operation.
  The fixture (FAR-2800) seeds a SYSTEM ADMIN credential precisely so that role
  denials do not appear as noise; a 403 therefore means either the fixture
  regressed or an authorisation check denies a legitimate system admin. Neither
  is silently allowed: no rule in the table covers 403.
* Any other 4xx or a 3xx is a finding unless a route-specific rule names the
  operation. Three routes are documented browser redirects (the SSO sign-in
  entry points); their 3xx is the product's correct answer to a browser, and
  each is enumerated with its reason.

Two things are deliberately outside the status policy and stay the business of
Schemathesis' own checks: the coverage phase's deliberate probes of HTTP methods
the specification does not declare (``unsupported_method``), and any response
body/header/schema mismatch. The policy only ever classifies a status code.

Operations that are not swept at all (the SSE stream whose body never
completes, for example) are enumerated in :data:`EXCLUDED_OPERATIONS`, each with
a reason, and the workflow derives its ``--exclude-path`` arguments from that
table so an exclusion cannot exist only in a command line.

The fixture contract
====================

The sweep is only as honest as the credential and the identifiers it presents,
so the facts the workflow must supply are named here rather than implied:

* ``RC_FUZZ_ORG_ID`` - the seeded credential's OWN organisation. The org-scoped
  admin routes (:data:`ORG_SCOPED_OPERATIONS`) are rewritten to it before the
  request is sent (see :func:`org_scoped_target`); a random org id makes those
  routes answer a 403 that says nothing about the product.
* The credential is a SYSTEM ADMIN. The seeder creates an org admin, so the
  bootstrap promotes the seeded account; the separate
  :data:`ISOLATION_PROBE_OPERATION` assertion then uses a NON-system org admin
  to prove a foreign org id is refused with 403.

Credential handling
===================

The token is never part of the policy data and is never rendered: reports name
only the operation, the status and whether the credential was presented. The
``scrub`` subcommand rewrites a secret out of an evidence tree and then proves it
is gone, so a Schemathesis artefact that happened to record the request headers
cannot ship the credential.

Usage
=====

    python scripts/rc_fuzz_policy.py scrub --evidence-dir <dir>
    python scripts/rc_fuzz_policy.py exclude-args
    python scripts/rc_fuzz_policy.py report --pass-name <pass> --findings <json>

``scrub`` reads the secret from ``FUZZ_JWT`` and exits non-zero when it is still
present. ``exclude-args`` prints the ``--exclude-path`` arguments the sweep must
carry, one array element per line, derived from :data:`EXCLUDED_OPERATIONS`.

``report`` re-renders a pass's report from the findings JSON the extension wrote
and exits non-zero when that pass recorded ANY finding - including a withdrawn
share-capped allowance, which Schemathesis cannot see because a ``429`` is not a
per-response finding. The fuzz step runs it after the sweep for exactly that
reason: without it a pass over its ``429`` cap would exit 0 and pass the gate.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

#: Pass name: no credential is presented on any request.
UNAUTHENTICATED = "unauthenticated"
#: Pass name: the seeded account's Bearer token is presented on every request.
AUTHENTICATED = "authenticated"

PASS_NAMES: tuple[str, ...] = (UNAUTHENTICATED, AUTHENTICATED)

#: The status the API's rate limiter answers with when the caller exceeds its
#: budget (the rate-limited problem URN).
RATE_LIMITED = 429

#: The share cap on the ``429`` allowance, in whole percent of the responses
#: recorded in the pass. CHOSEN FROM MEASUREMENT, not from taste.
#:
#: Measured on v0.3.334-rc1 (RC validation run 46744899769, the run that made
#: this allowance necessary):
#:
#: * authenticated pass: 5 of 9563 recorded responses were ``429`` = **0.05%**,
#:   spread over five analytics operations (concurrency, export, guardrails,
#:   query, scan), one ``429`` each;
#: * unauthenticated pass: 0 of 10285 recorded responses = **0.00%** (no
#:   credential, so the analytics budget is never reached).
#:
#: 5% is therefore ~95x the observed authenticated share: the sweep at ~3.5
#: requests/second can keep leaning on the allowance without approaching the cap,
#: while a limiter that fires on ordinary volume (one response in twenty) is far
#: outside what the observed load produces. It is deliberately well under the
#: 30% ceiling Duncan set, because a cap near 30% would let a badly-tuned limiter
#: through: a third of the sweep answering "slow down" is not a working limiter.
#:
#: The SAME number caps a single operation's share, so an endpoint throttled
#: disproportionately fails even while the pass-wide share looks small. That
#: judgement needs a minimum sample (:func:`minimum_share_sample`), otherwise one
#: ``429`` out of the six responses a thinly-fuzzed operation gets would read as
#: 16.7% and withdraw the allowance on sampling noise alone.
RATE_LIMIT_SHARE_CAP_PERCENT = 5


@dataclass(frozen=True, slots=True)
class SharedBudget:
    """A documented rate-limit budget that several operations draw on together.

    ``operations`` is an EXACT tuple of operation labels: membership is never
    inherited or pattern-matched, so a new operation must be added deliberately
    (and reviewed) before it stops being judged per operation.
    """

    name: str
    operations: tuple[str, ...]
    reason: str

    def covers(self, operation: str) -> bool:
        return operation in self.operations


#: Operations that share ONE rate-limit budget, so a 429 on any of them is the
#: budget answering rather than that endpoint being throttled on its own. The
#: per-operation share cap is NOT applied to a member of a shared budget (see
#: :func:`share_cap_findings`); the pass-wide cap still is.
#:
#: The analytics reads all call ``farna.core.analytics.service._rate_limited``,
#: a single per-organisation 60-requests/60-second window that every analytics
#: surface draws on. ``capacity`` and ``guardrails`` share it through the same
#: helper (``_rate_limited`` is imported by both modules), which is why they are
#: listed here even though only five of the six happened to answer 429 on
#: v0.3.334-rc2.
SHARED_RATE_LIMIT_BUDGETS: tuple[SharedBudget, ...] = (
    SharedBudget(
        name="analytics",
        operations=(
            "GET /api/v1/analytics/query",
            "GET /api/v1/analytics/concurrency",
            "GET /api/v1/analytics/capacity",
            "GET /api/v1/analytics/guardrails",
            "GET /api/v1/analytics/export",
            "GET /api/v1/analytics/scan",
        ),
        reason=(
            "These reads draw on ONE per-organisation analytics budget (the analytics "
            "service's 60-requests-per-60-second limiter, shared by every analytics "
            "surface), so a 429 on any of them is the SAME budget answering, not one "
            "endpoint throttled on its own. The sweep deliberately outruns that budget, "
            "so the 429s concentrate on whichever member it is currently fuzzing; that "
            "per-operation share measures fuzz interleaving, not endpoint health. Judged "
            "by the pass-wide share instead."
        ),
    ),
)

#: The operation label a finding about the WHOLE pass carries (no single
#: operation is responsible for a pass-wide share breach).
PASS_WIDE_OPERATION = "<all operations>"
#: The operation label a report line about the WHOLE pass carries.
PASS_WIDE_LABEL = "(all operations)"


class Verdict(StrEnum):
    """What the policy makes of one response."""

    EXPECTED = "expected"
    FINDING = "finding"


@dataclass(frozen=True, slots=True)
class Rule:
    """One row of the policy table.

    ``operations`` is ``None`` for a pass-wide expectation, or an EXACT tuple of
    operation labels for a route-specific allowance. There is no wildcard form:
    a route allowance must name every operation it covers, so a new route can
    never inherit an allowance by accident.

    ``credential_sent`` is ``None`` for an allowance that holds whether or not a
    credential was presented (a pre-auth route answers the same way either way).

    ``reason`` is rendered in the report and in a failure message, so a reader
    can always see WHY an expected status was expected.

    ``share_cap_percent`` makes the allowance CONDITIONAL: it holds only while
    the status stays at or below that share of the responses recorded in the
    pass (see :func:`share_allowance_summary`). ``None`` means unconditional.
    A capped rule must name the credential state it covers, because a finding
    the withdrawn allowance produces has to report which credential was in play.
    """

    pass_name: str
    credential_sent: bool | None
    status_codes: frozenset[int]
    operations: tuple[str, ...] | None
    reason: str
    share_cap_percent: int | None = None

    def covers(self, operation: str) -> bool:
        return self.operations is None or operation in self.operations

    def matches_credential(self, credential_sent: bool) -> bool:
        return self.credential_sent is None or self.credential_sent is credential_sent

    def describe_codes(self) -> str:
        return "/".join(str(code) for code in sorted(self.status_codes))

    def is_capped(self) -> bool:
        return self.share_cap_percent is not None


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

#: Operation labels (``<METHOD> <path template>``) of the org-scoped admin
#: reads. Each takes the target organisation from the ``org_id`` PATH
#: parameter, so a random id is a foreign-org request rather than a fuzz of the
#: product. :func:`org_scoped_target` rewrites them to the caller's own org.
ORG_SCOPED_OPERATIONS: tuple[str, ...] = (
    "GET /api/v1/admin/org/{org_id}/email-settings",
    "GET /api/v1/admin/orgs/{org_id}/guardrails/kill-switch",
    "GET /api/v1/admin/orgs/{org_id}/license",
)

#: The ONE operation the explicit foreign-org isolation probe asserts (403 for a
#: non-system org admin, 2xx for the same admin's own org). It is not swept: the
#: sweep's credential is a system admin, which legitimately reaches any org.
ISOLATION_PROBE_OPERATION = "GET /api/v1/admin/orgs/{org_id}/license"

#: Operations the sweep must NOT call, each with a reason. The workflow derives
#: its ``--exclude-path`` arguments from this table (``exclude-args``), passing
#: each operation's exact OpenAPI path template: Schemathesis 4.x's
#: ``--exclude-path`` is an exact match, so an exclusion is always exactly the
#: operation(s) named here.
EXCLUDED_OPERATIONS: tuple[tuple[str, str], ...] = (
    (
        "GET /api/v1/events",
        (
            "Server-sent-events stream: its body never completes, so a request/response "
            "sweep hangs on it (measured: one such scenario blocked for 4.5 hours locally)."
        ),
    ),
    # The four SSO sign-in entry points answer a browser redirect to the IdP (or
    # to the frontend login page with ?sso_error=). Schemathesis' HTTP transport
    # cannot return such a response un-followed: ``--max-redirects 0`` makes
    # requests raise TooManyRedirects ("Exceeded 0 redirects") instead of
    # returning the 3xx, so the case is recorded as a NETWORK ERROR and never
    # reaches any check (measured on v0.3.333-rc1, 4 such errors per pass). With
    # redirects followed, the target is the IdP host, which does not resolve on
    # this stack, so the case is a connection error again. Either way the leg
    # classifies nothing - so the honest form is an explicit exclusion naming the
    # navigation for what it is: a browser flow, not a read-model answer.
    (
        "GET /api/v1/auth/oidc/{provider}/login",
        "Browser-facing SSO navigation: 303 to the IdP (or the login page); the sweep cannot classify a redirect it must not follow (see the table comment).",
    ),
    (
        "GET /api/v1/auth/oidc/{provider}/callback",
        "Browser-facing SSO callback navigation: 303 to the IdP or the login page; classified by the redirect, not by a status the sweep can read.",
    ),
    (
        "GET /api/v1/auth/saml/login",
        "Browser-facing SAML sign-in redirect (303 to the IdP or the login page); excluded for the same measured reason as the OIDC navigations.",
    ),
    (
        "GET /api/v1/auth/saml/{provider_id}/login",
        "Browser-facing SAML sign-in redirect scoped to one provider (303); excluded for the same measured reason as the OIDC navigations.",
    ),
)

_SSO_METADATA_OPERATION = "GET /api/v1/auth/saml/metadata"
_SSO_METADATA_REASON = (
    "Documented pre-auth configuration signal, not input validation: the env-level SP "
    "metadata route answers 400 'SAML is not enabled' when no SAML provider is "
    "configured (deliberately the case on the disposable stack), and it answers that "
    "with or without a credential because it is a pre-auth route. The request is "
    "well-formed; the operator's feature is off. The provider-scoped sibling route "
    "answers 404 for the same state; that route's 404 is covered by the pre-auth 404 "
    "allowance (see _PREAUTH_404_OPERATIONS)."
)

#: The EXACT operations allowed to answer 404 with no credential. Each is a
#: documented ANONYMOUS / pre-auth route that resolves a resource (a slug, a
#: state, a primitive) before any credential is consulted, so a fuzzed
#: (non-existent) value is a genuine not-found rather than an authorisation
#: answer. This is deliberately an EXACT tuple, not a pass-wide row: a protected
#: route that regressed to a pre-auth 404 must still be a finding.
_PREAUTH_404_OPERATIONS: tuple[str, ...] = (
    "GET /api/v1/auth/org-login/{slug}",
    "GET /api/v1/auth/saml/{provider_id}/metadata",
    "GET /api/v1/mcp/oauth/consent/context",
    "GET /api/v1/registry/primitives/{slug}",
    "GET /api/v1/registry/pull/{slug}",
)
_PREAUTH_404_REASON = (
    "Pre-auth not-found lookup: this is a documented ANONYMOUS route that resolves a "
    "resource (an org slug, a SAML provider slug, an MCP OAuth consent state, or a "
    "registry primitive slug) before any credential is consulted, so a fuzzed "
    "(non-existent) value answers 404 rather than 401. This says 'no such resource', "
    "not 'authorised'; a 404 on ANY other operation without a credential stays a finding."
)

#: Operations behind the package's internal-preview gate. ``require_dev_mode``
#: raises 403 "This internal feature requires developer mode", so on an RC (dev
#: mode off) a 403 is the correct, documented refusal - not a role denial and not
#: a defect. Every read of the lifecycle-map surface is gated this way.
_DEV_MODE_READ_OPERATIONS: tuple[str, ...] = (
    "GET /api/v1/lifecycle-maps",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/export",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/journeys",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/journeys/{kind}/{ref}",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/versions",
    "GET /api/v1/lifecycle-maps/{lifecycle_map_id}/versions/{version}",
)
_DEV_MODE_REASON = (
    "Documented internal-preview gate, not a role denial: every lifecycle-map read is "
    "guarded by require_in_dev_operator(require_dev_mode=True), which answers 403 "
    "'This internal feature requires developer mode' on a deployment with developer "
    "mode off - deliberately the case for the RC. The refusal is identical for any "
    "credential, including the system-admin one this sweep presents, so it says "
    "nothing about the product; a 403 on ANY other operation stays a finding."
)

#: THE policy. Ordered so that route-specific allowances are consulted before the
#: pass-wide rows (the reason rendered for an expected status is then the
#: specific one). Widening a row to make a run green is exactly what FAR-2800
#: forbids; every change here is a reviewed test change (see
#: ``backend/tests/unit/scripts/test_rc_fuzz_policy.py``).

#: Reason for the share-capped 429 allowance, authenticated pass. States what is
#: true (the limiter is working) and what is proven (the measured share on the RC
#: that made the allowance necessary), and names the cap the allowance is bound to.
_RATE_LIMIT_REASON_AUTHENTICATED = (
    "The limiter is answering correctly, not failing: this sweep issues many requests per second, far "
    "faster than the analytics budget the API enforces (60 requests per organisation per 60-second window, "
    "shared by every analytics surface), so the limiter answers 429 instead of serving the query. "
    f"Expected ONLY while 429 stays at or below {RATE_LIMIT_SHARE_CAP_PERCENT}% of this pass's recorded "
    f"responses. The per-operation {RATE_LIMIT_SHARE_CAP_PERCENT}% cap is applied only to operations outside "
    "a declared shared budget: the analytics reads share ONE budget, so their per-operation share tracks "
    "fuzz interleaving rather than endpoint health and is judged by the pass-wide share alone (see the "
    "report). Measured: v0.3.334-rc2 recorded 280 429s in 10353 responses (2.70%) in total but 17-82 on each "
    "of five sharing analytics operations, while v0.3.334-rc1 recorded the same five operations with one 429 "
    "each (5 429s in 9563 recorded responses, 0.05%) - the limiter and the analytics code did not change "
    "between the two. Above an applicable cap the "
    "allowance is WITHDRAWN and every 429 is a finding, so a limiter that trips on ordinary volume, or one "
    "dedicated-budget endpoint throttled disproportionately, still fails."
)

#: Reason for the same allowance in the unauthenticated pass. No credential is
#: presented there, so the budget that can fire is the client-keyed one; the cap
#: is identical so the allowance can never be leaned on harder in one pass.
_RATE_LIMIT_REASON_UNAUTHENTICATED = (
    "Same allowance, same cap, for the same reason: the sweep issues requests faster than the API's budgets, "
    "and 429 says the limiter answered. No credential is presented in this pass, so the budget that can fire "
    "is the client-keyed one (the anonymous GET rules answer 429 at 60 requests per minute per client). "
    f"Expected ONLY while 429 stays at or below {RATE_LIMIT_SHARE_CAP_PERCENT}% of this pass's recorded "
    "responses; measured on v0.3.334-rc1: 0 of 10285 (0.00%). Above the cap every 429 is a finding."
)

#: The status the transport layer answers when a request line is longer than the
#: server will read (nginx's "Request-URI Too Large").
URI_TOO_LONG = 414

#: Why ``414`` is expected. It is NOT a route answer: the all-in-one image the RC
#: fuzz stack boots serves the API behind nginx
#: (``deploy/nginx/all-in-one.conf``: ``location /api/ { proxy_pass
#: http://127.0.0.1:8000; }``; the compose publishes ``${PORT}:80`` and the fuzz
#: targets that published port), so an over-long request line - which Schemathesis
#: generates for a numeric query parameter - is rejected by nginx with ``414``
#: before the request is proxied to uvicorn. The application never sees it, so no
#: route-level bound can turn it into a ``400``/``422`` (the timeseries route's
#: own ``metric_name`` ``max_length`` would answer ``422`` only if it were
#: reached). uvicorn/h11 does not emit ``414`` either: it answers ``400`` for an
#: over-long incomplete request (``uvicorn/protocols/http/h11_impl.py`` catches
#: ``h11.RemoteProtocolError`` and calls ``send_400_response``). A ``414`` is
#: therefore always the transport enforcing a bounded input, in every pass and
#: credential state; it cannot be a ``5xx`` or an auth answer, and both stay hard
#: findings before the table is consulted.
_URI_TOO_LONG_REASON = (
    "Bounded-input rejection at the transport layer, not a route answer: the all-in-one image "
    "serves the API behind nginx, which answers 414 'Request-URI Too Large' when a request line "
    "exceeds its header buffer, before the request is proxied to uvicorn. The application never "
    "sees such a request, so no route-level bound can change the status (a route's own query "
    "validation would answer 422 if it were reached), and uvicorn/h11 does not emit 414 either "
    "(it answers 400 for an over-long incomplete request). RFC 9110 defines 414 "
    "(URI Too Long) as a valid response. A 414 is therefore always the "
    "transport enforcing a bounded input, in every pass and credential state; it cannot mask a "
    "5xx or a 401 with the credential presented, which stay hard findings before this table."
)

RULES: tuple[Rule, ...] = (
    # -- Transport-level bounded-input rejection (credential-independent) ------
    # 414 is not a product answer and is not route-specific: it is emitted before
    # routing whenever the request line is too long, so it is expected for EVERY
    # operation in EVERY credential state (unlike the route allowances below,
    # which must name the operations they cover because those statuses can hide a
    # real defect).
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=None,
        status_codes=frozenset({URI_TOO_LONG}),
        operations=None,
        reason=_URI_TOO_LONG_REASON,
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=None,
        status_codes=frozenset({URI_TOO_LONG}),
        operations=None,
        reason=_URI_TOO_LONG_REASON,
    ),
    # -- Route-specific allowances --------------------------------------------
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=None,
        status_codes=frozenset({400}),
        operations=(_SSO_METADATA_OPERATION,),
        reason=_SSO_METADATA_REASON,
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=None,
        status_codes=frozenset({400}),
        operations=(_SSO_METADATA_OPERATION,),
        reason=_SSO_METADATA_REASON,
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=None,
        status_codes=frozenset({403}),
        operations=_DEV_MODE_READ_OPERATIONS,
        reason=_DEV_MODE_REASON,
    ),
    # -- No credential presented (either pass) --------------------------------
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({401}),
        operations=None,
        reason="Request carried no credential, so 'not authenticated' is the correct refusal.",
    ),
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({402}),
        operations=None,
        reason="The plan/entitlement gate answers instead of the handler; the seeded organisation has no paid entitlement.",
    ),
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({404}),
        operations=_PREAUTH_404_OPERATIONS,
        reason=_PREAUTH_404_REASON,
    ),
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({422}),
        operations=None,
        reason=(
            "Expected-for-now, ORDERING wart: FastAPI validates the path and query "
            "before the route's auth dependency runs, so a malformed request is refused "
            "as unprocessable instead of 401. Rebuilding the auth ordering is a separate "
            "ticket (see FAR-2800's notes); until then the 422-without-credential answer "
            "is recorded here rather than reported as a defect."
        ),
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({401}),
        operations=None,
        reason=(
            "The coverage phase deliberately emits a MISSING_PARAMETER probe for the "
            "required Authorization header; such a request was not authenticated, so 401 "
            "is the correct answer. A 401 WITH the token presented stays a finding."
        ),
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({402}),
        operations=None,
        reason="Same plan/entitlement gate as 401 above: the request never authenticated, so the gate answers.",
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({404}),
        operations=_PREAUTH_404_OPERATIONS,
        reason=_PREAUTH_404_REASON,
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({422}),
        operations=None,
        reason="Same pre-auth validation ordering as 401 above: the schema rejected the request before auth ran.",
    ),
    Rule(
        pass_name=UNAUTHENTICATED,
        credential_sent=False,
        status_codes=frozenset({RATE_LIMITED}),
        operations=None,
        reason=_RATE_LIMIT_REASON_UNAUTHENTICATED,
        share_cap_percent=RATE_LIMIT_SHARE_CAP_PERCENT,
    ),
    # -- The seeded token presented -------------------------------------------
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=True,
        status_codes=frozenset({RATE_LIMITED}),
        operations=None,
        reason=_RATE_LIMIT_REASON_AUTHENTICATED,
        share_cap_percent=RATE_LIMIT_SHARE_CAP_PERCENT,
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=True,
        status_codes=frozenset({402}),
        operations=None,
        reason="The plan gate is not an authentication answer: a paid feature refusing an unentitled org is expected.",
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=True,
        status_codes=frozenset({404}),
        operations=None,
        reason="The sweep generates resource identifiers that do not exist; 'not found' is the correct answer.",
    ),
    Rule(
        pass_name=AUTHENTICATED,
        credential_sent=True,
        status_codes=frozenset({422}),
        operations=None,
        reason=(
            "The sweep generates malformed input; 422 is the documented rejection. "
            "Negative/positive data acceptance still judge whether the rejection was "
            "appropriate, so allowing the status loses no signal."
        ),
    ),
)

#: Replacement written over a secret found in an evidence file.
REDACTED = "[REDACTED]"
CREDENTIAL_PRESENTED = "credential presented"
NO_CREDENTIAL = "no credential"

#: Environment variable the `scrub` subcommand reads the secret from.
SECRET_ENV_VAR = "FUZZ_JWT"

#: Environment variable carrying the seeded credential's own organisation id.
ORG_ID_ENV_VAR = "RC_FUZZ_ORG_ID"


@dataclass(frozen=True, slots=True)
class Finding:
    """One distinct finding: an operation, a status, and the credential state.

    ``detail`` carries the policy's own sentence for a finding that is not a
    single misclassified response - today only a withdrawn share-capped
    allowance, whose message must name the cap and the measured share. It is
    ``None`` for a per-response finding, where the operation, status and
    credential state say everything there is to say.
    """

    operation: str
    status_code: int
    credential_sent: bool
    count: int = 1
    detail: str | None = None

    def describe(self) -> str:
        credential = CREDENTIAL_PRESENTED if self.credential_sent else NO_CREDENTIAL
        described = f"{self.status_code}  {self.operation}  ({credential}) x{self.count}"
        return f"{described}  - {self.detail}" if self.detail else described


@dataclass(frozen=True, slots=True)
class AllowanceHit:
    """One distinct route-specific allowance the run leaned on."""

    operation: str
    status_code: int
    credential_sent: bool
    reason: str
    count: int = 1

    def describe(self) -> str:
        credential = CREDENTIAL_PRESENTED if self.credential_sent else NO_CREDENTIAL
        return f"{self.status_code}  {self.operation}  ({credential}) x{self.count}  - {self.reason}"


@dataclass(frozen=True, slots=True)
class OperationShare:
    """How much of ONE operation's traffic a conditional allowance covered."""

    operation: str
    matched: int
    total: int

    def share_percent(self) -> float:
        return 100.0 * self.matched / self.total if self.total else 0.0

    def is_judged(self, minimum_sample: int) -> bool:
        """Whether this operation has enough responses for its share to mean anything."""
        return self.total >= minimum_sample

    def exceeds_cap(self, cap_percent: int) -> bool:
        """Exact integer comparison: ``matched / total > cap / 100``.

        Integer arithmetic so the boundary (exactly ``cap`` percent) cannot flip
        on a float rounding error.
        """
        return self.matched * 100 > cap_percent * self.total


@dataclass(frozen=True, slots=True)
class ShareAllowance:
    """How much of a pass's traffic ONE conditional allowance covered.

    One row per share-capped rule of the pass, whether or not it was used, so the
    report can state the cap even on a pass that never saw the status.
    """

    status_codes: frozenset[int]
    credential_sent: bool
    cap_percent: int
    reason: str
    matched: int
    total: int
    operations: tuple[OperationShare, ...] = ()

    def minimum_operation_sample(self) -> int:
        return minimum_share_sample(self.cap_percent)

    def share_percent(self) -> float:
        return 100.0 * self.matched / self.total if self.total else 0.0

    def exceeds_cap(self) -> bool:
        """Exact integer comparison of the pass-wide share against the cap."""
        return self.matched * 100 > self.cap_percent * self.total

    def describe(self) -> str:
        credential = CREDENTIAL_PRESENTED if self.credential_sent else NO_CREDENTIAL
        codes = "/".join(str(code) for code in sorted(self.status_codes))
        outcome = f"ABOVE the {self.cap_percent}% cap" if self.exceeds_cap() else f"within the {self.cap_percent}% cap"
        return f"{codes}  {PASS_WIDE_LABEL}  ({credential}): {self.matched} of {self.total} recorded responses ({self.share_percent():.2f}%) - {outcome}"


def minimum_share_sample(cap_percent: int) -> int:
    """The smallest number of responses in which ONE match can reach ``cap_percent``.

    Below that sample a single matched response reads as a share larger than the
    cap purely because the denominator is tiny (one 429 out of six responses is
    16.7%), so an operation with fewer responses is not judged - the report says
    so for each one. The floor is DERIVED from the cap rather than chosen
    separately: ``ceil(100 / cap)``, i.e. 20 responses for a 5% cap.
    """
    if cap_percent <= 0 or cap_percent > 100:
        raise ValueError(f"a share cap must be between 1 and 100 percent, got {cap_percent}")
    return -(-100 // cap_percent)


def capped_rules(pass_name: str) -> tuple[Rule, ...]:
    """The share-capped rows of one pass, in table order."""
    return tuple(rule for rule in RULES if rule.pass_name == pass_name and rule.is_capped())


def shared_budget_for(operation: str) -> SharedBudget | None:
    """The declared shared rate-limit budget ``operation`` draws on, if any.

    A member of a shared budget is not judged by its own per-operation 429 share
    (see :func:`share_cap_findings`); the pass-wide share judges the budget.
    """
    for budget in SHARED_RATE_LIMIT_BUDGETS:
        if budget.covers(operation):
            return budget
    return None


def share_allowance_summary(pass_name: str, responses: Mapping[tuple[str, int, bool], int]) -> tuple[ShareAllowance, ...]:
    """Measure every share-capped allowance of ``pass_name`` against the pass's responses.

    ``responses`` maps ``(operation, status_code, credential_sent)`` to the number
    of recorded responses with that shape - the same data the status tally is
    built from, kept at full resolution so a pass-wide share and a per-operation
    share are the SAME arithmetic over the same denominators.

    Returns one :class:`ShareAllowance` per capped rule of the pass, in table
    order, including a rule the pass never used (``matched`` 0) so the report can
    state the cap a green pass leaned on without leaning on it at all.
    """
    total = sum(responses.values())
    per_operation_total: dict[str, int] = {}
    for (operation, _status, _credential), count in responses.items():
        per_operation_total[operation] = per_operation_total.get(operation, 0) + count
    allowances: list[ShareAllowance] = []
    for rule in capped_rules(pass_name):
        if rule.credential_sent is None:
            raise ValueError(f"the share-capped rule for {rule.describe_codes()} must name the credential state it covers")
        cap_percent = rule.share_cap_percent
        if cap_percent is None:  # unreachable through capped_rules(); stated so the type narrowing is a real check
            raise ValueError(f"the rule for {rule.describe_codes()} is not share-capped")
        matched_by_operation: dict[str, int] = {}
        for (operation, status_code, credential_sent), count in responses.items():
            if status_code in rule.status_codes and rule.matches_credential(credential_sent):
                matched_by_operation[operation] = matched_by_operation.get(operation, 0) + count
        operations = tuple(
            OperationShare(operation=operation, matched=matched, total=per_operation_total[operation]) for operation, matched in sorted(matched_by_operation.items())
        )
        allowances.append(
            ShareAllowance(
                status_codes=rule.status_codes,
                credential_sent=bool(rule.credential_sent),
                cap_percent=cap_percent,
                reason=rule.reason,
                matched=sum(matched_by_operation.values()),
                total=total,
                operations=operations,
            )
        )
    return tuple(allowances)


def share_cap_findings(allowances: Sequence[ShareAllowance]) -> list[Finding]:
    """The findings a WITHDRAWN share-capped allowance produces (FAR-2957).

    Nothing here when every allowance stayed within its cap. Above the cap the
    pass-wide share is a finding, and so is every operation whose own share is
    over the cap once it has at least :func:`minimum_share_sample` responses - so
    a limiter that trips on ordinary volume and a single dedicated-budget
    endpoint throttled disproportionately both fail, even though neither looks
    like a defect on any one response.

    An operation in a declared shared budget is deliberately NOT judged by its
    own share (FAR-2996). Its 429s are the SAME budget the other members draw
    on answering whoever the sweep is currently fuzzing, so the per-operation
    share measures fuzz interleaving rather than endpoint health; the pass-wide
    share (which includes this operation's 429s) remains the guard. A 429 on an
    operation outside every declared shared budget is still judged per
    operation, so the guard is not lost.
    """
    findings: list[Finding] = []
    for allowance in allowances:
        codes = "/".join(str(code) for code in sorted(allowance.status_codes))
        if allowance.exceeds_cap():
            findings.append(
                Finding(
                    operation=PASS_WIDE_OPERATION,
                    status_code=min(allowance.status_codes),
                    credential_sent=allowance.credential_sent,
                    count=allowance.matched,
                    detail=(
                        f"{codes} accounted for {allowance.matched} of {allowance.total} recorded responses in this pass "
                        f"({allowance.share_percent():.2f}%), above the {allowance.cap_percent}% share cap the "
                        f"{codes} allowance states - the allowance is withdrawn, so every {codes} is a finding."
                    ),
                )
            )
        minimum_sample = allowance.minimum_operation_sample()
        for operation in allowance.operations:
            if shared_budget_for(operation.operation) is not None:
                continue
            if not operation.is_judged(minimum_sample) or not operation.exceeds_cap(allowance.cap_percent):
                continue
            findings.append(
                Finding(
                    operation=operation.operation,
                    status_code=min(allowance.status_codes),
                    credential_sent=allowance.credential_sent,
                    count=operation.matched,
                    detail=(
                        f"{codes} accounted for {operation.matched} of this operation's {operation.total} recorded responses "
                        f"({operation.share_percent():.2f}%), above the {allowance.cap_percent}% share cap the {codes} allowance "
                        f"states for a single operation with at least {minimum_sample} recorded responses - throttled disproportionately."
                    ),
                )
            )
    return findings


def matching_rule(pass_name: str, status_code: int, *, credential_sent: bool, operation: str) -> Rule | None:
    """The first rule that explains this response, or ``None`` for a finding."""
    for rule in RULES:
        if rule.pass_name != pass_name or not rule.matches_credential(credential_sent):
            continue
        if status_code not in rule.status_codes:
            continue
        if not rule.covers(operation):
            continue
        return rule
    return None


def expected_status_codes(pass_name: str, *, credential_sent: bool) -> frozenset[int]:
    """Every status the UNCONDITIONAL pass-wide rows expect, for the failure message.

    A share-capped row is excluded: it is expected only while the pass stays
    within its cap, so naming it as an expectation would promise something the
    policy does not promise. Its cap and its measured share are reported
    separately (:func:`render_report`).
    """
    codes: set[int] = set()
    for rule in RULES:
        if rule.pass_name == pass_name and rule.matches_credential(credential_sent) and rule.operations is None and not rule.is_capped():
            codes.update(rule.status_codes)
    return frozenset(codes)


def route_allowances() -> tuple[Rule, ...]:
    """The route-specific rows, in table order (used by the report and tests)."""
    return tuple(rule for rule in RULES if rule.operations is not None)


def credential_matches(presented: str, token: str) -> bool:
    """Whether a request's ``Authorization`` header carried exactly ``token``.

    Compared as BYTES, not as ``str``: ``hmac.compare_digest`` refuses two
    ``str`` arguments that contain non-ASCII characters ("comparing strings with
    non-ASCII characters is not supported"), and the sweep rewrites the header
    with arbitrary values - so the string form raised a ``TypeError`` out of the
    check and left ~243 cases per pass UNCLASSIFIED (measured on
    v0.3.333-rc1). A non-ASCII header is simply not the seeded credential.
    ``backslashreplace`` cannot raise, so a lone surrogate in a fuzzed value is
    handled too.
    """
    if not presented or not token:
        return False
    return hmac.compare_digest(
        presented.encode("utf-8", "backslashreplace"),
        f"Bearer {token}".encode("utf-8", "backslashreplace"),
    )


def classify(pass_name: str, status_code: int, *, credential_sent: bool, operation: str = "") -> Verdict:
    """Classify one response of one pass.

    Raises ``ValueError`` for an unknown pass and for a credential reported in the
    unauthenticated pass - both mean the caller has mixed the two passes up, and a
    silent default would hide exactly that mistake.

    Enforces the two invariants that must hold whatever the table says: a 5xx is
    always a finding, and a 401 with the credential presented is always a finding.
    """
    if pass_name not in PASS_NAMES:
        raise ValueError(f"unknown fuzz pass {pass_name!r}; expected one of {PASS_NAMES}")
    if pass_name == UNAUTHENTICATED and credential_sent:
        raise ValueError("the unauthenticated pass must never carry a credential")
    if 200 <= status_code < 300:
        return Verdict.EXPECTED
    if 500 <= status_code < 600:
        return Verdict.FINDING
    if status_code == 401 and credential_sent:
        return Verdict.FINDING
    return Verdict.EXPECTED if matching_rule(pass_name, status_code, credential_sent=credential_sent, operation=operation) else Verdict.FINDING


def finding_explanation(pass_name: str, status_code: int, *, credential_sent: bool, operation: str) -> str:
    """Why a response is a finding, naming the allowance that would have covered it."""
    credential = "the seeded credential was presented" if credential_sent else "no credential was presented"
    if 500 <= status_code < 600:
        detail = "A 5xx is always a finding: the policy never allows a server error in either pass."
    elif status_code == 401 and credential_sent:
        detail = "A 401 with the credential presented is always a finding: a valid credential was rejected."
    elif status_code == 403:
        detail = "No rule names this operation for 403. The fuzz credential is a system admin, so a 403 means either the fixture regressed or a legitimate system admin was denied."
    else:
        expected = expected_status_codes(pass_name, credential_sent=credential_sent)
        allowed = "/".join(str(code) for code in sorted(expected)) or "(none)"
        detail = f"The pass-wide expectation for this credential state is {allowed}, and no route-specific allowance names this operation."
    return f"{operation} answered {status_code} in the {pass_name} pass and {credential}. {detail}"


def org_scoped_target(operation: str, own_org_id: str) -> str | None:
    """Return the ``org_id`` an org-scoped operation must be sent with, if any.

    ``None`` when the operation is not org-scoped. Raises ``ValueError`` when an
    org-scoped operation is reached with no own-org id configured - a mis-wired
    fixture must fail loudly rather than silently fuzz a foreign organisation.
    """
    if operation not in ORG_SCOPED_OPERATIONS:
        return None
    if not own_org_id:
        raise ValueError(f"{operation} is org-scoped but no own organisation id is configured ({ORG_ID_ENV_VAR})")
    return own_org_id


def _render_share_section(pass_name: str, shares: Sequence[ShareAllowance]) -> list[str]:
    """The report's share-capped-allowance section (FAR-2957).

    Always states the cap, so a green run shows what the allowance was and - when
    it was used - which operations produced the status and their share, exactly as
    the route-specific allowances section shows which allowance was leaned on.
    """
    capped = capped_rules(pass_name)
    if not capped:
        return ["Conditional allowances under a share cap: none (this pass has no share-capped rule)"]
    lines = ["Conditional allowances under a share cap (above it the allowance is withdrawn and every such status is a finding):"]
    if not shares:
        lines.append("  (none relied on: no share-capped allowance was measured for this pass)")
        return lines
    for share in shares:
        lines.append(f"  {share.describe()}")
        minimum_sample = share.minimum_operation_sample()
        for operation in share.operations:
            codes = "/".join(str(code) for code in sorted(share.status_codes))
            budget = shared_budget_for(operation.operation)
            if budget is not None:
                lines.append(
                    f"    {codes}  {operation.operation}: {operation.matched} of {operation.total} "
                    f"({operation.share_percent():.2f}%) - shared '{budget.name}' budget: judged by the "
                    "pass-wide share, not per operation"
                )
                continue
            judged = operation.is_judged(minimum_sample)
            outcome = (
                ("ABOVE the cap" if operation.exceeds_cap(share.cap_percent) else "within the cap")
                if judged
                else f"not judged: fewer than the {minimum_sample}-response minimum sample"
            )
            lines.append(f"    {codes}  {operation.operation}: {operation.matched} of {operation.total} ({operation.share_percent():.2f}%) - {outcome}")
        lines.append(f"  reason: {share.reason}")
    return lines


def render_report(
    pass_name: str,
    findings: Sequence[Finding],
    status_tally: Mapping[int, int],
    allowances: Sequence[AllowanceHit] = (),
    shares: Sequence[ShareAllowance] = (),
) -> str:
    """Render the per-pass failure report (the artefact, and the CI log entry)."""
    lines = [
        f"RC validation fuzz - pass: {pass_name}",
        "",
        "Policy: 2xx never a finding; 5xx and a 401 with the credential presented always are;",
        "every other status must be named by a rule in scripts/rc_fuzz_policy.py RULES, and every",
        "rule carries the reason shown below.",
        "",
    ]
    if findings:
        lines.append(f"Distinct findings: {len(findings)}")
        ordered = sorted(findings, key=lambda item: (item.operation, item.status_code, item.credential_sent))
        lines.extend(f"  {finding.describe()}" for finding in ordered)
        lines.append("")
        lines.append("Result: FINDINGS")
    else:
        lines.extend(["Distinct findings: 0", "", "Result: CLEAN"])
    lines.append("")
    if allowances:
        lines.append("Route-specific allowances this run relied on (each with its reason):")
        lines.extend(f"  {allowance.describe()}" for allowance in sorted(allowances, key=lambda item: (item.operation, item.status_code)))
    else:
        lines.append("Route-specific allowances this run relied on: none")
    lines.append("")
    lines.extend(_render_share_section(pass_name, shares))
    lines.append("")
    lines.append("Status tally (every recorded response):")
    if status_tally:
        for status_code, count in sorted(status_tally.items()):
            lines.append(f"  {status_code}: {count}")
    else:
        lines.append("  (no responses recorded)")
    return "\n".join(lines) + "\n"


def share_allowance_payload(allowance: ShareAllowance) -> dict[str, object]:
    """The machine-readable form of one share-capped allowance's measurement."""
    return {
        "status_codes": sorted(allowance.status_codes),
        "credential_sent": allowance.credential_sent,
        "cap_percent": allowance.cap_percent,
        "reason": allowance.reason,
        "matched": allowance.matched,
        "total": allowance.total,
        "operations": [{"operation": operation.operation, "matched": operation.matched, "total": operation.total} for operation in allowance.operations],
    }


def _payload_int(value: object) -> int:
    """Coerce one JSON scalar to ``int``; 0 for anything that is not a whole number.

    The findings JSON is written by this module and re-read by the ``report``
    command, so the shapes are ours - but a hand-edited or truncated artefact must
    not raise a ``TypeError`` out of the gate and hide the verdict.
    """
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return 0
    return 0


def share_allowance_from_payload(item: Mapping[str, object]) -> ShareAllowance:
    """Rebuild a :class:`ShareAllowance` from :func:`share_allowance_payload` output."""
    raw_operations = item.get("operations")
    operations: list[OperationShare] = []
    for entry in raw_operations if isinstance(raw_operations, list) else ():
        if not isinstance(entry, Mapping):
            continue
        operations.append(OperationShare(operation=str(entry.get("operation") or ""), matched=_payload_int(entry.get("matched")), total=_payload_int(entry.get("total"))))
    raw_codes = item.get("status_codes")
    codes = [code for code in (_payload_int(value) for value in (raw_codes if isinstance(raw_codes, list) else ())) if code]
    return ShareAllowance(
        status_codes=frozenset(codes),
        credential_sent=bool(item.get("credential_sent")),
        cap_percent=_payload_int(item.get("cap_percent")),
        reason=str(item.get("reason") or ""),
        matched=_payload_int(item.get("matched")),
        total=_payload_int(item.get("total")),
        operations=tuple(operations),
    )


def findings_payload(
    pass_name: str,
    findings: Iterable[Finding],
    status_tally: Mapping[int, int],
    allowances: Iterable[AllowanceHit] = (),
    shares: Iterable[ShareAllowance] = (),
) -> dict[str, object]:
    """Machine-readable form of the same report, for the uploaded artefact."""
    rendered_findings: list[dict[str, object]] = []
    for finding in sorted(findings, key=lambda item: (item.operation, item.status_code, item.credential_sent)):
        entry: dict[str, object] = {
            "operation": finding.operation,
            "status_code": finding.status_code,
            "credential_sent": finding.credential_sent,
            "count": finding.count,
        }
        if finding.detail:
            entry["detail"] = finding.detail
        rendered_findings.append(entry)
    return {
        "pass": pass_name,
        "findings": rendered_findings,
        "route_allowances": [
            {
                "operation": allowance.operation,
                "status_code": allowance.status_code,
                "credential_sent": allowance.credential_sent,
                "reason": allowance.reason,
                "count": allowance.count,
            }
            for allowance in sorted(allowances, key=lambda item: (item.operation, item.status_code))
        ],
        "share_allowances": [share_allowance_payload(allowance) for allowance in shares],
        "status_tally": {str(status_code): count for status_code, count in sorted(status_tally.items())},
    }


# ---------------------------------------------------------------------------
# Credential scrubbing
# ---------------------------------------------------------------------------


def scrub_text(text: str, secret: str) -> tuple[str, int]:
    """Replace every occurrence of ``secret`` in ``text``; return the text and the count."""
    if not secret:
        raise ValueError("refusing to scrub with an empty secret - it would prove nothing")
    occurrences = text.count(secret)
    if not occurrences:
        return text, 0
    return text.replace(secret, REDACTED), occurrences


def _evidence_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def scrub_tree(root: Path, secret: str) -> list[Path]:
    """Scrub every file under ``root``; return the paths that were rewritten.

    Files are read and written as bytes so a binary artefact cannot be corrupted
    by a decode/encode round trip.
    """
    if not secret:
        raise ValueError("refusing to scrub with an empty secret - it would prove nothing")
    needle = secret.encode("utf-8")
    rewritten: list[Path] = []
    for path in _evidence_files(root):
        payload = path.read_bytes()
        if needle not in payload:
            continue
        path.write_bytes(payload.replace(needle, REDACTED.encode("utf-8")))
        rewritten.append(path)
    return rewritten


def leaked_paths(root: Path, secret: str) -> list[Path]:
    """Return every file under ``root`` that still contains ``secret``."""
    if not secret:
        raise ValueError("refusing to scan with an empty secret - a clean result would prove nothing")
    needle = secret.encode("utf-8")
    return [path for path in _evidence_files(root) if needle in path.read_bytes()]


def _scrub_command(evidence_dir: Path) -> int:
    secret = os.environ.get(SECRET_ENV_VAR, "")
    if not evidence_dir.is_dir():
        if not secret:
            print(f"no evidence directory at {evidence_dir} and no {SECRET_ENV_VAR}; nothing to scrub")
            return 0
        print(f"no evidence directory at {evidence_dir}; nothing to scrub")
        return 0
    if not secret:
        print(
            f"::error::{SECRET_ENV_VAR} is empty but evidence exists at {evidence_dir} - the credential cannot be proven absent from the artefacts, so this is a failure.",
            file=sys.stderr,
        )
        return 2
    rewritten = scrub_tree(evidence_dir, secret)
    for path in rewritten:
        print(f"scrubbed the credential from {path}")
    leaks = leaked_paths(evidence_dir, secret)
    if leaks:
        for path in leaks:
            print(f"::error::the credential is still present in {path}", file=sys.stderr)
        return 1
    print(f"credential scrub complete: {len(rewritten)} file(s) rewritten, 0 leak(s) remaining")
    return 0


def _unverifiable_verdict(findings_path: Path, reason: str) -> int:
    """Fail the gate closed when the findings artefact cannot be trusted.

    The verdict is only meaningful if the artefact is the one the extension wrote.
    An unreadable file, invalid JSON, or a payload that does not carry the
    ``findings`` list is an UNVERIFIABLE state, not a clean pass: a missing or
    truncated artefact must never read as "no findings" and let the RC through
    (FAR-3006). Returns the process exit code so ``report`` fails the step.
    """
    print(
        f"::error::the fuzz findings at {findings_path} are unverifiable ({reason}); the pass has no trustworthy verdict, so it fails closed.",
        file=sys.stderr,
    )
    return 2


def _render_command(pass_name: str, findings_path: Path) -> int:
    """Print the report from a findings JSON (used to re-render without the run).

    ``findings_path`` is the ``--findings`` CLI argument, a path the operator (or a
    workflow step) chooses explicitly - it is not untrusted input from any request.
    A caller who can pass this argument can already read that path directly, so
    Sonar's S8707 path-traversal taint flow is a false positive here. Same
    convention as ``scripts/provider_contract_probe_report.py``.

    The artefact is the extension's own output, so a shape that does not match it
    is a broken/absent verdict rather than an empty one. Only a payload carrying a
    ``findings`` LIST may be rendered as CLEAN; every other unverifiable state
    fails closed (FAR-3006) instead of silently passing the gate.
    """
    try:
        raw = findings_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        return _unverifiable_verdict(findings_path, f"cannot read the file: {exc}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _unverifiable_verdict(findings_path, f"not valid JSON: {exc}")
    if not isinstance(payload, Mapping) or not isinstance(payload.get("findings"), list):
        return _unverifiable_verdict(findings_path, "no 'findings' list in the payload")
    findings = [Finding(**item) for item in payload["findings"]]
    allowances = [AllowanceHit(**item) for item in payload.get("route_allowances", [])]
    shares = [share_allowance_from_payload(item) for item in payload.get("share_allowances", []) if isinstance(item, Mapping)]
    tally = {int(code): count for code, count in (payload.get("status_tally") or {}).items()}
    report = render_report(pass_name, findings, tally, allowances, shares)
    sys.stdout.write(report)
    return 0 if not findings else 1


def _operation_path(operation: str) -> str:
    """Turn an operation label into the exact OpenAPI path template.

    ``GET /api/v1/auth/oidc/{provider}/login`` becomes
    ``/api/v1/auth/oidc/{provider}/login``. Schemathesis 4.x's ``--exclude-path``
    is an EXACT match on the path template (``--exclude-path-regex`` is the regex
    form), so the template must be passed verbatim: wrapping it in ``^...$``
    matched nothing, left the SSE stream in the sweep, and hung the run (measured
    locally for 50+ minutes). A wildcard character is refused outright so an
    exclusion can never widen beyond the operation named in the table.
    """
    method, _, path = operation.partition(" ")
    if not path or method != "GET":
        raise ValueError(f"{operation!r} is not a 'GET <path>' operation label")
    if "*" in path or "?" in path:
        raise ValueError(f"{operation!r} uses a wildcard; exclusions must name exact path templates")
    return path


def exclude_args() -> list[str]:
    """The ``--exclude-path`` arguments derived from :data:`EXCLUDED_OPERATIONS`.

    One argument per line so a shell can read them into an array with ``mapfile``
    without quoting games. Each entry is an operation label and becomes its exact
    path template (see :func:`_operation_path`). A bare exclusion tuple is a
    failure, not an omission: every entry must carry a reason.
    """
    args: list[str] = []
    for operation, reason in EXCLUDED_OPERATIONS:
        if not reason or not reason.strip():
            raise ValueError(f"excluded operation {operation!r} has no reason")
        args.extend(("--exclude-path", _operation_path(operation)))
    return args


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RC validation fuzz status policy helpers")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scrub = subparsers.add_parser("scrub", help="scrub the credential out of an evidence tree and prove it is gone")
    scrub.add_argument("--evidence-dir", required=True, type=Path)

    render = subparsers.add_parser("report", help="render a report from a findings JSON file")
    render.add_argument("--pass-name", required=True, choices=PASS_NAMES)
    render.add_argument("--findings", required=True, type=Path)

    subparsers.add_parser("exclude-args", help="print the --exclude-path arguments the sweep must carry")

    args = parser.parse_args(argv)
    if args.command == "scrub":
        return _scrub_command(args.evidence_dir)
    if args.command == "exclude-args":
        for value in exclude_args():
            print(value)
        return 0
    return _render_command(args.pass_name, args.findings)


if __name__ == "__main__":
    sys.exit(main())
