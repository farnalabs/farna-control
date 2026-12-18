#!/usr/bin/env python3
"""Conservative merge-train failure attribution from sanitized test evidence.

Reads the uploaded ``train-evidence-*`` reports, the admitted PRs' changed
files, and the failed validation job list, and decides whether a failure is
attributable to specific admitted PRs.

The rule is deliberately strict. Attribution is conclusive ONLY when:

* the failure is a real validation failure (not the revalidation-blocked path,
  where the candidate was never validated),
* the failed job list is non-empty and EVERY failed job is a test-evidence job
  whose expected report shard(s) are all present,
* every consumed report has no parse errors and records at least one test,
* EVERY failed job's own report shard(s) record at least one failed/error test
  outcome (a failed job with only passing tests is unexplained and keeps
  attribution inconclusive), and
* every failing test file is touched by at least one admitted PR.

Anything else - an empty failed job list, a non-test job (sonar, docker-build,
...), a missing report, a parse error, an empty report, or a partially
attributed failure - is inconclusive. The caller must then notify the whole
admitted batch (never blame a PR) and must NOT dispatch a blanket repair.

Attribution and reliability are separate facts (FAR-3468). ``reliable`` is true
when the failure is a real, completely evidenced test failure: the failed job
list is non-empty, every failed job maps to present, parseable, non-empty
reports and records at least one failed/error test outcome. It does NOT depend
on name-based attribution of the failing files to an admitted PR's changed
files, so a real failure in a test file no PR touched is still reliable (the
exact composition is recorded as failing) even though attribution stays
inconclusive and nobody is blamed. Infrastructure failures, cancelled/timed-out
runs, missing/unreliable evidence and the revalidation-blocked path are never
reliable and must never be recorded.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import train_evidence as te  # noqa: E402

#: Jobs that produce sanitized test evidence, mapped to every shard they must
#: publish. A failed job missing from this map has no test-level evidence and
#: therefore keeps attribution inconclusive.
JOB_SHARDS: dict[str, tuple[str, ...]] = {
    "backend-unit": tuple(f"backend-unit-shard-{n}" for n in range(1, 5)),
    "backend-non-unit": ("backend-non-unit",),
    "integration": tuple(f"integration-shard-{n}" for n in range(1, 5)),
    "tier1b": ("tier1b",),
    "frontend": ("frontend",),
    "frontend-unit-parity": ("frontend-unit-parity",),
    "bdd": ("bdd",),
}


def _strip_result_suffix(entry: str) -> str:
    """Remove a trailing `` (result)`` suffix without a backtracking regex."""
    if not entry.endswith(")"):
        return entry
    open_paren = entry.rfind("(")
    if open_paren < 0:
        return entry
    result = entry[open_paren + 1 : -1]
    if result and all(("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "_" for ch in result):
        return entry[:open_paren].rstrip()
    return entry


def parse_failed_jobs(raw: str) -> list[str]:
    """Split ``"a (failure), b (timed_out)"`` into job names, preserving all.

    Splits on commas first and strips the trailing `` (result)`` per entry, so
    a later job is never dropped by a greedy match across the whole string.
    """
    jobs: list[str] = []
    for chunk in str(raw or "").split(","):
        entry = chunk.strip()
        if not entry:
            continue
        name = _strip_result_suffix(entry).strip()
        if name:
            jobs.append(name)
    return jobs


def resolve_within(raw_path: str, bases: Sequence[Path]) -> Path:
    """Resolve ``raw_path`` and require it to sit inside one of ``bases``.

    Raises ``SystemExit`` for anything that escapes the allowed directories
    (e.g. ``../escape``), so a CLI-supplied path cannot be read or written
    outside the workspace / process temp dir.
    """
    resolved = Path(raw_path).expanduser().resolve()
    for base in bases:
        if resolved.is_relative_to(base.resolve()):
            return resolved
    allowed = ", ".join(str(base) for base in bases)
    raise SystemExit(f"::error::refusing path {raw_path!r}: outside {allowed}")


def _allowed_bases() -> tuple[Path, ...]:
    """Directories CLI paths may be read from or written to."""
    return (_REPO_ROOT.resolve(), Path(tempfile.gettempdir()).resolve())


def _read_payload(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or "tests" not in payload:
        return None
    if not isinstance(payload.get("tests"), list):
        return None
    return payload


def load_reports(report_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Map shard name -> payload for every readable evidence report."""
    by_shard: dict[str, dict[str, Any]] = {}
    if report_dir is None or not report_dir.exists():
        return by_shard
    for path in sorted(report_dir.rglob("*.json")):
        payload = _read_payload(path)
        if payload is None:
            continue
        shard = str(payload.get("shard") or "").strip()
        if shard:
            by_shard[shard] = payload
    return by_shard


def _inconclusive(
    *,
    failed_jobs: list[str],
    reports: list[str],
    reason: str,
    failing_files: list[str] | None = None,
    unattributed: list[str] | None = None,
    notified: Sequence[int],
    attribution: dict[str, Any] | None = None,
    reliable: bool = False,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "conclusive": False,
        "reliable": reliable,
        "reason": reason,
        "failed_jobs": failed_jobs,
        "reports": reports,
        "failing_files": failing_files or [],
        "unattributed_files": unattributed or [],
        "implicated": [],
        "notify": sorted(int(n) for n in notified),
        "attribution": attribution,
    }


def _failed_job_expected_shards(failed_jobs: list[str], by_shard: dict[str, dict[str, Any]]) -> tuple[list[str], str | None]:
    unmapped = [job for job in failed_jobs if job not in JOB_SHARDS]
    if unmapped:
        return [], f"failing job(s) without test-level evidence: {', '.join(unmapped)}"
    expected: list[str] = []
    for job in failed_jobs:
        expected.extend(JOB_SHARDS[job])
    missing = [shard for shard in expected if shard not in by_shard]
    if missing:
        return [], f"missing train-evidence report(s) for shard(s): {', '.join(missing)}"
    return expected, None


def _report_content_reason(expected: list[str], by_shard: dict[str, dict[str, Any]]) -> str | None:
    parse_errors: list[str] = []
    empty_shards: list[str] = []
    for shard in expected:
        payload = by_shard[shard]
        errors = [str(err) for err in (payload.get("parse_errors") or [])]
        if errors:
            parse_errors.append(f"{shard}: {errors[0]}")
        if not payload.get("tests"):
            empty_shards.append(shard)
    if parse_errors:
        return f"report parse error(s): {'; '.join(parse_errors)}"
    if empty_shards:
        return f"empty train-evidence report(s) with no test records: {', '.join(empty_shards)}"
    return None


def _jobs_without_failure_outcomes(failed_jobs: list[str], by_shard: dict[str, dict[str, Any]]) -> list[str]:
    without_failures: list[str] = []
    for job in failed_jobs:
        has_failure_outcome = any(isinstance(entry, dict) and entry.get("outcome") in te.FAILURE_OUTCOMES for shard in JOB_SHARDS[job] for entry in (by_shard[shard].get("tests") or []))
        if not has_failure_outcome:
            without_failures.append(job)
    return without_failures


def _valid_file_list(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    return all(isinstance(name, str) for name in value)


def _unknown_pr_files_reason(pr_files: dict[str, Any] | None, everyone: list[int]) -> str | None:
    if not isinstance(pr_files, dict):
        return "the admitted PR changed-files map is missing or unreadable"
    expected_keys = {str(num) for num in everyone}
    unknown_prs = sorted(str(num) for num in everyone if not _valid_file_list(pr_files.get(str(num))))
    unknown_prs.extend(sorted(key for key, value in pr_files.items() if key not in expected_keys and not _valid_file_list(value)))
    if unknown_prs:
        return f"changed-file list is unknown for PR(s): {', '.join(unknown_prs)}"
    return None


def decide(
    *,
    report_dir: Path | None,
    pr_files: dict[str, Any] | None,
    failed_jobs_raw: str,
    admitted: Sequence[int],
    blocked: bool,
) -> dict[str, Any]:
    """Return the triage decision for one failed (or skipped) train pass."""
    failed_jobs = parse_failed_jobs(failed_jobs_raw)
    by_shard = load_reports(report_dir)
    reports = sorted(by_shard)
    everyone = sorted(int(n) for n in admitted)

    if blocked:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason="revalidation was skipped for an unchanged recorded failure fingerprint; the candidate was not validated",
            notified=everyone,
        )
    if not failed_jobs:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason="the failed job list is empty or unavailable",
            notified=everyone,
        )
    expected, reason = _failed_job_expected_shards(failed_jobs, by_shard)
    if reason:
        return _inconclusive(failed_jobs=failed_jobs, reports=reports, reason=reason, notified=everyone)
    reason = _report_content_reason(expected, by_shard)
    if reason:
        return _inconclusive(failed_jobs=failed_jobs, reports=reports, reason=reason, notified=everyone)
    jobs_without_failures = _jobs_without_failure_outcomes(failed_jobs, by_shard)
    if jobs_without_failures:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason=f"failed job(s) with no recorded failed/error test outcome: {', '.join(jobs_without_failures)}",
            notified=everyone,
        )
    # From here the test-level failure evidence is complete and trusted: the
    # failure is RELIABLE even when attribution cannot name a PR. Missing PR
    # changed files affect blame only, never whether the composition failed.
    consumed = [by_shard[shard] for shard in expected]
    failing_files = sorted(te.collect_failing_files(consumed))
    if not failing_files:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason="no failed/error test outcome in the failing job(s) reports",
            notified=everyone,
        )
    reason = _unknown_pr_files_reason(pr_files, everyone)
    if reason:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason=reason,
            failing_files=failing_files,
            notified=everyone,
            reliable=True,
        )
    attribution = te.attribute_failures(consumed, pr_files)
    attributed_files = list(attribution.get("failing_files") or [])
    attributed_unattributed = list(attribution.get("unattributed_files") or [])
    if not attributed_files:
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason="no failed/error test outcome in the failing job(s) reports",
            notified=everyone,
            attribution=attribution,
        )
    if not attribution.get("conclusive"):
        reason = str(attribution.get("reason") or "failing test files could not all be attributed to admitted PRs")
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason=reason,
            failing_files=attributed_files,
            unattributed=attributed_unattributed,
            notified=everyone,
            attribution=attribution,
            reliable=True,
        )
    implicated = sorted(int(n) for n in attribution.get("implicated") or [])
    return {
        "schema_version": 1,
        "conclusive": True,
        "reliable": True,
        "reason": str(attribution.get("reason") or "every failing file is touched by an admitted PR"),
        "failed_jobs": failed_jobs,
        "reports": reports,
        "failing_files": attributed_files,
        "unattributed_files": [],
        "implicated": implicated,
        "notify": implicated,
        "attribution": attribution,
    }


def _load_pr_files(path: Path | str) -> dict[str, Any] | None:
    resolved = resolve_within(str(path), _allowed_bases())
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _parse_admitted(raw: str) -> list[int]:
    return [int(token) for token in str(raw or "").replace(",", " ").split() if token.isdigit()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge-train conservative failure attribution")
    parser.add_argument("--evidence-dir", default="")
    parser.add_argument("--pr-files", default="")
    parser.add_argument("--failed-jobs", default="")
    parser.add_argument("--admitted", default="")
    parser.add_argument("--blocked", default="false")
    parser.add_argument("--out", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bases = _allowed_bases()
    pr_files: dict[str, Any] | None = None
    if args.pr_files:
        pr_files = _load_pr_files(args.pr_files)
    evidence_dir = resolve_within(args.evidence_dir, bases) if args.evidence_dir else None
    decision = decide(
        report_dir=evidence_dir,
        pr_files=pr_files,
        failed_jobs_raw=args.failed_jobs,
        admitted=_parse_admitted(args.admitted),
        blocked=str(args.blocked).strip().lower() == "true",
    )
    text = json.dumps(decision, indent=2, sort_keys=True)
    if args.out:
        out_path = resolve_within(args.out, bases)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({k: decision[k] for k in ("conclusive", "implicated", "notify", "reason")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
