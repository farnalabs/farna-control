"""Schemathesis extension that applies the RC fuzz status policy (FAR-2800).

Schemathesis loads this module because the fuzz step exports
``SCHEMATHESIS_HOOKS`` pointing at it (its documented extension hook). Importing
it registers:

* one check, ``status_policy``, which classifies every GET response through
  :func:`rc_fuzz_policy.classify` and raises a failure only for a ``finding``.
  The status alone is not always the whole answer: a ``402`` is accepted ONLY
  when the response body's RFC 9457 problem type is the plan gate's
  ``feature_required`` (FAR-3071). Any other ``402`` is a finding, so a genuine
  payment/entitlement defect is never hidden behind the plan-gate allowance;
* one ``before_call`` hook, ``pin_org_scoped_operations``, which rewrites the
  ``org_id`` path parameter of the org-scoped admin reads to the seeded
  credential's OWN organisation. Without it those routes are fuzzed against a
  random org id and answer a 403 that says nothing about the product.

Why a custom check at all: the built-in ``status_code_conformance`` check treats
every status the OpenAPI document does not enumerate as a failure, so on this API
it reported the correct 401/402 refusals as defects - 434 of them on the first
real run. The two passes also need the SAME operation judged differently (401
expected without a credential, a bug with one), which no single built-in check can
express. This check therefore replaces ``status_code_conformance`` (the fuzz step
excludes it) while every other built-in check keeps running.

Inputs, all from the environment so nothing travels on a command line:

* ``RC_FUZZ_PASS`` - ``unauthenticated`` or ``authenticated``; validated by
  :mod:`rc_fuzz_reporting`, which aborts when it is missing or unknown so a run
  can never proceed unpoliced.
* ``FUZZ_JWT`` - the seeded account's token. Used ONLY to decide whether the exact
  credential was presented, and never printed or persisted.
* ``RC_FUZZ_ORG_ID`` - the seeded credential's own organisation id. Required as
  soon as the sweep meets an org-scoped admin read; a missing value aborts (the
  fixture is mis-wired) rather than fuzzing a foreign org.

State lives in :mod:`rc_fuzz_reporting` because Schemathesis re-executes this
module several times per run; see that module for the measurement.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import rc_fuzz_reporting
import schemathesis
from rc_fuzz_policy import ORG_ID_ENV_VAR, Verdict, classify, credential_matches, finding_explanation, matching_rule, org_scoped_target

_PASS = rc_fuzz_reporting.PASS
_TOKEN = os.environ.get("FUZZ_JWT", "")
_ORG_ID = os.environ.get(ORG_ID_ENV_VAR, "")

#: The status the plan/entitlement gate answers with on a plan-gated route.
FEATURE_REQUIRED_STATUS = 402

#: The RFC 9457 problem ``type`` that gate emits (the API's
#: ``ProblemType.FEATURE_REQUIRED``; see
#: ``backend/src/farna/api/models/problem.py``). A ``402`` is accepted ONLY when
#: the body carries it: the plan gate refusing an unentitled organisation is
#: correct product behaviour, while a ``402`` naming any other problem (or
#: carrying no readable problem body) is a finding.
FEATURE_REQUIRED_PROBLEM_TYPE = "urn:problem:modulo:feature_required"

_FEATURE_REQUIRED_FINDING = (
    f"A {FEATURE_REQUIRED_STATUS} is expected ONLY as the plan gate's refusal, i.e. when the response body's problem type is '{FEATURE_REQUIRED_PROBLEM_TYPE}'. This body did not carry that problem type (or was not readable), so the 402 is not the documented plan-gate answer and is a finding."
)

_FEATURE_REQUIRED_ALLOWANCE_REASON = (
    f"Accepted only because the response body's problem type is '{FEATURE_REQUIRED_PROBLEM_TYPE}': the route is "
    "plan-gated and the seeded Community-tier organisation is not entitled to it, so the plan gate's 402 is the "
    "documented refusal, not an auth answer. A 402 with any other (or no) problem type is a finding."
)


def problem_type_from_body(body: object) -> str | None:
    """The RFC 9457 problem ``type`` carried by a response body, if one is readable.

    Accepts the raw body (``bytes``/``bytearray``/``str``, parsed as JSON) or an
    already-parsed mapping. Returns ``None`` when the body is absent, not JSON,
    not a JSON object, or carries no non-empty string ``type``. Never raises: a
    body this cannot read is not a ``feature_required`` answer, so the caller
    treats the response as a finding rather than crashing on a decode error.
    """
    if isinstance(body, (bytes, bytearray)):
        try:
            body = json.loads(bytes(body))
        except ValueError:
            return None
    elif isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    if not isinstance(body, Mapping):
        return None
    problem_type = body.get("type")
    if isinstance(problem_type, str) and problem_type:
        return problem_type
    return None


def _presented_authorization(response: object) -> str:
    """The Authorization header this response's request actually carried, if any."""
    request = getattr(response, "request", None)
    headers = getattr(request, "headers", None)
    if not headers:
        return ""
    for name, value in headers.items():
        if str(name).lower() == "authorization":
            return str(value)
    return ""


def credential_sent(response: object, token: str) -> bool:
    """Whether the request presented ``token`` EXACTLY.

    A mutated or absent header is not the seeded credential: the coverage phase
    strips and rewrites the header on purpose, so a 401 for it is the correct
    answer to a request that carried no valid credential, not an authorisation bug.
    """
    presented = _presented_authorization(response)
    return credential_matches(presented, token)


def operation_label(case: object) -> str:
    """The operation label (``<METHOD> <path template>``) a case belongs to."""
    return str(getattr(getattr(case, "operation", None), "label", "") or "<unknown operation>")


@schemathesis.hook
def before_call(ctx: object, case: object, kwargs: object = None) -> None:
    """Pin the org-scoped admin reads to the seeded credential's own organisation.

    ``before_call`` is Schemathesis' documented seam for modifying a case before
    the request is sent. The rewrite is idempotent, so re-registration caused by
    the hook loader re-executing this module cannot change the outcome.
    """
    operation = operation_label(case)
    path_parameters = getattr(case, "path_parameters", None)
    if not isinstance(path_parameters, dict):
        return
    own_org_id = org_scoped_target(operation, _ORG_ID)
    if own_org_id is not None:
        path_parameters["org_id"] = own_org_id


@schemathesis.check
def status_policy(ctx: object, response: object, case: object) -> bool | None:
    """Apply the status policy to one response, plus the plan gate's body check.

    ``rc_fuzz_policy.classify`` decides what a status means. The one thing it
    cannot see is the response body, so this hook adds the plan-gate rule: a
    ``402`` is accepted ONLY when the body's RFC 9457 problem type is
    :data:`FEATURE_REQUIRED_PROBLEM_TYPE` (the Community tier is not entitled to
    the plan-gated assistant/analytics surfaces, so the plan gate refusing is
    correct). Any other ``402`` is a finding, even though the bare status alone
    would be expected.
    """
    # The leg fuzzes GET operations. The coverage phase additionally probes HTTP
    # methods the specification does not declare; those answers are
    # `unsupported_method`'s business (it fails a 405 that omits the RFC 9110
    # `Allow` header - measured: 271 such answers on v0.3.330-rc3), and judging
    # them by a GET status policy as well would only double-report them.
    if str(getattr(case, "method", "") or "").upper() != "GET":
        return None
    status_code = int(response.status_code)
    presented = credential_sent(response, _TOKEN)
    operation = operation_label(case)
    verdict = classify(_PASS, status_code, credential_sent=presented, operation=operation)
    finding = verdict is Verdict.FINDING
    reason = None
    detail = None
    if not finding and status_code == FEATURE_REQUIRED_STATUS:
        problem_type = problem_type_from_body(getattr(response, "content", b""))
        if problem_type == FEATURE_REQUIRED_PROBLEM_TYPE:
            reason = _FEATURE_REQUIRED_ALLOWANCE_REASON
        else:
            finding = True
            detail = _FEATURE_REQUIRED_FINDING
    if not finding and verdict is Verdict.EXPECTED and not 200 <= status_code < 300:
        rule = matching_rule(_PASS, status_code, credential_sent=presented, operation=operation)
        reason = rule.reason if rule is not None and rule.operations is not None else reason
    rc_fuzz_reporting.record(
        operation=operation,
        status_code=status_code,
        credential_sent=presented,
        is_finding=finding,
        allowance_reason=reason,
    )
    if finding:
        raise AssertionError(detail or finding_explanation(_PASS, status_code, credential_sent=presented, operation=operation))
    return None
