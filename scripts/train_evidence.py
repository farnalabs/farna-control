#!/usr/bin/env python3
"""Structured, sanitised merge-train test evidence helpers.

The merge train used to scrape a failing run's console log (``gh run view
--log-failed``) to guess which files a failure named. Console logs are noisy,
contain secrets and machine paths, and scraping an in-progress run is racy. This
module replaces that with a small, sanitised, machine-readable evidence format
derived from the test runners' own reports (pytest JUnit XML, vitest JSON) and
with helpers the train uses to reason about it:

``collect``
    Parse one or more runner reports into the downstream contract::

        {
          "schema_version": 1,
          "shard": "<shard name>",
          "suite": "python" | "vitest",
          "tests": [
            {"file": "<repo-relative file>", "seconds": <number>,
             "outcome": "passed" | "failed" | "error" | "skipped"}
          ]
        }

    Only those three fields per test survive. Test names, messages, tracebacks,
    stdout, stderr and machine paths are deliberately dropped (sanitised): the
    evidence carries what the train needs to attribute a failure and nothing
    that could leak runner-local or sensitive output.

``classify-retry``
    Decide whether a failed shard MAY be retried. A retry is allowed ONLY when
    no test recorded a ``failed``/``error`` outcome AND the process exit code is
    a proven transient infrastructure kill (124 timeout, 137 SIGKILL/OOM, 143
    SIGTERM - the report may be missing because the process was killed before
    writing it). Any assertion/product failure, or any non-transient exit code,
    is ``no-retry`` - an assertion is never retried into green.

``fingerprint`` / ``fingerprint-guard``
    A canonical fingerprint of the exact train inputs: base SHA, ordered PR
    heads, composed tree SHA, workflow/script versions and the environment
    versions. ``fingerprint-guard`` compares it with fingerprints recorded on
    earlier failures to avoid re-validating an unchanged deterministic failure,
    with a bounded TTL so the queue can never be wedged by stale evidence.
    ``check_known_failing_guard`` applies the same recorded markers to the
    pre-build composition inputs (base SHA, ordered source heads, asset hashes
    and environment), so admission can park an unchanged known-failing
    composition before spending a full validation.

``attribute``
    Map failing test files to admitted PRs conservatively. Attribution is
    ``conclusive`` ONLY when there is test-level failure evidence and EVERY
    failing file is touched by at least one admitted PR. Anything else is
    unknown, and the caller must not dispatch a blanket repair for unknowns.

Standard library only, no network, no writes except an optional ``--out``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

#: Outcomes permitted by the downstream evidence contract.
OUTCOMES = ("passed", "failed", "error", "skipped")

#: Outcomes that mean a test itself failed (never retry-eligible).
FAILURE_OUTCOMES = frozenset({"failed", "error"})

#: Exit codes that prove a transient infrastructure kill (timeout/SIGKILL/SIGTERM).
TRANSIENT_EXIT_CODES = frozenset({124, 137, 143})

#: Marker carrying a recorded failure fingerprint on a PR comment.
FINGERPRINT_MARKER_PREFIX = "<!-- merge-train-failure-fingerprint:"
FINGERPRINT_MARKER_RE = re.compile(r"<!--\s*merge-train-failure-fingerprint:([0-9a-f]{64}):([0-9a-f]{64}):(\d+)\s*-->")

#: Marker on the admission-side comment that parks an unchanged known-failing
#: composition. Carries the composition's inputs fingerprint AND the recorded
#: failure-marker epoch of the cycle being parked, so a repeat run within one
#: cycle does not re-post the notice while a new failure cycle does.
PARK_MARKER_PREFIX = "<!-- merge-train-known-failing-park:"
PARK_MARKER_RE = re.compile(r"<!--\s*merge-train-known-failing-park:([0-9a-f]{64}):(\d+)\s*-->")

#: Marker carried in the same durable failure-record comment as the failure
#: fingerprint: the previously failing test selection a later candidate can be
#: preflighted with, plus the validation job(s) that observed the failure (the
#: environment provenance). Removing the record comment removes the selection
#: too. An empty selection still emits this marker so a newer record clears an
#: older selection instead of letting it survive.
FAILING_FILES_MARKER_PREFIX = "<!-- merge-train-failing-files:"
FAILING_FILES_MARKER_RE = re.compile(r"<!--\s*merge-train-failing-files:([0-9a-f]{64}):([0-9a-f]{64}):(\d+):([A-Za-z0-9._/\-,]*)(?::([A-Za-z0-9._,\-]*))?\s*-->")
_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]+$")

#: Validation jobs whose environment the bounded targeted preflight reproduces.
#: Any failure originating in another job (integration, tier1b, bdd,
#: backend-non-unit, ...) is never preflighted and falls back to full
#: validation, because running its tests in the minimal preflight environment
#: would turn a missing service into a misleading "reliable" test failure.
BACKEND_UNIT_JOBS = frozenset({"backend-unit"})
FRONTEND_UNIT_JOBS = frozenset({"frontend", "frontend-unit-parity"})
PREFLIGHT_SUPPORTED_JOBS = BACKEND_UNIT_JOBS | FRONTEND_UNIT_JOBS

#: Marker recording a targeted preflight outcome. It carries the composition's
#: inputs fingerprint so a changed input invalidates a cached result.
PREFLIGHT_MARKER_PREFIX = "<!-- merge-train-preflight:"
PREFLIGHT_MARKER_RE = re.compile(r"<!--\s*merge-train-preflight:([0-9a-f]{64}):(passed|failed):(\d+)\s*-->")

#: The only repo-relative test paths a bounded targeted preflight may execute.
#: Only the suites the minimal preflight environment can actually run are
#: allowed: backend unit tests (no Postgres/Redis needed) and frontend vitest
#: specs under frontend/src (the Playwright e2e specs under frontend/tests are
#: NOT vitest and must never be selected).
TEST_SELECTION_RE = re.compile(
    r"^(?:backend/tests/unit/(?:[A-Za-z0-9._\-]+/)*test_[A-Za-z0-9._\-]+\.py"
    r"|frontend/src/(?:[A-Za-z0-9._\-]+/)*[A-Za-z0-9._\-]+\.(?:spec|test)\.(?:ts|tsx|js|jsx))$"
)

#: A repo-relative path: no drive letters, URLs, absolute roots or parent escapes.
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")

#: Marker directory that starts a repo-relative tail inside an ABSOLUTE runner
#: workspace path (GitHub-hosted runners and generic homes). Applied only to
#: absolute paths so a relative path that merely contains a nested ``scripts/``
#: or ``frontend/`` directory is never truncated.
_WORKSPACE_MARKER_RE = re.compile(r"/(?=(?:backend|frontend|scripts|\.github)/)")


def append_github_output(path: Path | str | None, pairs: Sequence[tuple[str, str]]) -> None:
    """Append ``key=value`` lines to a GitHub Actions output file, if given."""
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _round_seconds(value: Any) -> float:
    """Return a bounded, non-negative number of seconds rounded to 3 places."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(seconds) or seconds < 0:
        return 0.0
    return round(min(seconds, 86400.0), 3)


def _outcome(raw: Any) -> str:
    """Normalise a runner's outcome string to one of :data:`OUTCOMES`."""
    value = str(raw or "").strip().lower()
    if value in ("failed", "failure"):
        return "failed"
    if value in ("error", "errored"):
        return "error"
    if value in ("skipped", "pending", "todo", "disabled", "xfail"):
        return "skipped"
    return "passed"


def repo_relative(raw_path: str, root: str = "") -> str | None:
    """Normalise ``raw_path`` to a repo-relative path, or ``None`` if unsafe.

    ``root`` (for example ``backend``) is prefixed when the runner reported a
    path relative to that working directory. Absolute workspace prefixes are
    reduced to their repo-relative tail. Anything still absolute, a URL, or
    containing a parent escape is rejected - sanitised evidence never carries a
    machine path.
    """
    if not isinstance(raw_path, str):
        return None
    path = raw_path.strip().strip("`'\"").replace("\\", "/")
    if not path or "://" in path:
        return None
    if path.startswith("/") or re.match(r"^[A-Za-z]:/", path):
        marker = _WORKSPACE_MARKER_RE.search(path)
        if marker:
            path = path[marker.end() :]
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/") or ".." in path.split("/"):
        return None
    root = root.strip("/")
    if root and not path.startswith(root + "/") and not path.startswith(root + "."):
        path = f"{root}/{path}"
    if path.startswith("/") or ".." in path.split("/"):
        return None
    if not _SAFE_PATH_RE.match(path):
        return None
    return path


def _pytest_file(case: ET.Element, root: str) -> str | None:
    """Extract the repo-relative file for a pytest ``<testcase>`` element."""
    file_attr = case.get("file") or ""
    if file_attr:
        return repo_relative(file_attr, root)
    classname = (case.get("classname") or "").strip()
    if not classname:
        return None
    parts = [part for part in classname.split(".") if part]
    # A trailing CamelCase segment is a test class, not a module component.
    if parts and parts[-1][:1].isupper():
        parts = parts[:-1]
    if not parts:
        return None
    return repo_relative(f"{'/'.join(parts)}.py", root)


def parse_junit(text: str, root: str = "") -> list[dict[str, Any]]:
    """Parse pytest JUnit XML into sanitised evidence entries.

    Only ``file``, ``seconds`` and ``outcome`` are emitted; names, messages,
    tracebacks and stdout/stderr from the XML are discarded.
    """
    root_el = ET.fromstring(text)  # noqa: S314 - trusted runner-produced report; raises ET.ParseError on malformed XML
    tests: list[dict[str, Any]] = []
    for case in root_el.iter("testcase"):
        file_path = _pytest_file(case, root)
        if file_path is None:
            continue
        seconds = _round_seconds(case.get("time"))
        if case.find("failure") is not None:
            outcome = "failed"
        elif case.find("error") is not None:
            outcome = "error"
        elif case.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        tests.append({"file": file_path, "seconds": seconds, "outcome": outcome})
    return tests


_VITEST_OUTCOME = {
    "passed": "passed",
    "failed": "failed",
    "pending": "skipped",
    "skipped": "skipped",
    "todo": "skipped",
    "disabled": "skipped",
}


def _vitest_outcome(assertion: dict[str, Any]) -> str:
    raw_status = str(assertion.get("status") or "").strip().lower()
    if raw_status in _VITEST_OUTCOME:
        return _VITEST_OUTCOME[raw_status]
    return "failed" if raw_status else "passed"


def _vitest_assertion_entries(file_path: str, assertions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    tests: list[dict[str, Any]] = []
    assertion_failed = False
    for assertion in assertions:
        outcome = _vitest_outcome(assertion)
        if outcome == "failed":
            assertion_failed = True
        tests.append(
            {
                "file": file_path,
                "seconds": _round_seconds(float(assertion.get("duration") or 0) / 1000.0),
                "outcome": outcome,
            }
        )
    return tests, assertion_failed


def _vitest_suite_error_seconds(result: dict[str, Any]) -> float:
    start = result.get("startTime")
    end = result.get("endTime")
    if isinstance(start, (int, float)) and isinstance(end, (int, float)):
        return _round_seconds((float(end) - float(start)) / 1000.0)
    return 0.0


def _vitest_result_tests(result: dict[str, Any], root: str) -> list[dict[str, Any]]:
    file_path = repo_relative(str(result.get("name") or ""), root)
    if file_path is None:
        return []
    assertions = [a for a in (result.get("assertionResults") or []) if isinstance(a, dict)]
    tests, assertion_failed = _vitest_assertion_entries(file_path, assertions)
    if str(result.get("status") or "").lower() != "failed":
        return tests
    if not assertions:
        # A suite-level failure (import/collection error) with no test cases.
        tests.append({"file": file_path, "seconds": _vitest_suite_error_seconds(result), "outcome": "error"})
    elif not assertion_failed:
        tests.append({"file": file_path, "seconds": 0.0, "outcome": "error"})
    return tests


def parse_vitest_json(text: str, root: str = "") -> list[dict[str, Any]]:
    """Parse a vitest JSON report into sanitised evidence entries."""
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("vitest report is not a JSON object")
    tests: list[dict[str, Any]] = []
    for result in payload.get("testResults") or []:
        if not isinstance(result, dict):
            continue
        tests.extend(_vitest_result_tests(result, root))
    return tests


def _dedupe(tests: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable de-duplication on the full contract tuple."""
    seen: set[tuple[str, float, str]] = set()
    unique: list[dict[str, Any]] = []
    for entry in tests:
        key = (entry["file"], entry["seconds"], entry["outcome"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


def summarise(tests: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Return per-outcome counts and total recorded seconds."""
    counts = dict.fromkeys(OUTCOMES, 0)
    total_seconds = 0.0
    for entry in tests:
        counts[entry["outcome"]] = counts.get(entry["outcome"], 0) + 1
        total_seconds += float(entry["seconds"])
    return {
        "tests_count": len(tests),
        "counts": counts,
        "total_seconds": round(total_seconds, 3),
        "has_failures": bool(counts.get("failed") or counts.get("error")),
        "failing_files": sorted({e["file"] for e in tests if e["outcome"] in FAILURE_OUTCOMES}),
    }


def collect_reports(reports: Sequence[Path], root: str, suite: str, shard: str) -> dict[str, Any]:
    """Build the contract payload from ``reports`` (JUnit XML or vitest JSON)."""
    tests: list[dict[str, Any]] = []
    errors: list[str] = []
    for report in reports:
        name = report.name
        if not report.exists():
            errors.append(f"missing report: {name}")
            continue
        try:
            text = report.read_text(encoding="utf-8", errors="replace")
            if report.suffix.lower() == ".xml":
                tests.extend(parse_junit(text, root))
            elif report.suffix.lower() == ".json":
                tests.extend(parse_vitest_json(text, root))
            else:
                errors.append(f"unsupported report type: {name}")
        except (ET.ParseError, ValueError):
            errors.append(f"unparseable report: {name}")
    tests = _dedupe(tests)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "shard": shard,
        "suite": suite,
        "summarised": summarise(tests),
        "parse_errors": errors,
        "tests": tests,
    }
    return payload


def classify_retry(exit_code: int, tests: Sequence[dict[str, Any]], readable_evidence: bool) -> tuple[str, str]:
    """Return ``("retry" | "no-retry", reason)`` for a failed shard attempt.

    Retry requires BOTH a proven transient exit code and the absence of any
    test-level failure outcome. A test assertion (or any failure the evidence
    cannot prove transient) is never retried.
    """
    failures = [e for e in tests if e.get("outcome") in FAILURE_OUTCOMES]
    if failures:
        files = sorted({e["file"] for e in failures})[:5]
        return "no-retry", f"test-level failure recorded ({len(failures)} outcome(s) in {', '.join(files)}) - never retried into green"
    if exit_code in TRANSIENT_EXIT_CODES:
        if readable_evidence:
            return "retry", f"no test-level failure and transient exit code {exit_code}"
        return "retry", f"no readable report (process killed) and transient exit code {exit_code}"
    if not readable_evidence:
        return "no-retry", "no readable test evidence and no proven transient infrastructure signal"
    return "no-retry", f"no test-level failure but exit code {exit_code} is not a proven transient infrastructure signal"


# --- fingerprint ---------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def canonical_json(payload: Any) -> str:
    """Deterministic JSON: sorted keys, compact separators, no ASCII escaping."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def parse_heads(raw_heads: str) -> list[list[Any]]:
    """Parse ``"12:sha,13:sha"`` into ``[[12, "sha"], [13, "sha"]]`` keeping order."""
    heads: list[list[Any]] = []
    for raw_item in raw_heads.split(","):
        entry = raw_item.strip()
        if not entry:
            continue
        number, sep, sha = entry.partition(":")
        if not sep or not number.isdigit() or not re.fullmatch(r"[0-9a-f]{7,64}", sha):
            raise ValueError(f"invalid head entry: {entry!r}")
        heads.append([int(number), sha])
    return heads


def _asset_versions(repo_root: Path, assets: Sequence[str]) -> dict[str, str]:
    """Content hashes of the workflow/script files that shape validation."""
    workflow_versions: dict[str, str] = {}
    for asset in assets:
        asset_path = repo_root / asset
        if not asset_path.is_file():
            raise FileNotFoundError(f"fingerprint asset missing: {asset}")
        workflow_versions[asset] = f"sha256:{_sha256_file(asset_path)}"
    return workflow_versions


def _normalised_heads(heads: Sequence[Sequence[Any]]) -> list[list[Any]]:
    return [[int(n), str(sha)] for n, sha in heads]


def compute_inputs_fingerprint(
    *,
    base_sha: str,
    heads: Sequence[Sequence[Any]],
    repo_root: Path,
    assets: Sequence[str],
    environment: dict[str, str],
) -> dict[str, Any]:
    """Compute the pre-build composition fingerprint (no composed tree yet).

    ``inputs_fingerprint`` covers base SHA + ordered source heads + asset
    versions + environment. It is the exact same value ``compute_fingerprint``
    derives for the same inputs, so admission can compare a candidate
    composition against recorded failure markers BEFORE the train branch is
    composed, without needing the composed tree SHA.
    """
    workflow_versions = _asset_versions(repo_root, assets)
    inputs_payload = {
        "base_sha": base_sha.strip(),
        "ordered_heads": _normalised_heads(heads),
        "workflow_versions": workflow_versions,
        "environment": {str(k): str(v) for k, v in sorted(environment.items())},
    }
    inputs_fingerprint = _sha256_bytes(canonical_json(inputs_payload).encode("utf-8"))
    return {
        "schema_version": SCHEMA_VERSION,
        "inputs_fingerprint": inputs_fingerprint,
        "components": inputs_payload,
    }


def compute_fingerprint(
    *,
    base_sha: str,
    tree_sha: str,
    heads: Sequence[Sequence[Any]],
    repo_root: Path,
    assets: Sequence[str],
    environment: dict[str, str],
) -> dict[str, Any]:
    """Compute the exact train-input fingerprint.

    ``inputs_fingerprint`` covers base + ordered heads + asset versions +
    environment; ``train_fingerprint`` additionally covers the composed tree.
    Asset versions are content hashes of the workflow and script files that
    shape validation, so a workflow change invalidates a recorded fingerprint.
    """
    components: dict[str, Any] = {
        "base_sha": base_sha.strip(),
        "ordered_heads": _normalised_heads(heads),
        "tree_sha": tree_sha.strip(),
        "workflow_versions": _asset_versions(repo_root, assets),
        "environment": {str(k): str(v) for k, v in sorted(environment.items())},
    }
    inputs_payload = {k: components[k] for k in ("base_sha", "ordered_heads", "workflow_versions", "environment")}
    inputs_fingerprint = _sha256_bytes(canonical_json(inputs_payload).encode("utf-8"))
    train_fingerprint = _sha256_bytes(canonical_json(components).encode("utf-8"))
    return {
        "schema_version": SCHEMA_VERSION,
        "inputs_fingerprint": inputs_fingerprint,
        "train_fingerprint": train_fingerprint,
        "components": components,
    }


def format_park_marker(inputs_fingerprint: str, recorded_epoch: int) -> str:
    """Render the admission park-comment marker for one failure-marker cycle."""
    return f"{PARK_MARKER_PREFIX}{inputs_fingerprint}:{recorded_epoch} -->"


def has_park_marker(comments: Sequence[dict[str, Any]], inputs_fingerprint: str, recorded_epoch: int) -> bool:
    """True when a comment carries the park marker for this composition cycle."""
    return any(match.group(1) == inputs_fingerprint and int(match.group(2)) == recorded_epoch for comment in comments for match in PARK_MARKER_RE.finditer(str(comment.get("body") or "")))


def format_marker(inputs_fingerprint: str, train_fingerprint: str, recorded_epoch: int) -> str:
    """Render the durable failure-fingerprint PR comment marker."""
    return f"{FINGERPRINT_MARKER_PREFIX}{inputs_fingerprint}:{train_fingerprint}:{recorded_epoch} -->"


def parse_markers(comments: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract recorded failure fingerprints from PR comment payloads."""
    markers: list[dict[str, Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        markers.extend(
            {
                "inputs_fingerprint": match.group(1),
                "train_fingerprint": match.group(2),
                "recorded_epoch": int(match.group(3)),
                "created_at": comment.get("created_at"),
            }
            for match in FINGERPRINT_MARKER_RE.finditer(body)
        )
    return markers


def is_valid_selection_path(path: str) -> bool:
    """True when ``path`` is an allowed bounded-preflight test file path."""
    return bool(TEST_SELECTION_RE.fullmatch(str(path or "")))


def selection_path(failing_file: str) -> str | None:
    """Map a normalised failing-test file to a repo-root selection path.

    Evidence records backend files with a leading ``backend/`` stripped
    (``tests/unit/test_x.py``); the targeted preflight runs from the package
    working directory, so it needs the repo-root form (``backend/tests/...``).
    Anything outside the bounded allowlist is dropped rather than guessed.
    """
    raw = str(failing_file or "").strip().strip("`'\"").replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/") or ".." in raw.split("/"):
        return None
    if not raw.startswith(("backend/", "frontend/")):
        if raw.endswith(".py"):
            raw = f"backend/{raw}"
        else:
            return None
    if not is_valid_selection_path(raw):
        return None
    return raw


def selection_paths(failing_files: Iterable[str]) -> list[str]:
    """Return the valid repo-root test selection paths for ``failing_files``."""
    return sorted({path for item in failing_files if (path := selection_path(str(item))) is not None})


def _valid_fingerprint(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", value or ""))


def _normalise_origin_jobs(origin_jobs: Iterable[str] | None) -> list[str]:
    """Return sorted, validated job-name strings (unknown shapes dropped)."""
    jobs: set[str] = set()
    for item in origin_jobs or ():
        name = str(item or "").strip()
        if name and _JOB_NAME_RE.fullmatch(name):
            jobs.add(name)
    return sorted(jobs)


def format_failing_files_marker(
    inputs_fingerprint: str,
    train_fingerprint: str,
    recorded_epoch: int,
    files: Iterable[str],
    origin_jobs: Iterable[str] | None = None,
) -> str:
    """Render the failing-test selection marker for a recorded failure.

    ``origin_jobs`` records the validation job(s) that observed the failure so
    a later preflight can require an environment match. An empty selection is
    still rendered (with an empty file list) so the newest record clears any
    older recorded selection.
    """
    selected = selection_paths(files)
    jobs = _normalise_origin_jobs(origin_jobs)
    return f"{FAILING_FILES_MARKER_PREFIX}{inputs_fingerprint}:{train_fingerprint}:{int(recorded_epoch)}:{','.join(selected)}:{','.join(jobs)} -->"


def format_failure_record(
    inputs_fingerprint: str,
    train_fingerprint: str,
    recorded_epoch: int,
    files: Iterable[str],
    origin_jobs: Iterable[str] | None = None,
) -> str:
    """Render the durable failure-record comment body (fingerprint + selection).

    Both markers live in ONE comment so deleting the record removes the
    previously failing selection with it. The failing-files marker is ALWAYS
    emitted, even with an empty selection, so a newer failure clears an older
    selection instead of leaving it to be picked up by a later composition.
    """
    if not _valid_fingerprint(inputs_fingerprint) or not _valid_fingerprint(train_fingerprint):
        raise ValueError("failure record requires 64-character hex fingerprints")
    lines = [
        format_marker(inputs_fingerprint, train_fingerprint, recorded_epoch),
        format_failing_files_marker(inputs_fingerprint, train_fingerprint, recorded_epoch, files, origin_jobs),
    ]
    return "\n".join(lines)


def parse_failing_files_markers(comments: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract recorded failing-test selections and origins from PR comments."""
    markers: list[dict[str, Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        for match in FAILING_FILES_MARKER_RE.finditer(body):
            files = [entry for entry in match.group(4).split(",") if is_valid_selection_path(entry)]
            jobs = [entry for entry in (match.group(5) or "").split(",") if _JOB_NAME_RE.fullmatch(entry)]
            markers.append(
                {
                    "inputs_fingerprint": match.group(1),
                    "train_fingerprint": match.group(2),
                    "recorded_epoch": int(match.group(3)),
                    "files": sorted(set(files)),
                    "origin_jobs": sorted(set(jobs)),
                }
            )
    return markers


def latest_failing_selection(comments: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the most recent recorded failing-test selection, or ``None``.

    Selection is a hint for a targeted preflight, not a verdict: it remains
    usable when the composition fingerprint changed (moved main, new push,
    asset change, TTL expiry) so the re-admitted candidate can be preflighted.

    Selection is scoped to the NEWEST failure-record epoch across BOTH marker
    kinds: a newer failure record with an empty selection (a clearing marker),
    or a newer failure-fingerprint marker with no failing-files marker at all
    (a legacy-shaped record), returns ``None`` so an older selection from an
    unrelated failure is never reused.
    """
    fingerprint_markers = parse_markers(comments)
    file_markers = parse_failing_files_markers(comments)
    epochs = [marker["recorded_epoch"] for marker in fingerprint_markers] + [marker["recorded_epoch"] for marker in file_markers]
    if not epochs:
        return None
    latest_epoch = max(epochs)
    latest = [marker for marker in file_markers if marker["recorded_epoch"] == latest_epoch]
    files = sorted({name for marker in latest for name in marker["files"]})
    if not latest or not files:
        return None
    jobs = sorted({job for marker in latest for job in marker["origin_jobs"]})
    return {
        "inputs_fingerprint": latest[0]["inputs_fingerprint"],
        "train_fingerprint": latest[0]["train_fingerprint"],
        "recorded_epoch": latest_epoch,
        "files": files,
        "origin_jobs": jobs,
    }


def selection_environment(path: str) -> str | None:
    """Classify an allowed preflight path by the job environment it needs."""
    if path.startswith("backend/tests/unit/"):
        return "backend"
    if path.startswith("frontend/src/"):
        return "frontend"
    return None


def preflight_environment_reason(selection: Iterable[str], origin_jobs: Iterable[str] | None) -> str | None:
    """Return why a recorded selection cannot be preflighted, or ``None``.

    The bounded preflight job only reproduces the backend-unit and frontend
    vitest environments. A selection is eligible ONLY when it is non-empty and
    every originating job matches those environments (and each file belongs to
    the corresponding job). Anything else falls back to full validation.
    """
    selected = [path for path in selection if is_valid_selection_path(path)]
    if not selected:
        return "no valid target test selection for the preflight"
    origins = set(_normalise_origin_jobs(origin_jobs))
    if not origins:
        return "recorded failure has no originating validation job; full validation will run"
    unsupported = sorted(origins - PREFLIGHT_SUPPORTED_JOBS)
    if unsupported:
        return f"originating validation job(s) {', '.join(unsupported)} are not reproduced by the bounded preflight environment; full validation will run"
    environments = {selection_environment(path) for path in selected}
    if "backend" in environments and not (origins & BACKEND_UNIT_JOBS):
        return "recorded selection includes backend unit tests but did not originate in the backend-unit job; full validation will run"
    if "frontend" in environments and not (origins & FRONTEND_UNIT_JOBS):
        return "recorded selection includes frontend unit tests but did not originate in a frontend unit job; full validation will run"
    return None


def format_preflight_marker(inputs_fingerprint: str, outcome: str, recorded_epoch: int) -> str:
    """Render the durable targeted-preflight outcome marker."""
    if outcome not in ("passed", "failed"):
        raise ValueError(f"invalid preflight outcome: {outcome!r}")
    if not _valid_fingerprint(inputs_fingerprint):
        raise ValueError("preflight marker requires a 64-character hex inputs fingerprint")
    return f"{PREFLIGHT_MARKER_PREFIX}{inputs_fingerprint}:{outcome}:{int(recorded_epoch)} -->"


def format_preflight_record(
    inputs_fingerprint: str,
    outcome: str,
    recorded_epoch: int,
    *,
    reason: str = "",
    failing_files: Iterable[str] = (),
) -> str:
    """Render the durable commentary body recording a preflight outcome."""
    marker = format_preflight_marker(inputs_fingerprint, outcome, recorded_epoch)
    lines = [
        "Merge train targeted preflight record (diagnostic evidence only; never a substitute for full validation).",
        f"- Outcome: {outcome}",
    ]
    selected = selection_paths(failing_files)
    if selected:
        lines.append(f"- Failing test files: {', '.join(selected)}")
    if reason:
        lines.append(f"- Reason: {' '.join(str(reason).split())}")
    lines.extend(["", marker])
    return "\n".join(lines)


def parse_preflight_markers(comments: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract recorded targeted-preflight outcomes from PR comments."""
    markers: list[dict[str, Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        markers.extend(
            {
                "inputs_fingerprint": match.group(1),
                "outcome": match.group(2),
                "recorded_epoch": int(match.group(3)),
            }
            for match in PREFLIGHT_MARKER_RE.finditer(body)
        )
    return markers


def latest_preflight_outcome(comments: Sequence[dict[str, Any]], inputs_fingerprint: str) -> dict[str, Any] | None:
    """Return the latest preflight outcome for ``inputs_fingerprint`` only.

    A marker recorded for a different inputs fingerprint (a changed base, head,
    asset or environment) is ignored, so a changed input invalidates it.
    """
    matching = [marker for marker in parse_preflight_markers(comments) if marker["inputs_fingerprint"] == inputs_fingerprint]
    if not matching:
        return None
    return max(matching, key=lambda marker: marker["recorded_epoch"])


def _comment_epoch(comment: dict[str, Any], marker_epoch: int) -> int:
    """Return the marker epoch, falling back to the comment's created_at."""
    if marker_epoch > 0:
        return marker_epoch
    created = comment.get("created_at")
    if isinstance(created, str) and created:
        try:
            parsed = dt.datetime.fromisoformat(created)
            return int(parsed.timestamp())
        except ValueError:
            return 0
    return 0


def _marker_ages(
    match: re.Match[str],
    comment: dict[str, Any],
    *,
    inputs_fingerprint: Any,
    train_fingerprint: Any,
    now_epoch: int,
    future_skew_seconds: int,
) -> tuple[int, int] | None:
    """Return ``(age_seconds, recorded_epoch)`` for a matching marker, else None."""
    inputs_fp, train_fp, marker_epoch = match.group(1), match.group(2), int(match.group(3))
    if inputs_fp != inputs_fingerprint:
        return None
    if train_fingerprint is not None and train_fp != train_fingerprint:
        return None
    recorded = _comment_epoch(comment, marker_epoch)
    if recorded <= 0:
        return None
    age = now_epoch - recorded
    if age < -future_skew_seconds:
        return None
    return max(age, 0), recorded


def _matching_marker_ages(
    *,
    inputs_fingerprint: Any,
    train_fingerprint: Any,
    comments: Sequence[dict[str, Any]],
    now_epoch: int,
    future_skew_seconds: int,
) -> Iterable[tuple[int, int]]:
    """Yield ``(age_seconds, recorded_epoch)`` of every matching failure marker.

    ``train_fingerprint=None`` matches on the inputs fingerprint alone, which is
    what admission can compute before the train branch is composed.
    """
    for comment in comments:
        body = str(comment.get("body") or "")
        for match in FINGERPRINT_MARKER_RE.finditer(body):
            marker_age = _marker_ages(
                match,
                comment,
                inputs_fingerprint=inputs_fingerprint,
                train_fingerprint=train_fingerprint,
                now_epoch=now_epoch,
                future_skew_seconds=future_skew_seconds,
            )
            if marker_age is not None:
                yield marker_age


def _fresh_and_expired_ages(
    marker_ages: Iterable[tuple[int, int]],
    ttl_seconds: int,
) -> tuple[int | None, int | None, int | None]:
    fresh_age: int | None = None
    fresh_epoch: int | None = None
    expired_age: int | None = None
    for age, epoch in marker_ages:
        if age <= ttl_seconds:
            if fresh_age is None or age < fresh_age:
                fresh_age = age
                fresh_epoch = epoch
        elif expired_age is None or age < expired_age:
            expired_age = age
    return fresh_age, fresh_epoch, expired_age


def _guard_verdict(
    marker_ages: Iterable[tuple[int, int]],
    *,
    ttl_minutes: int,
    fresh_label: str,
    none_label: str,
) -> dict[str, Any]:
    ttl_seconds = max(1, ttl_minutes) * 60
    fresh_age, fresh_epoch, expired_age = _fresh_and_expired_ages(marker_ages, ttl_seconds)
    if fresh_age is not None:
        return {
            "blocked": True,
            "reason": f"{fresh_label} recorded {fresh_age // 60}m ago (within the {ttl_minutes}m liveness window)",
            "age_seconds": fresh_age,
            "recorded_epoch": fresh_epoch,
        }
    if expired_age is not None:
        return {
            "blocked": False,
            "reason": f"recorded failure fingerprint is {expired_age // 60}m old (outside the {ttl_minutes}m liveness window) - revalidating",
            "age_seconds": expired_age,
            "recorded_epoch": None,
        }
    return {
        "blocked": False,
        "reason": f"no matching recorded {none_label} - revalidating",
        "age_seconds": None,
        "recorded_epoch": None,
    }


#: A future-dated marker (clock skew, or a planted comment) is invalid: never
#: let it extend a block beyond the TTL.
_FUTURE_SKEW_SECONDS = 300


def check_fingerprint_guard(
    current: dict[str, Any],
    comments: Sequence[dict[str, Any]],
    *,
    ttl_minutes: int,
    now_epoch: int,
) -> dict[str, Any]:
    """Decide whether an unchanged deterministic failure may skip revalidation.

    Blocked (no revalidation) only when a recorded failure marker matches BOTH
    fingerprints exactly AND is no older than ``ttl_minutes``. A changed input
    (new base, head, tree, workflow or environment) or an expired marker allows
    revalidation - the bounded escape for changed inputs and liveness.
    """
    ages = _matching_marker_ages(
        inputs_fingerprint=current.get("inputs_fingerprint"),
        train_fingerprint=current.get("train_fingerprint"),
        comments=comments,
        now_epoch=now_epoch,
        future_skew_seconds=_FUTURE_SKEW_SECONDS,
    )
    return _guard_verdict(ages, ttl_minutes=ttl_minutes, fresh_label="identical failure fingerprint", none_label="failure fingerprint")


def check_known_failing_guard(
    inputs_fingerprint: str,
    comments: Sequence[dict[str, Any]],
    *,
    ttl_minutes: int,
    now_epoch: int,
) -> dict[str, Any]:
    """Decide whether an unchanged recorded known-failing composition is parked.

    Admission does not have the composed tree SHA yet, so this matches the
    recorded failure markers on the ``inputs_fingerprint`` alone: base SHA,
    ordered pinned source heads, asset hashes and environment. Any change to one
    of those inputs, an expired marker, or a removed marker allows revalidation.
    """
    ages = _matching_marker_ages(
        inputs_fingerprint=inputs_fingerprint,
        train_fingerprint=None,
        comments=comments,
        now_epoch=now_epoch,
        future_skew_seconds=_FUTURE_SKEW_SECONDS,
    )
    return _guard_verdict(ages, ttl_minutes=ttl_minutes, fresh_label="known-failing composition", none_label="known-failing composition")


# --- attribution ---------------------------------------------------------


def normalise_repo_path(path: str) -> str:
    """Normalise a repo-relative path for comparison (strip leading ``backend/``)."""
    value = str(path or "").strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.removeprefix("backend/")


def collect_failing_files(evidence_payloads: Sequence[dict[str, Any]]) -> set[str]:
    """Return the normalised failing/error test files across evidence payloads."""
    failing_files: set[str] = set()
    for payload in evidence_payloads:
        for entry in payload.get("tests") or []:
            if entry.get("outcome") in FAILURE_OUTCOMES and entry.get("file"):
                failing_files.add(normalise_repo_path(str(entry["file"])))
    return failing_files


#: Backwards-compatible private alias used inside this module.
_collect_failing_files = collect_failing_files


def _map_failing_files(failing_files: set[str], per_pr: dict[str, set[str]]) -> tuple[dict[str, list[int]], set[int]]:
    attributed: dict[str, list[int]] = {}
    implicated: set[int] = set()
    for failing in sorted(failing_files):
        prs = sorted(int(num) for num, files in per_pr.items() if num.isdigit() and failing in files)
        if prs:
            attributed[failing] = prs
            implicated.update(prs)
    return attributed, implicated


def _attribution_verdict(failing_files: set[str], attributed: dict[str, list[int]], implicated: set[int]) -> tuple[bool, str]:
    if not failing_files:
        return False, "no test-level failure evidence in the uploaded reports"
    unattributed = sorted(f for f in failing_files if f not in attributed)
    if unattributed:
        return False, f"{len(unattributed)} failing file(s) not touched by any admitted PR: {', '.join(unattributed[:5])}"
    if not implicated:
        return False, "failing files could not be mapped to an admitted PR"
    return True, "every failing file is touched by at least one admitted PR"


def attribute_failures(
    evidence_payloads: Sequence[dict[str, Any]],
    pr_files: dict[str, Sequence[str]],
) -> dict[str, Any]:
    """Conservatively map failing test files to admitted PRs.

    ``conclusive`` is true only when there is at least one failing/error test
    record and EVERY failing file is touched by at least one admitted PR. An
    empty or missing failure set, or any unattributed failing file, is unknown.
    """
    failing_files = collect_failing_files(evidence_payloads)
    per_pr: dict[str, set[str]] = {str(num): {normalise_repo_path(f) for f in (files or [])} for num, files in pr_files.items()}
    attributed, implicated = _map_failing_files(failing_files, per_pr)
    unattributed = sorted(f for f in failing_files if f not in attributed)
    conclusive, reason = _attribution_verdict(failing_files, attributed, implicated)
    return {
        "schema_version": SCHEMA_VERSION,
        "failing_files": sorted(failing_files),
        "attributed_files": attributed,
        "unattributed_files": unattributed,
        "implicated": sorted(implicated),
        "conclusive": conclusive,
        "reason": reason,
    }


def combine_evidence(payloads: Sequence[dict[str, Any]], shard: str) -> dict[str, Any]:
    """Fold several contract payloads into one sanitized payload."""
    tests: list[dict[str, Any]] = []
    errors: list[str] = []
    for payload in payloads:
        tests.extend(
            {
                "file": str(entry["file"]),
                "seconds": _round_seconds(entry.get("seconds")),
                "outcome": str(entry["outcome"]),
            }
            for entry in payload.get("tests") or []
            if isinstance(entry, dict) and entry.get("outcome") in OUTCOMES
        )
        errors.extend(str(err) for err in (payload.get("parse_errors") or []))
    tests = _dedupe(tests)
    return {
        "schema_version": SCHEMA_VERSION,
        "shard": shard,
        "suite": "mixed",
        "summarised": summarise(tests),
        "parse_errors": errors,
        "tests": tests,
    }


def load_evidence_paths(inputs: Sequence[Path]) -> list[Path]:
    """Expand evidence file/directory arguments into a sorted list of JSON files."""
    paths: list[Path] = []
    for item in inputs:
        if item.is_dir():
            paths.extend(sorted(p for p in item.rglob("*.json") if p.is_file()))
        elif item.is_file():
            paths.append(item)
    # Fingerprint/guard payloads are also .json but carry no "tests" list.
    return paths


def _read_evidence(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or "tests" not in payload:
        return None
    if not isinstance(payload.get("tests"), list):
        return None
    return payload


def _cli_collect(args: argparse.Namespace) -> int:
    payload = collect_reports([Path(p) for p in args.report], args.root, args.suite, args.shard)
    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(json.dumps(payload["summarised"], sort_keys=True))
    return 0


def _cli_classify_retry(args: argparse.Namespace) -> int:
    reports = [Path(p) for p in args.evidence]
    readable = False
    tests: list[dict[str, Any]] = []
    for report in reports:
        if not report.is_file():
            continue
        try:
            text = report.read_text(encoding="utf-8", errors="replace")
            if report.suffix.lower() == ".xml":
                tests.extend(parse_junit(text, args.root))
            elif report.suffix.lower() == ".json":
                parsed = json.loads(text)
                if isinstance(parsed, dict) and "tests" in parsed:
                    tests.extend(e for e in parsed["tests"] if isinstance(e, dict))
                else:
                    tests.extend(parse_vitest_json(text, args.root))
            else:
                continue
            readable = True
        except (OSError, ET.ParseError, ValueError):
            continue
    decision, reason = classify_retry(args.exit_code, tests, readable)
    print(decision)
    print(f"reason={reason}")
    return 0


def _cli_fingerprint(args: argparse.Namespace) -> int:
    environment: dict[str, str] = {}
    for item in args.env:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"invalid --env entry: {item!r}")
        environment[key] = value
    payload = compute_fingerprint(
        base_sha=args.base,
        tree_sha=args.tree,
        heads=parse_heads(args.heads),
        repo_root=Path(args.repo_root),
        assets=args.asset,
        environment=environment,
    )
    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({k: payload[k] for k in ("inputs_fingerprint", "train_fingerprint")}, sort_keys=True))
    return 0


def _cli_fingerprint_guard(args: argparse.Namespace) -> int:
    current = json.loads(Path(args.current).read_text(encoding="utf-8"))
    raw_comments = json.loads(Path(args.markers).read_text(encoding="utf-8"))
    if isinstance(raw_comments, dict):
        raw_comments = raw_comments.get("comments") or []
    comments = [c for c in raw_comments if isinstance(c, dict)]
    now_epoch = args.now if args.now is not None else int(dt.datetime.now(dt.UTC).timestamp())
    result = check_fingerprint_guard(current, comments, ttl_minutes=args.ttl_minutes, now_epoch=now_epoch)
    print(json.dumps(result, sort_keys=True))
    return 0


def _cli_combine(args: argparse.Namespace) -> int:
    payloads: list[dict[str, Any]] = []
    for path in load_evidence_paths([Path(p) for p in args.inputs]):
        payload = _read_evidence(path)
        if payload is not None:
            payloads.append(payload)
    combined = combine_evidence(payloads, args.shard)
    text = json.dumps(combined, indent=2, sort_keys=True)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(json.dumps(combined["summarised"], sort_keys=True))
    return 0


def _cli_attribute(args: argparse.Namespace) -> int:
    payloads: list[dict[str, Any]] = []
    for path in load_evidence_paths([Path(p) for p in args.evidence]):
        payload = _read_evidence(path)
        if payload is not None:
            payloads.append(payload)
    pr_files_raw = json.loads(Path(args.pr_files).read_text(encoding="utf-8"))
    if not isinstance(pr_files_raw, dict):
        raise ValueError("--pr-files must be a JSON object mapping PR number to paths")
    result = attribute_failures(payloads, pr_files_raw)
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("conclusive", "implicated", "reason")}, sort_keys=True))
    return 0


def _split_files(raw: str) -> list[str]:
    return [token for token in re.split(r"[\s,;]+", str(raw or "")) if token]


def _split_jobs(raw: str) -> list[str]:
    return [token for token in re.split(r"[\s,;]+", str(raw or "")) if token]


def _cli_failure_record(args: argparse.Namespace) -> int:
    print(
        format_failure_record(
            args.inputs_fingerprint,
            args.train_fingerprint,
            args.epoch,
            _split_files(args.files),
            _split_jobs(args.jobs),
        )
    )
    return 0


def _cli_preflight_record(args: argparse.Namespace) -> int:
    print(
        format_preflight_record(
            args.inputs_fingerprint,
            args.outcome,
            args.epoch,
            reason=args.reason,
            failing_files=_split_files(args.files),
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge-train structured test evidence helper")
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="Parse runner reports into sanitised evidence JSON")
    collect.add_argument("--report", action="append", default=[], required=True)
    collect.add_argument("--root", default="", help="Repo-relative working directory the report paths are relative to")
    collect.add_argument("--suite", choices=("python", "vitest"), required=True)
    collect.add_argument("--shard", required=True)
    collect.add_argument("--out", default="")
    collect.set_defaults(func=_cli_collect)

    retry = sub.add_parser("classify-retry", help="Decide whether a failed attempt may be retried")
    retry.add_argument("--exit-code", type=int, required=True)
    retry.add_argument("--evidence", action="append", default=[])
    retry.add_argument("--root", default="")
    retry.set_defaults(func=_cli_classify_retry)

    fp = sub.add_parser("fingerprint", help="Compute the exact train-input fingerprint")
    fp.add_argument("--base", required=True)
    fp.add_argument("--tree", required=True)
    fp.add_argument("--heads", required=True)
    fp.add_argument("--repo-root", default=".")
    fp.add_argument("--asset", action="append", default=[])
    fp.add_argument("--env", action="append", default=[])
    fp.add_argument("--out", default="")
    fp.set_defaults(func=_cli_fingerprint)

    guard = sub.add_parser("fingerprint-guard", help="Compare a fingerprint with recorded failure markers")
    guard.add_argument("--current", required=True)
    guard.add_argument("--markers", required=True)
    guard.add_argument("--ttl-minutes", type=int, default=120)
    guard.add_argument("--now", type=int, default=None)
    guard.set_defaults(func=_cli_fingerprint_guard)

    combine = sub.add_parser("combine", help="Fold several evidence payloads into one")
    combine.add_argument("--inputs", action="append", default=[], required=True)
    combine.add_argument("--shard", required=True)
    combine.add_argument("--out", default="")
    combine.set_defaults(func=_cli_combine)

    attr = sub.add_parser("attribute", help="Conservatively attribute failing test files to admitted PRs")
    attr.add_argument("--evidence", action="append", default=[])
    attr.add_argument("--pr-files", required=True)
    attr.add_argument("--out", default="")
    attr.set_defaults(func=_cli_attribute)

    failure_record = sub.add_parser("failure-record", help="Render the durable failure-record comment body")
    failure_record.add_argument("--inputs-fingerprint", required=True)
    failure_record.add_argument("--train-fingerprint", required=True)
    failure_record.add_argument("--epoch", type=int, required=True)
    failure_record.add_argument("--files", default="")
    failure_record.add_argument("--jobs", default="", help="validation job(s) that observed the failure")
    failure_record.set_defaults(func=_cli_failure_record)

    preflight_record = sub.add_parser("preflight-record", help="Render a durable targeted-preflight outcome comment")
    preflight_record.add_argument("--inputs-fingerprint", required=True)
    preflight_record.add_argument("--outcome", required=True)
    preflight_record.add_argument("--epoch", type=int, required=True)
    preflight_record.add_argument("--reason", default="")
    preflight_record.add_argument("--files", default="")
    preflight_record.set_defaults(func=_cli_preflight_record)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError) as exc:
        print(f"train_evidence: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
