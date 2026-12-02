"""Process-wide recorder for the RC fuzz status policy (FAR-2800).

Split out of :mod:`rc_fuzz_checks` for one measured reason: Schemathesis'
``SCHEMATHESIS_HOOKS`` loader re-executes the extension module from a fresh
module object every time it resolves its configuration (observed four times for a
single CLI run), so per-module counters would be split four ways and the ``atexit``
that writes the report would overwrite the populated report with an empty one.
This module is imported through the normal import machinery, so Python caches it
in ``sys.modules``: one state, one registration, one report.

The recorded data is credential-free by construction - an operation label, a
status code, a boolean and (for an allowance) the policy's own reason string.
"""

from __future__ import annotations

import atexit
import json
import os
import sys
import threading
from collections import Counter
from pathlib import Path

from rc_fuzz_policy import PASS_NAMES, AllowanceHit, Finding, findings_payload, render_report, share_allowance_summary, share_cap_findings

PASS = os.environ.get("RC_FUZZ_PASS", "")
if PASS not in PASS_NAMES:
    raise RuntimeError(f"RC_FUZZ_PASS must be one of {PASS_NAMES}, got {PASS!r}; refusing to run without a pass")

_LOCK = threading.Lock()
_TALLY: Counter[int] = Counter()
#: Every recorded response at full resolution - (operation, status, credential
#: presented) - so a share-capped allowance can be measured on the SAME
#: denominators as the status tally (FAR-2957). Credential-free by construction:
#: the third field is a boolean, never a token.
_RESPONSES: Counter[tuple[str, int, bool]] = Counter()
_FINDINGS: Counter[tuple[str, int, bool]] = Counter()
#: Route-specific allowances the run relied on, keyed by (operation, status,
#: credential_sent, reason) so the report can show WHY an expected answer was
#: expected - an allowance that fired is part of the evidence, not noise.
_ALLOWANCES: Counter[tuple[str, int, bool, str]] = Counter()


def record(*, operation: str, status_code: int, credential_sent: bool, is_finding: bool, allowance_reason: str | None = None) -> None:
    """Record one classified response."""
    with _LOCK:
        _TALLY[status_code] += 1
        _RESPONSES[(operation, status_code, credential_sent)] += 1
        if is_finding:
            _FINDINGS[(operation, status_code, credential_sent)] += 1
        elif allowance_reason is not None:
            _ALLOWANCES[(operation, status_code, credential_sent, allowance_reason)] += 1


def snapshot() -> tuple[list[Finding], dict[int, int], list[AllowanceHit], dict[tuple[str, int, bool], int]]:
    """The distinct findings, the status tally, the allowances relied on, and every response shape."""
    with _LOCK:
        findings = [Finding(operation=operation, status_code=status_code, credential_sent=credential_sent, count=count) for (operation, status_code, credential_sent), count in _FINDINGS.items()]
        allowances = [
            AllowanceHit(operation=operation, status_code=status_code, credential_sent=credential_sent, reason=reason, count=count)
            for (operation, status_code, credential_sent, reason), count in _ALLOWANCES.items()
        ]
        return findings, dict(_TALLY), allowances, dict(_RESPONSES)


def _write_reports() -> None:
    findings, tally, allowances, responses = snapshot()
    # A share-capped allowance is decided ONCE, from the whole pass: a single 429
    # is not a finding on its own (the limiter answering is the correct answer to
    # a sweep that outruns the budget), so its withdrawal can only be judged here,
    # after every response has been recorded (FAR-2957).
    shares = share_allowance_summary(PASS, responses)
    findings = [*findings, *share_cap_findings(shares)]
    report = render_report(PASS, findings, tally, allowances, shares)
    # The report is printed as well as written: the CI log then carries the
    # verdict even if the artefact upload is the step that fails.
    sys.stdout.write(report)
    sys.stdout.flush()
    report_path = os.environ.get("RC_FUZZ_REPORT_PATH")
    if report_path:
        Path(report_path).write_text(report, encoding="utf-8")
    findings_path = os.environ.get("RC_FUZZ_FINDINGS_JSON")
    if findings_path:
        payload = findings_payload(PASS, findings, tally, allowances, shares)
        Path(findings_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


atexit.register(_write_reports)
