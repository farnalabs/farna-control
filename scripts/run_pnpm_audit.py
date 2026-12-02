#!/usr/bin/env python3
"""Classify `pnpm audit` outcomes for the deploy gate.

The deploy workflow used to wrap `pnpm audit --audit-level=critical` in a
fixed three-attempt retry loop that printed "likely transient registry network
error" on every failure. That wrapper could not tell three very different
things apart:

1. a genuine critical advisory — deterministic, must fail fast with its
   details and never be retried;
2. a transport failure reaching the npm registry — retry with exponential
   backoff and jitter, then fail closed with a distinct registry-outage
   message;
3. any other audit failure — fail closed immediately with a distinct
   "unrecognised" message.

A deterministic critical advisory (for example ``cross-spawn`` 7.0.6,
GHSA-ghv9-86vm-4v8m) was being retried three times and misreported as a
network error, burning time and hiding the real finding.

Exit codes (each distinct so CI logs and humans can tell them apart):

* ``0`` — clean: no critical advisories.
* ``1`` — a critical advisory is present (details printed; no retry).
* ``2`` — could not reach the npm registry (retries exhausted, fail closed).
* ``3`` — audit failed in an unrecognised way (fail closed, no retry).

The decision logic is a pure function of one attempt's observation, and the
command runner, sleep and clock are injectable, so the behaviour is unit
tested without touching a real registry or sleeping for real.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / "frontend"

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_DELAY = 15.0
DEFAULT_BUDGET = 300.0

#: How many trailing characters of captured output to echo when a failure is
#: reported. Kept short on purpose: never dump a lockfile-sized blob to logs.
_TAIL_CHARS = 1500

# Action vocabulary returned by :func:`decide`.
ACTION_CLEAN = "clean"
ACTION_CRITICAL = "critical"
ACTION_RETRY = "retry"
ACTION_UNRECOGNISED = "unrecognised"

# Substrings (case-insensitive) that identify a transport failure reaching the
# npm registry. Only consulted when the output could not be parsed as JSON.
_TRANSPORT_SUBSTRINGS = (
    "err_pnpm",
    "econnreset",
    "etimedout",
    "eai_again",
    "enotfound",
    "fetch failed",
    "socket hang up",
    "network",
    "registry",
)
#: HTTP statuses that indicate a transient registry-side failure.
_TRANSPORT_STATUS_RE = re.compile(r"\b(?:429|502|503|504)\b")


@dataclass(frozen=True)
class Attempt:
    """One observation of an audit command run."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class Decision:
    """The classification of a single :class:`Attempt`."""

    action: str
    criticals: tuple[dict, ...] = ()
    critical_count: int = 0


def parse_audit_json(stdout: str) -> dict | None:
    """Return the parsed ``pnpm audit --json`` payload, or ``None``.

    Tries the whole output first, then the outermost ``{...}`` span so a line
    of noise before or after the JSON does not defeat the parse.
    """
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        spliced = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    return spliced if isinstance(spliced, dict) else None


def critical_advisories(parsed: dict) -> tuple[dict, ...]:
    """Return the advisory entries whose severity is ``critical``."""
    advisories = parsed.get("advisories")
    result: list[dict] = []
    if isinstance(advisories, dict):
        result = [advisory for advisory in advisories.values() if isinstance(advisory, dict) and advisory.get("severity") == "critical"]
    return tuple(result)


def critical_count(parsed: dict) -> int | None:
    """Return ``metadata.vulnerabilities.critical`` if present, else ``None``."""
    metadata = parsed.get("metadata")
    if isinstance(metadata, dict):
        vulnerabilities = metadata.get("vulnerabilities")
        if isinstance(vulnerabilities, dict):
            value = vulnerabilities.get("critical")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def is_transport_failure(text: str) -> bool:
    """True when the raw output looks like a registry transport failure."""
    lowered = text.lower()
    if any(signature in lowered for signature in _TRANSPORT_SUBSTRINGS):
        return True
    return bool(_TRANSPORT_STATUS_RE.search(text))


def decide(attempt: Attempt) -> Decision:
    """Classify a single audit attempt. Pure: no IO, no sleeping."""
    parsed = parse_audit_json(attempt.stdout)
    if isinstance(parsed, dict):
        count = critical_count(parsed)
        criticals = critical_advisories(parsed)
        if (count is not None and count > 0) or criticals:
            return Decision(ACTION_CRITICAL, criticals=criticals, critical_count=count or len(criticals))
        if count == 0:
            return Decision(ACTION_CLEAN)
        if count is None and attempt.returncode == 0:
            return Decision(ACTION_CLEAN)
        # Parsed but neither a clear zero-critical result nor a zero exit code.
        # Fail closed rather than guess.
        return Decision(ACTION_UNRECOGNISED)
    if is_transport_failure(attempt.stdout + "\n" + attempt.stderr):
        return Decision(ACTION_RETRY)
    return Decision(ACTION_UNRECOGNISED)


def _tail(text: str) -> str:
    stripped = text.strip()
    if len(stripped) <= _TAIL_CHARS:
        return stripped
    return "..." + stripped[-_TAIL_CHARS:]


def _installed_versions(advisory: dict) -> str:
    findings = advisory.get("findings")
    versions: set[str] = set()
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict):
                version = finding.get("version")
                if isinstance(version, str) and version:
                    versions.add(version)
    return ", ".join(sorted(versions)) if versions else "unknown"


def format_critical(advisory: dict) -> str:
    """Render one critical advisory as a short multi-line block."""
    advisory_id = advisory.get("id", "?")
    module = advisory.get("module_name", "?")
    versions = _installed_versions(advisory)
    title = advisory.get("title", "")
    vulnerable = advisory.get("vulnerable_versions", "?")
    patched = advisory.get("patched_versions", "?")
    url = advisory.get("url", "")
    findings = advisory.get("findings")
    path_count = 0
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict):
                paths = finding.get("paths")
                if isinstance(paths, list):
                    path_count += len(paths)
    lines = [
        f"critical advisory {advisory_id}: {module} {versions} - {title}".rstrip(" -"),
        f"  vulnerable: {vulnerable}",
        f"  patched:    {patched}",
    ]
    if url:
        lines.append(f"  url:        {url}")
    lines.append(f"  affected dependency paths: {path_count}")
    return "\n".join(lines)


Output = Callable[[str], None]


def _print_criticals(decision: Decision, output: Output) -> None:
    count = decision.critical_count or len(decision.criticals)
    output(f"::error::pnpm audit found {count} critical advisorie(s); the dependency must be upgraded to the patched version below.")
    if decision.criticals:
        for advisory in decision.criticals:
            output(format_critical(advisory))
    else:
        output("metadata reports critical advisories but no advisory details were present in the payload; inspect `pnpm audit --json` output directly.")


def _backoff_delay(attempts_made: int, base_delay: float) -> float:
    """Exponential backoff with jitter for the given 1-based attempt count."""
    if base_delay <= 0:
        return 0.0
    nominal = base_delay * (2 ** (attempts_made - 1))
    return nominal * random.uniform(0.5, 1.0)  # noqa: S311  # nosec B311 - non-cryptographic jitter for retry delays


def default_runner(cmd: Sequence[str], cwd: Path) -> Attempt:
    """Run the audit command and capture its output."""
    result = subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return Attempt(
        returncode=result.returncode,
        stdout=result.stdout or "",
        stderr=result.stderr or "",
    )


def execute(
    runner: Callable[[], Attempt],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    budget: float = DEFAULT_BUDGET,
    output: Output = print,
) -> int:
    """Drive the audit attempts and return the process exit code."""
    attempts = 0
    last: Attempt | None = None
    started = clock()

    while attempts < max_attempts:
        attempts += 1
        last = runner()
        decision = decide(last)

        if decision.action == ACTION_CLEAN:
            output(f"pnpm audit: no critical advisories (attempt {attempts}).")
            return 0
        if decision.action == ACTION_CRITICAL:
            _print_criticals(decision, output)
            return 1
        if decision.action == ACTION_UNRECOGNISED:
            output(f"::error::pnpm audit failed in an unrecognised way (exit {last.returncode}); failing closed.")
            output(_tail(last.stderr or last.stdout))
            return 3

        # ACTION_RETRY: transient registry transport failure.
        if attempts >= max_attempts:
            break
        delay = _backoff_delay(attempts, base_delay)
        if clock() - started + delay > budget:
            output(f"pnpm audit: retry budget exhausted before the next attempt ({attempts} attempt(s) made).")
            break
        output(f"pnpm audit attempt {attempts} failed to reach the npm registry; retrying in {delay:.0f}s...")
        sleep(delay)

    # The loop only exits on a RETRY attempt (attempt cap or budget reached),
    # so reaching here always means a persistent registry transport failure.
    assert last is not None
    output(f"::error::pnpm audit could not reach the npm registry after {attempts} attempt(s); failing closed. This is a registry transport failure, not a dependency advisory.")
    output(_tail(last.stderr or last.stdout))
    return 2


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help="total attempts including the first (default: 5)",
    )
    parser.add_argument(
        "--base-delay",
        type=float,
        default=DEFAULT_BASE_DELAY,
        help="base backoff delay in seconds (default: 15)",
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=DEFAULT_BUDGET,
        help="total retry budget in seconds (default: 300)",
    )
    return parser


def _resolve_pnpm() -> str:
    if sys.platform == "win32":
        return shutil.which("pnpm.cmd") or shutil.which("pnpm") or "pnpm"
    return shutil.which("pnpm") or "pnpm"


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.max_attempts < 1:
        print("run_pnpm_audit: --max-attempts must be >= 1", file=sys.stderr)
        return 3
    if not FRONTEND_DIR.is_dir():
        print(
            f"::error::run_pnpm_audit: {FRONTEND_DIR} does not exist",
            file=sys.stderr,
        )
        return 3

    pnpm = _resolve_pnpm()
    cmd = [pnpm, "audit", "--json"]

    def runner() -> Attempt:
        return default_runner(cmd, FRONTEND_DIR)

    return execute(
        runner,
        time.sleep,
        time.monotonic,
        max_attempts=args.max_attempts,
        base_delay=args.base_delay,
        budget=args.budget,
    )


if __name__ == "__main__":
    sys.exit(main())
