#!/usr/bin/env python3
"""Ratchet unresolved SonarCloud issue counts per type (FAR-3080).

The PR-tier blocking gate (``.github/workflows/ci.yml``) fails a PR that
introduces a new BUG, a new VULNERABILITY, or a new BLOCKER/CRITICAL code
smell. It deliberately does NOT stop MINOR/MAJOR code smells, so those can
accumulate silently, one small smell per PR, with no single PR ever looking
responsible.

This ratchet closes that gap. The committed ``sonar-issue-baseline.json``
records the tolerated unresolved-issue count per type, and the script fails
when the current count EXCEEDS it, naming the type and both numbers.

Scope is chosen by ``--pull-request``:

* With ``--pull-request <n>`` (the wired CI usage in
  ``.github/workflows/ci.yml``) the counts are scoped to that pull request's
  analysis, so this is a NEW-CODE gate: the PR's changed code may introduce
  zero unresolved issues above the baseline. This is what stops one small
  MINOR/MAJOR smell slipping in per PR.
* Without it the counts are the project/branch total, for a caller that wants
  a whole-project ratchet.

The baseline is shrink-only in BOTH modes: never raise it to get green. Fix
the issue, or - for an intentional or known false positive - add a NARROW
scoped ``sonar.issue.ignore`` entry (rule + resource only) to the analysis
configs. ``--write`` exists for a human/agent to re-baseline deliberately (for
example after a legitimate large cleanup), and CI never passes it.

Usage::

    SONAR_TOKEN=... python3 scripts/run_sonar_issue_ratchet.py
    SONAR_TOKEN=... python3 scripts/run_sonar_issue_ratchet.py --pull-request 1234
    SONAR_TOKEN=... python3 scripts/run_sonar_issue_ratchet.py --write

The script is stdlib-only and fail-closed: a missing token, an unreachable API
or an unparseable response exits non-zero rather than passing silently.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TYPES = ("BUG", "VULNERABILITY", "CODE_SMELL")
KEY_BY_TYPE = {"BUG": "bug", "VULNERABILITY": "vulnerability", "CODE_SMELL": "code_smell"}
BASELINE_KEYS = ("bug", "vulnerability", "code_smell")
GUIDANCE = "Fix the issue, or add a narrow scoped sonar.issue.ignore for an intentional/known false positive. Do NOT raise the baseline to get green."
REQUEST_TIMEOUT_SECONDS = 30


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line. Kept separate so tests can call it directly."""
    parser = argparse.ArgumentParser(description=("Fail when the unresolved SonarCloud issue count per type exceeds sonar-issue-baseline.json (PR-scoped new-code gate with --pull-request)."))
    parser.add_argument("--project", default="farnalabs_farna-control")
    parser.add_argument("--org", default="farnalabs")
    parser.add_argument("--host", default="https://sonarcloud.io")
    parser.add_argument("--baseline", default="sonar-issue-baseline.json")
    parser.add_argument(
        "--pull-request",
        type=int,
        default=None,
        help="Scope the query to a pull request number (adds &pullRequest=<n>).",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the current totals into the baseline instead of checking.",
    )
    parser.add_argument("--retries", type=int, default=6)
    parser.add_argument("--retry-delay", type=float, default=10.0)
    return parser.parse_args(argv)


def _build_url(host: str, org: str, project: str, issue_type: str, pull_request: int | None) -> str:
    query = f"organization={org}&componentKeys={project}&resolved=false&ps=1&types={issue_type}"
    if pull_request is not None:
        query = f"{query}&pullRequest={pull_request}"
    return f"{host}/api/issues/search?{query}"


def fetch_total(
    *,
    host: str,
    org: str,
    project: str,
    issue_type: str,
    token: str,
    pull_request: int | None = None,
    retries: int = 6,
    retry_delay: float = 10.0,
) -> int:
    """Return the unresolved issue count for one type, retrying transient failures.

    SonarCloud's issue index is eventually consistent after a fresh scan, so a
    first query can return a stale or partial result; retrying with a delay is
    the documented mitigation. A persistent failure raises ``RuntimeError`` so
    the caller can fail closed.
    """
    url = _build_url(host, org, project, issue_type, pull_request)
    credentials = base64.b64encode(f"{token}:".encode()).decode()
    headers = {"Authorization": f"Basic {credentials}"}
    last_error = "no attempt made"
    for attempt in range(1, retries + 1):
        # S310: the URL host is the operator-supplied --host (default
        # https://sonarcloud.io) and the query is built from fixed parameter
        # names, so no attacker-controlled scheme or host reaches urlopen.
        request = urllib.request.Request(url, headers=headers)  # noqa: S310
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310
                if response.status != 200:
                    last_error = f"HTTP {response.status}"
                else:
                    payload = json.loads(response.read())
                    total = payload.get("total")
                    if isinstance(total, bool) or not isinstance(total, int):
                        last_error = f"non-integer .total ({total!r})"
                    else:
                        return total
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(retry_delay)
    raise RuntimeError(f"Could not read the {issue_type} issue count after {retries} attempt(s): {last_error}")


def fetch_all(args: argparse.Namespace, token: str) -> dict[str, int]:
    """Fetch the unresolved total for every tracked issue type."""
    totals: dict[str, int] = {}
    for issue_type in TYPES:
        totals[KEY_BY_TYPE[issue_type]] = fetch_total(
            host=args.host,
            org=args.org,
            project=args.project,
            issue_type=issue_type,
            token=token,
            pull_request=args.pull_request,
            retries=args.retries,
            retry_delay=args.retry_delay,
        )
    return totals


def compare(current: dict[str, int], baseline: dict[str, int]) -> list[str]:
    """Return one human-readable violation per type whose total exceeds the baseline.

    Pure and side-effect free so it can be unit tested without the network.
    A type absent from either mapping is treated as 0.
    """
    violations: list[str] = []
    for key in BASELINE_KEYS:
        current_count = current.get(key, 0)
        baseline_count = baseline.get(key, 0)
        if current_count > baseline_count:
            violations.append(f"{key}: current unresolved total {current_count} exceeds baseline {baseline_count} (+{current_count - baseline_count})")
    return violations


def format_totals(totals: dict[str, int]) -> str:
    """Render the totals as a single stable line for logs."""
    return ", ".join(f"{key}={totals.get(key, 0)}" for key in BASELINE_KEYS)


def read_baseline(path: str) -> dict[str, int]:
    """Load the committed baseline; a missing or malformed file fails closed."""
    with Path(path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return {key: int(data.get(key, 0)) for key in BASELINE_KEYS}


def write_baseline(path: str, totals: dict[str, int]) -> None:
    """Write the current totals as the new baseline (human/agent use only)."""
    payload = {key: int(totals.get(key, 0)) for key in BASELINE_KEYS}
    with Path(path).open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def main(argv: list[str] | None = None) -> int:
    """Entry point. Returns a process exit code (0 ok, 1 ratchet, 2 fail-closed)."""
    args = parse_args(sys.argv[1:] if argv is None else argv)

    token = os.environ.get("SONAR_TOKEN", "")
    if not token:
        print(
            "ERROR: SONAR_TOKEN is not set; cannot query SonarCloud (failing closed).",
            file=sys.stderr,
        )
        return 2

    try:
        current = fetch_all(args, token)
    except RuntimeError as exc:
        print(f"ERROR: {exc} (failing closed).", file=sys.stderr)
        return 2

    if args.write:
        try:
            write_baseline(args.baseline, current)
        except OSError as exc:
            print(f"ERROR: could not write baseline {args.baseline}: {exc}", file=sys.stderr)
            return 2
        print(f"Wrote Sonar issue baseline to {args.baseline}: {format_totals(current)}")
        return 0

    try:
        baseline = read_baseline(args.baseline)
    except (OSError, ValueError) as exc:
        print(f"ERROR: could not read baseline {args.baseline}: {exc} (failing closed).", file=sys.stderr)
        return 2

    violations = compare(current, baseline)
    if violations:
        for violation in violations:
            print(violation, file=sys.stderr)
        print(GUIDANCE, file=sys.stderr)
        return 1

    print(f"OK: unresolved Sonar issues within baseline ({format_totals(current)}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
