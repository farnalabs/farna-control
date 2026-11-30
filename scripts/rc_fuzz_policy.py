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
    """

    pass_name: str
    credential_sent: bool | None
    status_codes: frozenset[int]
    operations: tuple[str, ...] | None
    reason: str

    def covers(self, operation: str) -> bool:
        return self.operations is None or operation in self.operations

    def matches_credential(self, credential_sent: bool) -> bool:
        return self.credential_sent is None or self.credential_sent is credential_sent

    def describe_codes(self) -> str:
        return "/".join(str(code) for code in sorted(self.status_codes))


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
RULES: tuple[Rule, ...] = (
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
    # -- The seeded token presented -------------------------------------------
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

#: Environment variable the `scrub` subcommand reads the secret from.
SECRET_ENV_VAR = "FUZZ_JWT"

#: Environment variable carrying the seeded credential's own organisation id.
ORG_ID_ENV_VAR = "RC_FUZZ_ORG_ID"


@dataclass(frozen=True, slots=True)
class Finding:
    """One distinct finding: an operation, a status, and the credential state."""

    operation: str
    status_code: int
    credential_sent: bool
    count: int = 1

    def describe(self) -> str:
        credential = "credential presented" if self.credential_sent else "no credential"
        return f"{self.status_code}  {self.operation}  ({credential}) x{self.count}"


@dataclass(frozen=True, slots=True)
class AllowanceHit:
    """One distinct route-specific allowance the run leaned on."""

    operation: str
    status_code: int
    credential_sent: bool
    reason: str
    count: int = 1

    def describe(self) -> str:
        credential = "credential presented" if self.credential_sent else "no credential"
        return f"{self.status_code}  {self.operation}  ({credential}) x{self.count}  - {self.reason}"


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
    """Every status the pass-wide rows expect, for the failure message."""
    codes: set[int] = set()
    for rule in RULES:
        if rule.pass_name == pass_name and rule.matches_credential(credential_sent) and rule.operations is None:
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


def render_report(pass_name: str, findings: Sequence[Finding], status_tally: Mapping[int, int], allowances: Sequence[AllowanceHit] = ()) -> str:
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
        lines.append("Distinct findings: 0")
        lines.append("")
        lines.append("Result: CLEAN")
    lines.append("")
    if allowances:
        lines.append("Route-specific allowances this run relied on (each with its reason):")
        lines.extend(f"  {allowance.describe()}" for allowance in sorted(allowances, key=lambda item: (item.operation, item.status_code)))
    else:
        lines.append("Route-specific allowances this run relied on: none")
    lines.append("")
    lines.append("Status tally (every recorded response):")
    if status_tally:
        for status_code, count in sorted(status_tally.items()):
            lines.append(f"  {status_code}: {count}")
    else:
        lines.append("  (no responses recorded)")
    return "\n".join(lines) + "\n"


def findings_payload(
    pass_name: str,
    findings: Iterable[Finding],
    status_tally: Mapping[int, int],
    allowances: Iterable[AllowanceHit] = (),
) -> dict[str, object]:
    """Machine-readable form of the same report, for the uploaded artefact."""
    return {
        "pass": pass_name,
        "findings": [
            {
                "operation": finding.operation,
                "status_code": finding.status_code,
                "credential_sent": finding.credential_sent,
                "count": finding.count,
            }
            for finding in sorted(findings, key=lambda item: (item.operation, item.status_code, item.credential_sent))
        ],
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


def _render_command(pass_name: str, findings_path: Path) -> int:
    """Print the report from a findings JSON (used to re-render without the run).

    ``findings_path`` is the ``--findings`` CLI argument, a path the operator (or a
    workflow step) chooses explicitly - it is not untrusted input from any request.
    A caller who can pass this argument can already read that path directly, so
    Sonar's S8707 path-traversal taint flow is a false positive here. Same
    convention as ``scripts/provider_contract_probe_report.py``.
    """
    payload = json.loads(findings_path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707
    findings = [Finding(**item) for item in payload.get("findings", [])]
    allowances = [AllowanceHit(**item) for item in payload.get("route_allowances", [])]
    tally = {int(code): count for code, count in (payload.get("status_tally") or {}).items()}
    report = render_report(pass_name, findings, tally, allowances)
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
