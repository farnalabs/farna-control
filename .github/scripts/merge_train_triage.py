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
import os
import re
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
    "backend-unit": tuple(f"backend-unit-shard-{n}" for n in range(1, 7)),
    "backend-non-unit": ("backend-non-unit",),
    "integration": tuple(f"integration-shard-{n}" for n in range(1, 5)),
    "tier1b": ("tier1b",),
    "frontend": tuple(f"frontend-shard-{n}" for n in range(1, 3)),
    "frontend-unit-parity": ("frontend-unit-parity",),
    "bdd": ("bdd",),
}

#: The bounded targeted-preflight selection limits (the same shape the
#: diagnostic workflow uses: default 20 tests, hard ceiling 50).
MAX_PREFLIGHT_TESTS = 20
HARD_MAX_PREFLIGHT_TESTS = 50
BACKEND_PREFIX = "backend/"
FRONTEND_PREFIX = "frontend/"
_PREFLIGHT_SPLIT_RE = re.compile(r"[\s,;]+")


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
    bases = [_REPO_ROOT.resolve(), Path(tempfile.gettempdir()).resolve()]
    runner_temp = os.environ.get("RUNNER_TEMP", "").strip()
    if runner_temp:
        bases.append(Path(runner_temp).resolve())
    return tuple(bases)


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
    failing_selection: list[str] | None = None,
    failing_origin_jobs: list[str] | None = None,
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
        "failing_selection": failing_selection or [],
        "failing_origin_jobs": failing_origin_jobs or [],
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
    failing_selection = te.selection_paths(failing_files)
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
            failing_selection=failing_selection,
            failing_origin_jobs=sorted(set(failed_jobs)),
            notified=everyone,
            reliable=True,
        )
    attribution = te.attribute_failures(consumed, pr_files)
    attributed_files = list(attribution.get("failing_files") or [])
    attributed_unattributed = list(attribution.get("unattributed_files") or [])
    all_failing_selection = te.selection_paths([str(name) for name in attributed_files])
    if not attribution.get("conclusive"):
        reason = str(attribution.get("reason") or "failing test files could not all be attributed to admitted PRs")
        return _inconclusive(
            failed_jobs=failed_jobs,
            reports=reports,
            reason=reason,
            failing_files=attributed_files,
            failing_selection=all_failing_selection,
            failing_origin_jobs=sorted(set(failed_jobs)),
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
        "failing_selection": all_failing_selection,
        "failing_origin_jobs": sorted(set(failed_jobs)),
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


def normalise_selection(raw: str | Sequence[str] | None, *, max_tests: int = MAX_PREFLIGHT_TESTS) -> list[str]:
    """Validate and bound a targeted-preflight test selection.

    Accepts a newline/comma/whitespace separated string or an iterable of
    repo-relative paths, keeps only paths the bounded preflight runner can
    execute (the diagnostic workflow's allowlist), dedupes preserving order and
    caps the selection at the hard ceiling.
    """
    if raw is None:
        tokens: list[str] = []
    elif isinstance(raw, str):
        tokens = _PREFLIGHT_SPLIT_RE.split(raw)
    else:
        tokens = [str(item) for item in raw]
    try:
        cap = int(max_tests)
    except (TypeError, ValueError):
        cap = MAX_PREFLIGHT_TESTS
    cap = max(1, min(cap, HARD_MAX_PREFLIGHT_TESTS))
    selected: list[str] = []
    for token in tokens:
        candidate = token.strip().strip("`'\"")
        while candidate.startswith("./"):
            candidate = candidate[2:]
        if not candidate or ".." in candidate or not te.is_valid_selection_path(candidate):
            continue
        if candidate not in selected:
            selected.append(candidate)
    return selected[:cap]


def plan_preflight(selection: str | Sequence[str] | None, *, max_tests: int = MAX_PREFLIGHT_TESTS) -> dict[str, Any]:
    """Split a validated selection into backend/frontend runner inputs."""
    selected = normalise_selection(selection, max_tests=max_tests)
    backend = [path.removeprefix(BACKEND_PREFIX) for path in selected if path.startswith(BACKEND_PREFIX)]
    frontend = [path.removeprefix(FRONTEND_PREFIX) for path in selected if path.startswith(FRONTEND_PREFIX)]
    return {
        "schema_version": 1,
        "selected": selected,
        "backend": backend,
        "frontend": frontend,
        "max_tests": max(1, min(int(max_tests), HARD_MAX_PREFLIGHT_TESTS)),
    }


def _parse_exit_code(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw if raw is not None else "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _preflight_side_problem(
    side: str,
    payload: dict[str, Any] | None,
    expected_files: set[str],
) -> tuple[str | None, list[dict[str, Any]]]:
    if payload is None:
        return f"missing train-evidence report for the {side} preflight", []
    errors = [str(err) for err in (payload.get("parse_errors") or [])]
    if errors:
        return f"preflight {side} evidence parse error(s): {'; '.join(errors)}", []
    entries = [entry for entry in (payload.get("tests") or []) if isinstance(entry, dict)]
    if not entries:
        return f"empty preflight {side} evidence with no test records", []
    recorded = {str(entry.get("file")) for entry in entries if entry.get("file")}
    unexpected = sorted(recorded - expected_files)
    if unexpected:
        return f"preflight {side} evidence reports file(s) outside the planned selection: {', '.join(unexpected[:5])}", []
    missing = sorted(expected_files - recorded)
    if missing:
        return f"preflight {side} evidence is missing planned file(s): {', '.join(missing[:5])}", []
    return None, entries


def _plan_selection(plan: dict[str, Any]) -> list[str]:
    raw_selected = plan.get("selected") if isinstance(plan, dict) else None
    try:
        max_tests = int(plan.get("max_tests") or MAX_PREFLIGHT_TESTS) if isinstance(plan, dict) else MAX_PREFLIGHT_TESTS
    except (TypeError, ValueError):
        max_tests = MAX_PREFLIGHT_TESTS
    raw_list = [str(path) for path in raw_selected] if isinstance(raw_selected, list) else None
    return normalise_selection(raw_list, max_tests=max_tests)


def _preflight_sides(selected: Sequence[str]) -> list[tuple[str, str, set[str]]]:
    backend_files = {path for path in selected if path.startswith(BACKEND_PREFIX)}
    frontend_files = {path for path in selected if path.startswith(FRONTEND_PREFIX)}
    sides: list[tuple[str, str, set[str]]] = []
    if backend_files:
        sides.append(("backend", "preflight-backend", backend_files))
    if frontend_files:
        sides.append(("frontend", "preflight-frontend", frontend_files))
    return sides


def _collect_side_entries(
    sides: Sequence[tuple[str, str, set[str]]],
    by_shard: dict[str, dict[str, Any]],
    exit_codes: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int | None], str | None]:
    side_entries: dict[str, list[dict[str, Any]]] = {}
    recorded_codes: dict[str, int | None] = {}
    for side, shard, expected_files in sides:
        problem, entries = _preflight_side_problem(side, by_shard.get(shard), expected_files)
        if problem is not None:
            return side_entries, recorded_codes, problem
        code = _parse_exit_code(exit_codes.get(side))
        recorded_codes[side] = code
        if code is None:
            return side_entries, recorded_codes, f"missing exit code for the {side} preflight run"
        if code in te.TRANSIENT_EXIT_CODES:
            return side_entries, recorded_codes, f"preflight {side} exited with transient infrastructure code {code}; full validation will run"
        side_entries[side] = entries
    return side_entries, recorded_codes, None


def _failing_by_side(
    sides: Sequence[tuple[str, str, set[str]]],
    side_entries: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    return {side: [entry for entry in side_entries[side] if str(entry.get("outcome") or "") in te.FAILURE_OUTCOMES] for side, _shard, _files in sides}


def _failing_files(
    sides: Sequence[tuple[str, str, set[str]]],
    failures_by_side: dict[str, list[dict[str, Any]]],
) -> list[str]:
    return sorted({str(entry.get("file")) for side, _shard, _files in sides for entry in failures_by_side[side] if entry.get("file")})


def _nonzero_without_failing_outcome_reason(
    sides: Sequence[tuple[str, str, set[str]]],
    failures_by_side: dict[str, list[dict[str, Any]]],
    recorded_codes: dict[str, int | None],
) -> str | None:
    for side, _shard, _files in sides:
        code = recorded_codes[side]
        if not failures_by_side[side] and code != 0:
            return f"preflight {side} exited {code} without a recorded failing test outcome; not a code regression"
    return None


def _preflight_contradiction(
    sides: Sequence[tuple[str, str, set[str]]],
    failures_by_side: dict[str, list[dict[str, Any]]],
    recorded_codes: dict[str, int | None],
) -> str | None:
    for side, _shard, _files in sides:
        code = recorded_codes[side]
        if failures_by_side[side] and code == 0:
            return f"preflight {side} recorded failing tests with exit code 0; evidence is contradictory"
    return _nonzero_without_failing_outcome_reason(sides, failures_by_side, recorded_codes)


def decide_preflight(
    plan: dict[str, Any],
    evidence_dir: Path | None,
    exit_codes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Decide whether a targeted preflight reliably failed on the candidate.

    ``fast_fail`` is true ONLY when the evidence is complete and trustworthy:
    every selected file is represented, there are no parse errors, each side's
    exit code is non-transient, a side with failing test outcomes exited
    non-zero, and a side without failures exited zero. Missing evidence,
    transient infrastructure exit codes, contradictory exit codes and evidence
    covering files outside the selection are all ``inconclusive`` (fast_fail
    false), so the caller falls back to the full required validation.
    """
    selected = _plan_selection(plan)
    codes = exit_codes or {}
    decision: dict[str, Any] = {
        "schema_version": 1,
        "selection": selected,
        "failing_files": [],
        "fast_fail": False,
        "reliable": False,
        "outcome": "inconclusive",
        "exit_codes": {},
    }
    if not selected:
        return {**decision, "reason": "no valid target test selection for the preflight"}
    by_shard = load_reports(evidence_dir)
    sides = _preflight_sides(selected)
    side_entries, recorded_codes, problem = _collect_side_entries(sides, by_shard, codes)
    if problem is not None:
        return {**decision, "reason": problem, "exit_codes": recorded_codes}
    failures_by_side = _failing_by_side(sides, side_entries)
    if any(failures_by_side[side] for side, _shard, _files in sides):
        contradiction = _preflight_contradiction(sides, failures_by_side, recorded_codes)
        if contradiction is not None:
            return {**decision, "reason": contradiction, "exit_codes": recorded_codes}
        failing = _failing_files(sides, failures_by_side)
        if not failing:
            return {**decision, "reason": "preflight recorded failing outcomes with no failing test file", "exit_codes": recorded_codes}
        return {
            **decision,
            "outcome": "failed",
            "reliable": True,
            "fast_fail": True,
            "failing_files": failing,
            "reason": f"targeted preflight reproduced the failing test selection on the candidate ({len(failing)} failing file(s))",
            "exit_codes": recorded_codes,
        }
    nonzero = _nonzero_without_failing_outcome_reason(sides, failures_by_side, recorded_codes)
    if nonzero is not None:
        return {**decision, "reason": nonzero, "exit_codes": recorded_codes}
    return {
        **decision,
        "outcome": "passed",
        "reliable": True,
        "fast_fail": False,
        "reason": "targeted preflight passed; the full required validation will run",
        "exit_codes": recorded_codes,
    }


def _preflight_origin_jobs(selection: Sequence[str]) -> list[str]:
    """Derive the supported originating job(s) for a preflight selection.

    Only bounded-environment paths can reach a preflight, so the originating
    job is the unit-suite job for that environment. Carrying it into the next
    failure record keeps the record eligible for a later preflight.
    """
    environments = {te.selection_environment(path) for path in selection}
    jobs: set[str] = set()
    if "backend" in environments:
        jobs.add("backend-unit")
    if "frontend" in environments:
        jobs.add("frontend")
    return sorted(jobs)


def decide_from_preflight(preflight: dict[str, Any], admitted: Sequence[int]) -> dict[str, Any]:
    """Turn a reliable failed preflight into the standard triage decision shape.

    The failure is a candidate-only regression signal: it is reliable (the
    candidate composition genuinely fails the previously failing test(s)) but
    NOT attributed to any PR, so every admitted PR is notified without blame
    and no Branch Fixer repair is dispatched. A failing test file no admitted
    PR touched is still valid evidence here; no attribution is invented.
    """
    everyone = sorted(int(n) for n in admitted)
    outcome = str(preflight.get("outcome") or "")
    reliable = bool(preflight.get("reliable")) and outcome == "failed"
    selection = normalise_selection(
        [str(path) for path in (preflight.get("selection") or []) if isinstance(path, str)],
        max_tests=HARD_MAX_PREFLIGHT_TESTS,
    )
    failing_selection = normalise_selection(
        [str(path) for path in (preflight.get("failing_files") or []) if isinstance(path, str)],
        max_tests=HARD_MAX_PREFLIGHT_TESTS,
    )
    preflight_reason = " ".join(str(preflight.get("reason") or "").split())
    origin_jobs = _preflight_origin_jobs(failing_selection)
    if not reliable or not failing_selection:
        reason = preflight_reason or f"targeted preflight did not record a reliable failing-test result (outcome={outcome or 'missing'})"
        return _inconclusive(
            failed_jobs=["preflight"],
            reports=[],
            reason=reason,
            failing_files=[te.normalise_repo_path(path) for path in failing_selection],
            failing_selection=failing_selection,
            failing_origin_jobs=origin_jobs,
            notified=everyone,
            reliable=False,
        )
    normalised = sorted({te.normalise_repo_path(path) for path in failing_selection})
    reason = f"{preflight_reason or 'targeted preflight failed reliably'}; candidate-only regression signal, no PR attribution inferred"
    return {
        "schema_version": 1,
        "conclusive": False,
        "reliable": True,
        "reason": reason,
        "failed_jobs": ["preflight"],
        "reports": [],
        "failing_files": normalised,
        "failing_selection": failing_selection,
        "failing_origin_jobs": origin_jobs,
        "unattributed_files": normalised,
        "implicated": [],
        "notify": everyone,
        "attribution": None,
        "preflight": {
            "outcome": outcome,
            "selection": selection,
            "failing_files": failing_selection,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge-train conservative failure attribution and targeted preflight decisions")
    parser.add_argument("--mode", choices=("triage", "preflight-plan", "preflight-decide"), default="triage")
    parser.add_argument("--evidence-dir", default="")
    parser.add_argument("--pr-files", default="")
    parser.add_argument("--failed-jobs", default="")
    parser.add_argument("--admitted", default="")
    parser.add_argument("--blocked", default="false")
    parser.add_argument("--preflight-decision", default="")
    parser.add_argument("--selection", default="")
    parser.add_argument("--plan", default="")
    parser.add_argument("--backend-exit-code", default="")
    parser.add_argument("--frontend-exit-code", default="")
    parser.add_argument("--max-tests", type=int, default=MAX_PREFLIGHT_TESTS)
    parser.add_argument("--github-output", default="")
    parser.add_argument("--out", default="")
    return parser


def _preflight_plan_mode(args: argparse.Namespace, bases: Sequence[Path]) -> int:
    plan = plan_preflight(args.selection, max_tests=args.max_tests)
    text = json.dumps(plan, indent=2, sort_keys=True)
    if args.out:
        out_path = resolve_within(args.out, bases)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    output_path = resolve_within(args.github_output, bases) if args.github_output else None
    te.append_github_output(
        output_path,
        [
            ("backend_count", str(len(plan["backend"]))),
            ("frontend_count", str(len(plan["frontend"]))),
            ("total_count", str(len(plan["selected"]))),
            ("selection", " ".join(plan["selected"])),
        ],
    )
    print(json.dumps({"selected": len(plan["selected"]), "backend": len(plan["backend"]), "frontend": len(plan["frontend"])}, sort_keys=True))
    return 0


def _preflight_decide_mode(args: argparse.Namespace, bases: Sequence[Path]) -> int:
    plan_path = resolve_within(args.plan, bases)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"merge_train_triage: cannot read the preflight plan: {exc}", file=sys.stderr)
        return 2
    if not isinstance(plan, dict):
        print("merge_train_triage: the preflight plan is not a JSON object", file=sys.stderr)
        return 2
    evidence_dir = resolve_within(args.evidence_dir, bases) if args.evidence_dir else None
    decision = decide_preflight(
        plan,
        evidence_dir,
        {"backend": args.backend_exit_code, "frontend": args.frontend_exit_code},
    )
    text = json.dumps(decision, indent=2, sort_keys=True)
    if args.out:
        out_path = resolve_within(args.out, bases)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    output_path = resolve_within(args.github_output, bases) if args.github_output else None
    te.append_github_output(
        output_path,
        [
            ("outcome", decision["outcome"]),
            ("reliable", "true" if decision["reliable"] else "false"),
            ("fast_fail", "true" if decision["fast_fail"] else "false"),
            ("failing_files", ",".join(decision["failing_files"])),
            ("reason", " ".join(str(decision["reason"]).split())),
        ],
    )
    print(json.dumps({k: decision[k] for k in ("outcome", "reliable", "fast_fail", "failing_files", "reason")}, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bases = _allowed_bases()
    if args.mode == "preflight-plan":
        return _preflight_plan_mode(args, bases)
    if args.mode == "preflight-decide":
        return _preflight_decide_mode(args, bases)
    if args.preflight_decision:
        decision_path = resolve_within(args.preflight_decision, bases)
        try:
            payload = json.loads(decision_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"merge_train_triage: cannot read the preflight decision: {exc}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("merge_train_triage: the preflight decision is not a JSON object", file=sys.stderr)
            return 2
        decision = decide_from_preflight(payload, _parse_admitted(args.admitted))
    else:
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
