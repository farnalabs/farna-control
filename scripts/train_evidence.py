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

``attribute``
    Map failing test files to admitted PRs conservatively. A failing file is
    attributed when an admitted PR changed the test file itself OR changed a
    source module whose stem matches the failing test module (so a source-only
    regression of an untouched existing test can still be attributed without
    scraping tracebacks). Attribution is ``conclusive`` ONLY when there is
    test-level failure evidence and EVERY failing file is attributed to at
    least one admitted PR. Anything else is unknown, and the caller must not
    dispatch a blanket repair for unknowns.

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

#: A repo-relative path: no drive letters, URLs, absolute roots or parent escapes.
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")

#: Marker directory that starts a repo-relative tail inside an ABSOLUTE runner
#: workspace path (GitHub-hosted runners and generic homes). Applied only to
#: absolute paths so a relative path that merely contains a nested ``scripts/``
#: or ``frontend/`` directory is never truncated.
_WORKSPACE_MARKER_RE = re.compile(r"/(?=(?:backend|frontend|scripts|\.github)/)")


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


def _vitest_assertion_entries(assertions: list[dict[str, Any]], file_path: str) -> tuple[list[dict[str, Any]], bool]:
    entries: list[dict[str, Any]] = []
    assertion_failed = False
    for assertion in assertions:
        raw_status = str(assertion.get("status") or "").strip().lower()
        outcome = _VITEST_OUTCOME.get(raw_status, "failed" if raw_status else "passed")
        if outcome == "failed":
            assertion_failed = True
        entries.append(
            {
                "file": file_path,
                "seconds": _round_seconds(float(assertion.get("duration") or 0) / 1000.0),
                "outcome": outcome,
            }
        )
    return entries, assertion_failed


def _vitest_suite_elapsed(result: dict[str, Any]) -> float:
    start = result.get("startTime")
    end = result.get("endTime")
    if isinstance(start, (int, float)) and isinstance(end, (int, float)):
        return (float(end) - float(start)) / 1000.0
    return 0.0


def _vitest_result_entries(result: dict[str, Any], file_path: str) -> list[dict[str, Any]]:
    assertions = [a for a in (result.get("assertionResults") or []) if isinstance(a, dict)]
    entries, assertion_failed = _vitest_assertion_entries(assertions, file_path)
    suite_failed = str(result.get("status") or "").lower() == "failed"
    if not assertions and suite_failed:
        # A suite-level failure (import/collection error) with no test cases.
        elapsed = _vitest_suite_elapsed(result)
        entries.append({"file": file_path, "seconds": _round_seconds(elapsed), "outcome": "error"})
    elif assertions and not assertion_failed and suite_failed:
        entries.append({"file": file_path, "seconds": 0.0, "outcome": "error"})
    return entries


def parse_vitest_json(text: str, root: str = "") -> list[dict[str, Any]]:
    """Parse a vitest JSON report into sanitised evidence entries."""
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("vitest report is not a JSON object")
    tests: list[dict[str, Any]] = []
    for result in payload.get("testResults") or []:
        if not isinstance(result, dict):
            continue
        file_path = repo_relative(str(result.get("name") or ""), root)
        if file_path is None:
            continue
        tests.extend(_vitest_result_entries(result, file_path))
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
        except OSError:
            errors.append(f"unreadable report: {name}")
        except (ET.ParseError, ValueError, json.JSONDecodeError):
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
    workflow_versions: dict[str, str] = {}
    for asset in assets:
        asset_path = repo_root / asset
        if not asset_path.is_file():
            raise FileNotFoundError(f"fingerprint asset missing: {asset}")
        workflow_versions[asset] = f"sha256:{_sha256_file(asset_path)}"
    components: dict[str, Any] = {
        "base_sha": base_sha.strip(),
        "ordered_heads": [[int(n), str(sha)] for n, sha in heads],
        "tree_sha": tree_sha.strip(),
        "workflow_versions": workflow_versions,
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


def _matching_marker_age(
    comment: dict[str, Any],
    match: re.Match[str],
    current: dict[str, Any],
    *,
    future_skew_seconds: int,
    now_epoch: int,
) -> int | None:
    inputs_fp, train_fp, marker_epoch = match.group(1), match.group(2), int(match.group(3))
    if inputs_fp != current.get("inputs_fingerprint") or train_fp != current.get("train_fingerprint"):
        return None
    recorded = _comment_epoch(comment, marker_epoch)
    if recorded <= 0:
        return None
    age = now_epoch - recorded
    if age < -future_skew_seconds:
        return None
    return max(age, 0)


def _min_age(existing: int | None, age: int) -> int:
    return age if existing is None else min(existing, age)


def _matching_fingerprint_ages(
    current: dict[str, Any],
    comments: Sequence[dict[str, Any]],
    *,
    ttl_seconds: int,
    future_skew_seconds: int,
    now_epoch: int,
) -> tuple[int | None, int | None]:
    fresh_age: int | None = None
    expired_age: int | None = None
    for comment in comments:
        body = str(comment.get("body") or "")
        for match in FINGERPRINT_MARKER_RE.finditer(body):
            age = _matching_marker_age(
                comment,
                match,
                current,
                future_skew_seconds=future_skew_seconds,
                now_epoch=now_epoch,
            )
            if age is None:
                continue
            if age <= ttl_seconds:
                fresh_age = _min_age(fresh_age, age)
            else:
                expired_age = _min_age(expired_age, age)
    return fresh_age, expired_age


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
    ttl_seconds = max(1, ttl_minutes) * 60
    # A future-dated marker (clock skew, or a planted comment) is invalid: never
    # let it extend the block beyond the TTL.
    fresh_age, expired_age = _matching_fingerprint_ages(
        current,
        comments,
        ttl_seconds=ttl_seconds,
        future_skew_seconds=300,
        now_epoch=now_epoch,
    )
    if fresh_age is not None:
        return {
            "blocked": True,
            "reason": f"identical failure fingerprint recorded {fresh_age // 60}m ago (within the {ttl_minutes}m liveness window)",
            "age_seconds": fresh_age,
        }
    if expired_age is not None:
        return {
            "blocked": False,
            "reason": f"recorded failure fingerprint is {expired_age // 60}m old (outside the {ttl_minutes}m liveness window) - revalidating",
            "age_seconds": expired_age,
        }
    return {"blocked": False, "reason": "no matching recorded failure fingerprint - revalidating", "age_seconds": None}


# --- attribution ---------------------------------------------------------


def normalise_repo_path(path: str) -> str:
    """Normalise a repo-relative path for comparison (strip leading ``backend/``)."""
    value = str(path or "").strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.removeprefix("backend/")


def _collect_failing_files(evidence_payloads: Sequence[dict[str, Any]]) -> set[str]:
    failing_files: set[str] = set()
    for payload in evidence_payloads:
        for entry in payload.get("tests") or []:
            if entry.get("outcome") in FAILURE_OUTCOMES and entry.get("file"):
                failing_files.add(normalise_repo_path(str(entry["file"])))
    return failing_files


def _per_pr_files(pr_files: dict[str, Sequence[str]]) -> dict[str, set[str]]:
    return {str(num): {normalise_repo_path(f) for f in (files or [])} for num, files in pr_files.items()}


#: Source-file extensions whose stem can be matched to a failing test module.
_SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue")

#: Test-file suffixes stripped to derive the source-module token.
_TEST_STEM_SUFFIXES = (".spec.ts", ".spec.tsx", ".test.ts", ".test.tsx", ".spec.js", ".spec.jsx", ".test.js", ".test.jsx", ".py")

#: Scenario qualifiers commonly appended to a test module stem.
_TEST_STEM_QUALIFIERS = ("_coverage", "_gaps", "_steps", "_property", "_sweep")


def _source_stem(path: str) -> str:
    """Return the lower-case module stem for a source path, or ``""``."""
    name = path.rsplit("/", 1)[-1]
    lowered = name.lower()
    for suffix in _SOURCE_SUFFIXES:
        if lowered.endswith(suffix):
            return name[: -len(suffix)].lower()
    return ""


def _test_module_token(path: str) -> str:
    """Return the source-module token a failing test path exercises."""
    name = path.rsplit("/", 1)[-1]
    lowered = name.lower()
    stem = name
    for suffix in _TEST_STEM_SUFFIXES:
        if lowered.endswith(suffix):
            stem = name[: -len(suffix)]
            break
    stem = stem.removeprefix("test_").removesuffix("_test")
    for qualifier in _TEST_STEM_QUALIFIERS:
        if stem.endswith(qualifier) and len(stem) > len(qualifier):
            stem = stem[: -len(qualifier)]
    return stem.lower()


def _is_test_path(path: str) -> bool:
    """Return whether ``path`` is itself a test file rather than a source module."""
    parts = path.split("/")
    if any(part in ("tests", "__tests__") for part in parts[:-1]):
        return True
    name = parts[-1]
    lowered = name.lower()
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(lowered.endswith(suffix) for suffix in (".spec.ts", ".spec.tsx", ".test.ts", ".test.tsx", ".spec.js", ".test.js"))


def _test_matches_source(failing: str, changed: str) -> bool:
    """Return whether a changed source file can plausibly explain ``failing``.

    A direct edit to the failing test file always explains it. Otherwise a
    changed non-test source file explains it when its module stem equals the
    test module token (``test_license.py`` -> ``license.py``, ``Badge.spec.ts``
    -> ``Badge.vue``) or is a substantial prefix of it (``PipelineEditorView``
    -> ``PipelineEditorViewArrangeGraph``). Unknown naming conventions stay
    unattributed rather than guessing.
    """
    if changed == failing:
        return True
    if _is_test_path(changed):
        return False
    source_stem = _source_stem(changed)
    token = _test_module_token(failing)
    if not source_stem or not token:
        return False
    if source_stem == token:
        return True
    if len(source_stem) >= 5 and token.startswith(source_stem):
        return True
    return len(token) >= 5 and source_stem.startswith(token)


def _attribution_conclusion(
    failing_files: set[str],
    unattributed: list[str],
    implicated: set[int],
) -> tuple[bool, str]:
    if not failing_files:
        return False, "no test-level failure evidence in the uploaded reports"
    if unattributed:
        return False, f"{len(unattributed)} failing file(s) not touched by or mapped to any admitted PR: {', '.join(unattributed[:5])}"
    if not implicated:
        return False, "failing files could not be mapped to an admitted PR"
    return True, "every failing file is touched by or maps to a source file changed by at least one admitted PR"


def attribute_failures(
    evidence_payloads: Sequence[dict[str, Any]],
    pr_files: dict[str, Sequence[str]],
) -> dict[str, Any]:
    """Conservatively map failing test files to admitted PRs.

    ``conclusive`` is true only when there is at least one failing/error test
    record and EVERY failing file is attributed to at least one admitted PR -
    either the PR touched the test file itself or it changed a source module
    matching the failing test module's stem. An empty or missing failure set,
    or any unattributed failing file, is unknown.
    """
    failing_files = _collect_failing_files(evidence_payloads)
    per_pr = _per_pr_files(pr_files)
    attributed: dict[str, list[int]] = {}
    matched_sources: dict[str, list[str]] = {}
    implicated: set[int] = set()
    for failing in sorted(failing_files):
        prs: set[int] = set()
        sources: set[str] = set()
        for num, files in per_pr.items():
            if not num.isdigit():
                continue
            matches = [changed for changed in files if _test_matches_source(failing, changed)]
            if not matches:
                continue
            prs.add(int(num))
            sources.update(changed for changed in matches if changed != failing)
        if prs:
            attributed[failing] = sorted(prs)
            implicated.update(prs)
            if sources:
                matched_sources[failing] = sorted(sources)
    unattributed = sorted(f for f in failing_files if f not in attributed)
    conclusive, reason = _attribution_conclusion(failing_files, unattributed, implicated)
    return {
        "schema_version": SCHEMA_VERSION,
        "failing_files": sorted(failing_files),
        "attributed_files": attributed,
        "matched_source_files": matched_sources,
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
        except (OSError, ET.ParseError, ValueError, json.JSONDecodeError):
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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        print(f"train_evidence: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
