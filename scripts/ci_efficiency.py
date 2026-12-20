#!/usr/bin/env python3
"""Read-only CI efficiency metrics, audits, and local exports.

This command is an analysis tool. Every remote GitHub read is a ``gh api`` GET,
plus a read-only ``gh repo view --json nameWithOwner`` lookup only when neither
``--repo`` nor ``GITHUB_REPOSITORY`` supplies the repository; it never mutates
a repository, run, PR, or workflow. It writes files only to the explicit output
paths it is given, and every caller-supplied local path is confined to the
repository checkout or the system temp directory. It uses a bounded, paginated
date window and tolerates the messy shapes real Actions history contains:
retries, no-op runs, skipped jobs, cancellations, and missing data.

What it measures
----------------
``--measure`` samples completed (and in-progress) runs of two workflows:

* ``ci.yml`` (``CI: Fast Validation``) -- one entry per pull request. The
  genuine first-attempt outcome is attempt 1's run conclusion, fetched from
  ``/actions/runs/{id}/attempts/1`` when the run has been re-run.
* ``merge-queue.yml`` (``Merge: Queue``) -- the merge train. A train is
  *active* when its ``Merge train: build`` job ran (a candidate was admitted).
  The genuine first-attempt outcome is attempt 1's run conclusion, reported
  separately from the merge-job-success *proxy* and from unknown/unavailable
  evidence; the proxy is never presented as genuine validation success.

It reports runner minutes per merged PR, throughput (merged PRs per day),
repeated spend (re-run + cancelled minutes), and an explicit uncategorised
bucket for jobs whose time cannot be attributed (for example a non-PR CI run,
or a job with missing timestamps). Every gap is counted, never silently dropped.
A ``quality`` block marks the data capped, partial or errored; unmatched
population ratios (minutes per merged PR, per day, merged PRs/day, active
trains/day) are suppressed (null with a reason) on any of those flags, and every
ratio carries an explicit denominator label alongside its numerator/denominator.

Duplicate-check and dependency-install audit
--------------------------------------------
The static audit parses the workflow files under ``--workflows-dir`` and
classifies repeated checks/installs:

* ``within-workflow-guard`` (classification ``intentional-parity``) -- a known
  guard re-runs in a second job for an explicitly documented reason.
* ``multiple-workflow-occurrences`` -- a check appears in more than one
  workflow; never assumed intentional, listed for review.
* ``per-job-isolation`` -- a dependency install repeated across jobs; each job
  runs on its own runner, so a repeat is required.
* ``duplicate-within-workflow`` -- the same check runs in more than one job of
  one workflow; reported for review.
* ``duplicate: repeated within one job`` -- the same command runs twice in the
  same job.

The observed audit (from job metadata and their step names/timings) counts the
install-marked steps that actually ran (skipped jobs/steps ignored) and the
runner seconds they consumed.

Local exports
-------------
``--history-in`` + ``--history-out``
    Build ``{"associations": [{"file", "test", "count", "confidence"}]}`` from
    historical failures and changed paths. ``confidence`` is ``confirmed`` only
    when a deterministic repo-convention link exists (same path, the affected-
    tests naming convention ``test_<stem>.py`` / ``test_<stem>_*.py`` for a
    Python source file, or ``<stem>.spec.ts`` / ``<stem>.test.ts`` for a
    frontend source file). Any other overlap is ``cooccurrence`` -- mere
    overlap is never reported as causation. Test paths are restricted to the
    ``pr_ready`` history contract (roots ``backend/tests/``, ``frontend/src/``,
    ``frontend/tests/``; suffixes ``.py``, ``.ts``, ``.tsx``, ``.js``, ``.jsx``)
    so a written file is never rejected by ``scripts/pr_ready.py``.

``--artifacts-root`` + ``--durations-out``
    Read ``train-evidence-*`` artifacts (a directory or JSON file per artifact)
    whose JSON has ``{"tests": [{"file", "seconds", "outcome"}]}`` and export a
    repo-relative path -> mean seconds map. The contract matches
    ``scripts/train_evidence.py``: outcomes are ``passed``/``failed``/``error``/
    ``skipped``, seconds are bounded to ``[0, 86400]``, and ``schema_version``
    may be absent or integer ``1``. Missing, unreadable, untrusted and malformed
    entries are skipped and tallied, never trusted.

Usage
-----
    uv run --project backend --no-sync python scripts/ci_efficiency.py
    uv run --project backend --no-sync python scripts/ci_efficiency.py --measure --repo OWNER/REPO --days 7
    uv run --project backend --no-sync python scripts/ci_efficiency.py \\
        --history-in failures.json --history-out associations.json
    uv run --project backend --no-sync python scripts/ci_efficiency.py \\
        --artifacts-root ./artifacts --durations-out durations.json

Exit codes: 0 on success (including empty findings); 2 on a usage error, a
missing/required local input, or a failed ``gh`` read.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlencode

try:
    import yaml
except ImportError:  # pragma: no cover - the backend project ships pyyaml
    yaml = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DEFAULT_DAYS = 7
MAX_WINDOW_DAYS = 90
DEFAULT_MAX_RUNS = 80
MAX_MAX_RUNS = 500
DEFAULT_MAX_PAGES = 10
MAX_MAX_PAGES = 50
DEFAULT_MAX_ATTEMPT_FETCHES = 40
MAX_MAX_ATTEMPT_FETCHES = 400
PER_PAGE = 100

CI_WORKFLOW = "ci.yml"
TRAIN_WORKFLOW = "merge-queue.yml"
VALIDATE_WORKFLOW = "merge-validate.yml"
AUDITED_WORKFLOWS = (CI_WORKFLOW, VALIDATE_WORKFLOW, TRAIN_WORKFLOW)
TRAIN_BUILD_JOB = "Merge train: build"
TRAIN_MERGE_JOB = "Merge train: merge"

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
#: A Windows drive/UNC absolute path on a POSIX host resolves as a relative name.
_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _allowed_local_roots() -> tuple[Path, ...]:
    """Roots a caller-supplied local read/write path may resolve under.

    The command's default inputs live in the repository checkout; local runs and
    tests point it at files under the system temp directory. Confining every
    caller-supplied path to those two fixed roots rejects an absolute escape or a
    ``..`` traversal (pythonsecurity:S8707) without breaking legitimate use.
    """
    return (REPO_ROOT.resolve(), Path(tempfile.gettempdir()).resolve())


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_local_path(raw: str | Path, label: str) -> Path:
    """Resolve ``raw`` and require it stays inside a permitted local root.

    Fails closed (raises ``ValueError``) on any path that resolves outside the
    repository root and the system temp directory. The check runs on the fully
    resolved path, so a symlink cannot smuggle a read or write through it.
    """
    raw_text = str(raw)
    candidate = Path(raw).expanduser()
    roots = _allowed_local_roots()
    permitted = ", ".join(str(root) for root in roots)
    if _WINDOWS_ABSOLUTE_RE.match(raw_text) and not candidate.is_absolute():
        raise ValueError(f"invalid {label} {raw_text!r}: resolves outside the permitted roots ({permitted})")
    resolved = candidate.resolve()
    if not any(_is_within(root, resolved) for root in roots):
        raise ValueError(f"invalid {label} {raw_text!r}: resolves outside the permitted roots ({permitted})")
    return resolved


#: Conclusions that count as a failed first attempt for the success rate.
FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
#: Outcomes accepted in a ``train-evidence-*`` tests entry. These are the exact
#: four outcomes ``scripts/train_evidence.py`` (branch dist/train-evidence) can
#: emit; anything else is untrusted and skipped.
KNOWN_OUTCOMES = frozenset({"passed", "failed", "error", "skipped"})
#: Evidence schema version emitted by ``scripts/train_evidence.py``.
SUPPORTED_EVIDENCE_SCHEMA_VERSION = 1
#: Test roots/extensions ``scripts/pr_ready.py`` accepts in --history entries
#: (origin/dist/pr-ready-v2 at b3a735092: ``HISTORY_TEST_ROOTS`` + its suffix
#: check, which includes ``.tsx`` and ``.jsx``). Keeping the association export
#: inside this contract means a history file we write can never be rejected by
#: pr_ready as an unsafe/invalid entry.
SUPPORTED_TEST_ROOTS = ("backend/tests/", "frontend/src/", "frontend/tests/")
SUPPORTED_TEST_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx")
#: Backwards-compatible aliases for the exported contract constants.
PR_READY_TEST_ROOTS = SUPPORTED_TEST_ROOTS
PR_READY_TEST_SUFFIXES = SUPPORTED_TEST_SUFFIXES
#: An implausibly long single-file duration is treated as untrusted input.
MAX_FILE_SECONDS = 24 * 60 * 60
#: An artifact JSON larger than this is treated as untrusted and not parsed.
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
#: Frontend test suffixes whose stem identifies the module they exercise.
_FRONTEND_TEST_SUFFIXES = (".spec.ts", ".test.ts", ".spec.tsx", ".test.tsx", ".spec.js", ".test.js", ".spec.jsx", ".test.jsx")
#: Step names that look like a dependency install (observed audit). "sync"
#: only counts when the name also names dependencies, so a lockfile drift
#: check ("... in sync with ...") is not miscounted as an install.
_INSTALL_STEP_PATTERN = re.compile(r"(?i)\binstall(?:ed|ing)?\b|\b(?:sync|syncing)\b.*\b(?:dep|deps|dependency|dependencies)\b")
#: Shared empty-list marker in the audit renderers (Sonar S1192).
_NONE_LINE = "- none"


class GhError(RuntimeError):
    """A ``gh`` invocation failed (non-zero exit, missing binary, bad JSON)."""


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (naive treated as UTC), or return None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_date_bound(value: str, *, end: bool) -> datetime:
    """Parse a CLI ``--since``/``--until`` value as UTC.

    A bare ``YYYY-MM-DD`` means the start of that day for ``--since`` and the
    end of that day for ``--until`` so the window is inclusive of both dates.
    """
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}; use YYYY-MM-DD or an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if end and len(text) == 10:
        # A bare end date is inclusive of the whole UTC day; an explicit
        # timestamp keeps the requested time-of-day.
        parsed = parsed + timedelta(days=1) - timedelta(microseconds=1)
    return parsed.astimezone(UTC)


def _minutes_between(start: Any, end: Any) -> float | None:
    """Wall-clock minutes between two timestamps, or None when unusable."""
    started = _parse_timestamp(start)
    completed = _parse_timestamp(end)
    if started is None or completed is None:
        return None
    seconds = (completed - started).total_seconds()
    if seconds < 0:
        return None
    return seconds / 60.0


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _round(value: float, digits: int = 3) -> float:
    return round(value, digits)


def _normalise_repo_path(raw: Any) -> str | None:
    """Return a safe repo-relative POSIX path, or None when untrusted.

    Rejects absolute paths, URL-looking values, drive letters, parent escapes
    and control characters. Mapping history and duration imports both run
    through this so a crafted artifact or history file cannot introduce a path
    outside the repository.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("`'\"").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith(("/", "~")):
        return None
    if "://" in text or "\x00" in text:
        return None
    if len(text) > 1 and text[1] == ":":
        return None
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if any(ord(ch) < 32 for ch in text):
        return None
    return text


# ---------------------------------------------------------------------------
# GitHub API client (read-only GETs only)
# ---------------------------------------------------------------------------


def run_gh(args: Sequence[str]) -> str:
    """Run a read-only ``gh`` command and return stdout, raising GhError."""
    try:
        completed = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    except OSError as exc:  # gh missing or not executable
        raise GhError(f"could not execute gh: {exc}") from exc
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip() or f"gh exited with {completed.returncode}"
        raise GhError(message)
    return completed.stdout


@dataclass(frozen=True)
class PageResult:
    """One paginated API listing."""

    items: list[dict[str, Any]]
    pages: int
    truncated: bool


def _extract_items(payload: Any, items_key: str | None) -> list[dict[str, Any]]:
    """Pull the list of records out of a list- or envelope-shaped payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in (items_key, "workflow_runs", "jobs", "items"):
            if key and isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
    raise GhError(f"unexpected gh api payload (expected a list or an envelope with {items_key!r})")


class GhClient:
    """Minimal read-only GitHub client over ``gh api``.

    ``runner`` is injectable so unit tests never touch the network.
    """

    def __init__(self, runner: Callable[[Sequence[str]], str] = run_gh) -> None:
        self._runner = runner

    def api(self, path: str, params: dict[str, str] | None = None) -> Any:
        endpoint = f"{path}?{urlencode(params)}" if params else path
        raw = self._runner(["api", endpoint])
        try:
            return json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError as exc:
            raise GhError(f"gh api returned non-JSON for {path}: {exc}") from exc

    def paginate(
        self,
        path: str,
        params: dict[str, str] | None,
        *,
        items_key: str | None,
        max_pages: int,
        per_page: int = PER_PAGE,
    ) -> PageResult:
        """Page through a listing until a short page or ``max_pages``."""
        items: list[dict[str, Any]] = []
        pages = 0
        truncated = False
        for page in range(1, max_pages + 1):
            query = dict(params or {})
            query["per_page"] = str(per_page)
            query["page"] = str(page)
            batch = _extract_items(self.api(path, query), items_key)
            pages = page
            items.extend(batch)
            if len(batch) < per_page:
                break
            if page == max_pages:
                truncated = True
        return PageResult(items=items, pages=pages, truncated=truncated)


def resolve_repo(explicit: str | None, runner: Callable[[Sequence[str]], str] = run_gh) -> str:
    """Resolve OWNER/REPO from the flag, GITHUB_REPOSITORY, or ``gh repo view``."""
    candidate = explicit or os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not candidate:
        candidate = runner(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()
    if not REPO_PATTERN.match(candidate):
        raise ValueError(f"invalid repository {candidate!r}; expected OWNER/REPO")
    return candidate


# ---------------------------------------------------------------------------
# Job / run models parsed from gh payloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    name: str
    conclusion: str
    minutes: float | None


@dataclass(frozen=True)
class Job:
    name: str
    conclusion: str
    minutes: float | None
    steps: tuple[Step, ...] = ()

    @property
    def skipped(self) -> bool:
        return self.conclusion == "skipped"


@dataclass(frozen=True)
class Attempt:
    """One run attempt (1 = the first attempt)."""

    number: int
    conclusion: str
    jobs: tuple[Job, ...]
    jobs_available: bool


@dataclass(frozen=True)
class WorkflowRun:
    run_id: int
    workflow: str  # "ci" | "train"
    event: str
    status: str
    conclusion: str
    created_at: datetime
    attempt_count: int
    attempts: tuple[Attempt, ...]

    def attempt(self, number: int) -> Attempt | None:
        for candidate in self.attempts:
            if candidate.number == number:
                return candidate
        return None


def _parse_steps(raw_steps: Any) -> tuple[Step, ...]:
    if not isinstance(raw_steps, list):
        return ()
    steps: list[Step] = []
    for raw in raw_steps:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        if not isinstance(name, str):
            continue
        conclusion = raw.get("conclusion")
        steps.append(
            Step(
                name=name,
                conclusion=conclusion if isinstance(conclusion, str) else "",
                minutes=_minutes_between(raw.get("started_at"), raw.get("completed_at")),
            )
        )
    return tuple(steps)


def _parse_jobs(raw_jobs: Iterable[Any]) -> tuple[Job, ...]:
    jobs: list[Job] = []
    for raw in raw_jobs:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        if not isinstance(name, str):
            continue
        conclusion = raw.get("conclusion")
        jobs.append(
            Job(
                name=name,
                conclusion=conclusion if isinstance(conclusion, str) else "",
                minutes=_minutes_between(raw.get("started_at"), raw.get("completed_at")),
                steps=_parse_steps(raw.get("steps")),
            )
        )
    return tuple(jobs)


# ---------------------------------------------------------------------------
# Static workflow audit: duplicate checks and dependency installs
# ---------------------------------------------------------------------------


_CHECK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("backend-ruff", re.compile(r"\bruff\s+(?:check|format)\b")),
    ("backend-mypy", re.compile(r"\bmypy\b")),
    ("backend-bandit", re.compile(r"\bbandit\b")),
    ("backend-deptry", re.compile(r"\bdeptry\b")),
    ("backend-vulture", re.compile(r"\brun_vulture\.py\b|\bvulture\b")),
    ("backend-semgrep", re.compile(r"\bsemgrep\b")),
    ("backend-pip-audit", re.compile(r"\bpip-audit\b")),
    ("import-linter", re.compile(r"\blint-imports\b")),
    ("alembic", re.compile(r"\balembic\b")),
    ("frontend-lint", re.compile(r"\bpnpm\s+(?:run\s+)?lint\b|\bnpm\s+run\s+lint\b|\beslint\b")),
    ("frontend-type-check", re.compile(r"\bpnpm\s+(?:run\s+)?type-check\b|\bvue-tsc\b")),
    ("frontend-unit-tests", re.compile(r"\bvitest\b")),
    ("frontend-build", re.compile(r"\bpnpm\s+(?:run\s+)?build\b")),
    ("frontend-e2e", re.compile(r"\bplaywright\s+test\b")),
)
_SCRIPT_PATTERN = re.compile(r"(?:\.\./)?scripts/(\w[\w.-]*\.py)\b")
_PYTEST_TARGET_PATTERN = re.compile(r"\bpytest\b(?P<rest>[^;&|]*)")
_TEST_PATH_TOKEN = re.compile(r"(?:\.\./)?(?:backend/)?tests/[A-Za-z0-9_./*-]+")
_PYTEST_SUITE_NAMES: tuple[str, ...] = ("tests/unit", "tests/architecture", "tests/integration", "tests/bdd", "tests/connectors", "tests/docker")
_INSTALL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("playwright-install", re.compile(r"\bplaywright\s+install\b")),
    ("uv-sync", re.compile(r"\buv\s+sync\b|\buv_sync_with_retry\.sh\b")),
    ("pnpm-install", re.compile(r"\bpnpm\s+(?:install|i)\b|\bnpm\s+(?:ci|install)\b")),
    ("pip-install", re.compile(r"\bpip3?\s+install\b|\buv\s+pip\s+install\b")),
    ("apt-install", re.compile(r"\bapt-get\s+install\b")),
)
#: Within-workflow repeats that are deliberate guards, not waste. Each entry
#: is grounded in the workflow comments and the distinct flags of the second
#: invocation; a repeat not listed here stays ``duplicate-within-workflow``.
_KNOWN_INTENTIONAL_REPEATS: dict[tuple[str, str], str] = {
    (TRAIN_WORKFLOW, "script:merge_train_build.py"): "the build job composes the train; the merge job re-verifies the composed tree (--verify-composed-tree) before merging",
    (TRAIN_WORKFLOW, "script:merge_train_admit.py"): "the admit job selects the batch onto the train manifest (--out /tmp/train_manifest.json); the build job only names the helper as a fingerprint --asset for the composed-tree provenance, it does not run admission again",
    (TRAIN_WORKFLOW, "script:merge_train_eligibility.py"): "the eligibility-gate job runs the cheap pre-check to decide whether the train should run; the build job only names the helper as a fingerprint --asset for the composed-tree provenance",
    (TRAIN_WORKFLOW, "script:merge_train_triage.py"): "the build job only names the triage helper as a fingerprint --asset; the merge job invokes it to attribute failed validation jobs to admitted PRs",
    (TRAIN_WORKFLOW, "script:release-freeze-check.py"): "the merge job re-checks the release freeze so a freeze that starts mid-train still blocks the merge",
    (
        TRAIN_WORKFLOW,
        "script:release_coordination.py",
    ): "the shared durable release-coordination lock service is invoked once per distinct critical section: startup reconciliation in admit, the freeze-gate abandoned-freeze guidance, and the merge job's lock/promote-gate/complete steps - the jobs run on separate runners, so each authorised operation must call the service",
    (
        TRAIN_WORKFLOW,
        "script:batch_state.py",
    ): "the eligibility gate fetches the durable batch manifest; the admit job reconciles then reserves before validation; the build records the composed batch head and validation start; the merge job records the landing commit or a confirmed abort - each job runs on a separate runner, so the single-writer state client is invoked once per stage of the one locked train",
    (
        TRAIN_WORKFLOW,
        "script:batch_reconcile.py",
    ): "the eligibility gate reconciles any landed batch whose delivery bookkeeping was interrupted before deciding the train's eligibility; the merge job reconciles the batch it just landed in the same locked run - each runs on a separate runner, so the idempotent delivery reconciler is invoked once per stage",
    (
        TRAIN_WORKFLOW,
        "script:merge_cost_ledger.py",
    ): "the rolling single-writer cost ledger is invoked once per distinct critical section across jobs: admitting reconciles stale reservations, the build job reserves worst-case validation spend before validation, and the merge job reserves before repair/diagnostic dispatch then settles the run's reservations from GitHub records - each job runs on a separate runner, so the ledger client must be called once per stage",
    (
        TRAIN_WORKFLOW,
        "script:train_evidence.py",
    ): "the build job only names train_evidence.py as a fingerprint --asset for the composed-tree provenance; the merge job invokes it to record the targeted preflight outcome (preflight-record) and the durable known-failing failure record (failure-record)",
    (VALIDATE_WORKFLOW, "frontend-build"): "the frontend-checks job builds the production bundle; the bdd job builds the app the live BDD suite serves",
    (
        VALIDATE_WORKFLOW,
        "frontend-unit-tests",
    ): "the frontend job runs vitest with coverage in two deterministic file shards (--coverage, maxWorkers=2, per-shard thresholds disabled); frontend-coverage-merge runs vitest --merge-reports --coverage to merge the shard coverage maps and enforce the configured thresholds; frontend-unit-parity re-runs the exact merge-queue invocation without coverage to guard parity between PR and train runs",
    (VALIDATE_WORKFLOW, "script:train_evidence.py"): "each validation job emits its own per-job sanitized evidence artifact (distinct --shard and --out) for merge-train triage; the jobs run on independent runners, so one collector per shard is required",
    (VALIDATE_WORKFLOW, "script:train_shards.py"): "the train-shard-plan job builds one sanitized timing snapshot artifact and the unit/integration shard jobs invoke the helper to select their exact-once partition from that shared snapshot, so the repeat is required",
}


def _join_continuations(script: str) -> list[str]:
    """Split a workflow ``run`` block into logical command lines."""
    logical: list[str] = []
    buffer = ""
    for raw_line in script.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        combined = (buffer + line).strip()
        buffer = ""
        if combined and not combined.startswith("#"):
            logical.append(combined)
    if buffer.strip():
        logical.append(buffer.strip())
    return logical


def _pytest_check_keys(line: str) -> set[str]:
    """Classify a pytest invocation by the target paths it runs.

    A targeted test file gets its own key (``pytest-file:<path>[,...]``) so
    two different targeted files are not reported as the same check; a
    directory/suite target gets ``pytest-suite:<dir>``. A line with no target
    path at all gets ``pytest``.
    """
    match = _PYTEST_TARGET_PATTERN.search(line)
    if match is None:
        return {"pytest"}
    rest = match.group("rest").replace("\\", " ")
    targets: set[str] = set()
    for raw in _TEST_PATH_TOKEN.findall(rest):
        token = raw.strip().removeprefix("./").rstrip(",")
        if token in ("tests", "tests/"):
            continue
        targets.add(token)
    if not targets:
        return {"pytest"}
    suite_dirs = sorted({token.rstrip("/") for token in targets if not token.endswith(".py")})
    if suite_dirs:
        return {f"pytest-suite:{directory}" for directory in suite_dirs}
    return {"pytest-file:" + ",".join(sorted(targets))}


def _check_keys_for_line(line: str) -> set[str]:
    """The set of check keys a single logical command line invokes."""
    keys: set[str] = set()
    if _PYTEST_TARGET_PATTERN.search(line):
        keys.update(_pytest_check_keys(line))
    for key, pattern in _CHECK_RULES:
        if pattern.search(line):
            keys.add(key)
    for script_name in _SCRIPT_PATTERN.findall(line):
        keys.add(f"script:{script_name}")
    return keys


def _install_keys_for_line(line: str) -> set[str]:
    return {key for key, pattern in _INSTALL_RULES if pattern.search(line)}


def _load_workflow(path: Path) -> dict[str, Any] | None:
    """Parse one workflow file; return None when it is not a mapping."""
    safe_path = _safe_local_path(path, "workflow path")
    loaded = yaml.safe_load(safe_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return None
    return loaded


def _iter_jobs(workflow: dict[str, Any]) -> Iterable[tuple[str, dict[str, Any]]]:
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    return [(str(job_id), job) for job_id, job in jobs.items() if isinstance(job, dict)]


def _job_cache_enabled(job: dict[str, Any]) -> bool:
    """True when a job opts into an action/tool cache (uv or pnpm/npm)."""
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        uses = str(step.get("uses") or "")
        with_block = step.get("with")
        if not isinstance(with_block, dict):
            continue
        if "setup-uv" in uses and with_block.get("enable-cache") is True:
            return True
        if "setup-node" in uses and bool(with_block.get("cache")):
            return True
    return False


def _job_commands(job: dict[str, Any]) -> list[str]:
    """Logical command lines from every ``run`` step in one job."""
    commands: list[str] = []
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        script = step.get("run")
        if isinstance(script, str):
            commands.extend(_join_continuations(script))
    return commands


def _job_checks_and_installs(job: dict[str, Any]) -> tuple[set[str], set[str], Counter[str]]:
    """Check keys, install keys, and per-key line counts for one job."""
    checks: set[str] = set()
    installs: set[str] = set()
    install_lines: Counter[str] = Counter()
    for line in _job_commands(job):
        checks.update(_check_keys_for_line(line))
        for key in _install_keys_for_line(line):
            installs.add(key)
            install_lines[key] += 1
    return checks, installs, install_lines


def _workflow_executions(
    workflow: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, Counter[str]], int, int]:
    """Collect check/install keys per job from a parsed workflow.

    Returns ``(checks_by_job, installs_by_job, install_lines_by_job, cached_jobs, total_jobs)``.
    ``checks_by_job``/``installs_by_job`` list each job once per key;
    ``install_lines_by_job`` counts how many command lines invoked each install
    key inside that job so a genuine repeat within one job is visible.
    """
    checks_by_job: dict[str, list[str]] = defaultdict(list)
    installs_by_job: dict[str, list[str]] = defaultdict(list)
    install_lines_by_job: dict[str, Counter[str]] = defaultdict(Counter)
    cached_jobs = 0
    total_jobs = 0
    for job_id, job in _iter_jobs(workflow):
        total_jobs += 1
        if _job_cache_enabled(job):
            cached_jobs += 1
        checks, installs, install_lines = _job_checks_and_installs(job)
        for key in sorted(checks):
            checks_by_job[key].append(job_id)
        for key in sorted(installs):
            installs_by_job[key].append(job_id)
        for key, count in install_lines.items():
            install_lines_by_job[key][job_id] += count
    return checks_by_job, installs_by_job, dict(install_lines_by_job), cached_jobs, total_jobs


def _job_repeated_commands(job: dict[str, Any]) -> Counter[str]:
    """Normalised check/install command lines repeated within one job."""
    counter: Counter[str] = Counter()
    for line in _job_commands(job):
        if _check_keys_for_line(line) or _install_keys_for_line(line):
            counter[" ".join(line.split())] += 1
    return counter


def _repeated_lines_in_job(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """Exact repeated check/install command lines within one job.

    Shell control-flow lines (``fi``, ``done``, ``exit 0``) repeat by nature,
    so only lines that classify as a check or install command are considered.
    """
    repeats: list[dict[str, Any]] = []
    for job_id, job in _iter_jobs(workflow):
        counter = _job_repeated_commands(job)
        for line, count in sorted(counter.items()):
            if count > 1:
                repeats.append({"workflow": "", "job": job_id, "command": line, "count": count})
    return repeats


def _load_audited_workflows(workflows_dir: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    per_workflow: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for name in AUDITED_WORKFLOWS:
        path = workflows_dir / name
        if not path.is_file():
            continue
        try:
            workflow = _load_workflow(path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{name}: {exc}")
            continue
        if workflow is None:
            errors.append(f"{name}: not a YAML mapping")
            continue
        checks_by_job, installs_by_job, install_lines_by_job, cached_jobs, total_jobs = _workflow_executions(workflow)
        per_workflow[name] = {
            "jobs": total_jobs,
            "checks": {key: sorted(set(job_ids)) for key, job_ids in checks_by_job.items()},
            "installs": {key: sorted(set(job_ids)) for key, job_ids in installs_by_job.items()},
            "install_lines": install_lines_by_job,
            "cached_jobs": cached_jobs,
        }
    return per_workflow, errors


def _classify_check(check: str, by_workflow: dict[str, list[str]]) -> dict[str, Any]:
    occurrences = [{"workflow": workflow_name, "jobs": job_ids} for workflow_name, job_ids in sorted(by_workflow.items())]
    within_workflows = [workflow_name for workflow_name, job_ids in by_workflow.items() if len(job_ids) > 1]
    known_read = [_KNOWN_INTENTIONAL_REPEATS.get((workflow_name, check)) for workflow_name in within_workflows]
    within_duplicate = bool(within_workflows) and not all(known_read)
    if within_duplicate:
        classification = "duplicate-within-workflow"
        scope = "within-workflow"
        rationale = "the same check runs in more than one job of one workflow; review whether both are needed"
    elif within_workflows:
        classification = "intentional-parity"
        scope = "within-workflow-guard"
        rationale = "; ".join(reason for reason in known_read if reason)
    elif len(by_workflow) > 1:
        # Multiple-workflow occurrences are NOT assumed intentional: only an
        # explicit rationale makes a repeat deliberate.
        classification = "multiple-workflow-occurrences"
        scope = "multiple-workflow"
        rationale = "appears in multiple workflows (" + ", ".join(sorted(by_workflow)) + "); not assumed intentional - add an explicit rationale if deliberate"
    else:
        classification = "single"
        scope = "single"
        rationale = "runs in one workflow only"
    return {
        "check": check,
        "workflows": sorted(by_workflow),
        "occurrences": occurrences,
        "classification": classification,
        "scope": scope,
        "rationale": rationale,
    }


def _build_check_entries(per_workflow: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    # Index every check occurrence by (workflow, check) -> jobs.
    check_index: dict[str, dict[str, list[str]]] = defaultdict(dict)
    for workflow_name, data in per_workflow.items():
        for check, job_ids in data["checks"].items():
            check_index[check][workflow_name] = job_ids
    return [_classify_check(check, check_index[check]) for check in sorted(check_index)]


def _classify_install(key: str, by_workflow: dict[str, list[str]], per_workflow: dict[str, dict[str, Any]]) -> dict[str, Any]:
    occurrences = [{"workflow": workflow_name, "jobs": job_ids} for workflow_name, job_ids in sorted(by_workflow.items())]
    repeated_within_job: list[dict[str, str]] = []
    for workflow_name, data in per_workflow.items():
        counters: dict[str, Counter[str]] = data.get("install_lines", {})
        for job_id, count in sorted(counters.get(key, Counter()).items()):
            if count > 1:
                repeated_within_job.append({"workflow": workflow_name, "job": job_id})
    classification = "duplicate: repeated within one job" if repeated_within_job else "per-job-isolation"
    rationale = "the same install command appears twice in one job" if repeated_within_job else "each job runs on its own runner, so a per-job dependency install is required; caching is reported below"
    return {
        "install": key,
        "workflows": sorted(by_workflow),
        "occurrences": occurrences,
        "occurrence_count": sum(len(item["jobs"]) for item in occurrences),
        "classification": classification,
        "rationale": rationale,
    }


def _build_install_entries(per_workflow: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    install_occurrences: dict[str, dict[str, list[str]]] = {}
    for workflow_name, data in per_workflow.items():
        for key, job_ids in data["installs"].items():
            install_occurrences.setdefault(key, {})[workflow_name] = job_ids
    return [_classify_install(key, install_occurrences[key], per_workflow) for key in sorted(install_occurrences)]


def _collect_repeated_lines(workflows_dir: Path, per_workflow: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    repeated_lines: list[dict[str, Any]] = []
    for name in per_workflow:
        workflow = _load_workflow(workflows_dir / name)
        if workflow is None:
            continue
        for entry in _repeated_lines_in_job(workflow):
            entry["workflow"] = name
            repeated_lines.append(entry)
    return repeated_lines


def audit_workflows(workflows_dir: Path) -> dict[str, Any]:
    """Audit duplicate checks and dependency installs in the CI workflows.

    The classification is deliberately explicit so an intentional repeat (the
    merge train re-validating the composed tree, or every job installing its
    own dependencies on a fresh runner) is never reported as accidental waste,
    and a genuine within-workflow duplicate is never hidden.
    """
    workflows_dir = _safe_local_path(workflows_dir, "--workflows-dir")
    if not workflows_dir.is_dir():
        raise FileNotFoundError(f"workflows directory not found: {workflows_dir}")
    if yaml is None:  # pragma: no cover - pyyaml is a backend dependency
        raise RuntimeError("PyYAML is required for the workflow audit")

    per_workflow, errors = _load_audited_workflows(workflows_dir)
    checks = _build_check_entries(per_workflow)
    duplicates = [entry for entry in checks if entry["classification"] == "duplicate-within-workflow"]
    multi_workflow = [entry for entry in checks if entry["scope"] == "multiple-workflow"]
    guards = [entry for entry in checks if entry["scope"] == "within-workflow-guard"]
    installs = _build_install_entries(per_workflow)
    repeated_lines = _collect_repeated_lines(workflows_dir, per_workflow)

    return {
        "workflows": sorted(per_workflow),
        "jobs": {name: data["jobs"] for name, data in per_workflow.items()},
        "cached_jobs": {name: data["cached_jobs"] for name, data in per_workflow.items()},
        "checks": checks,
        "within_workflow_guards": [entry["check"] for entry in guards],
        "multiple_workflow_occurrences": [entry["check"] for entry in multi_workflow],
        "within_workflow_duplicates": duplicates,
        "installs": installs,
        "repeated_lines_within_job": repeated_lines,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# History export: file -> test associations from failures + changed paths
# ---------------------------------------------------------------------------


def _as_test_file(raw: Any) -> str | None:
    """Resolve a failure entry (string or dict) to a pr_ready-compatible test path."""
    if isinstance(raw, str):
        candidate: Any = raw.split("::", 1)[0]
    elif isinstance(raw, dict):
        candidate = raw.get("file")
        if candidate is None:
            test_ref = raw.get("test")
            if isinstance(test_ref, str):
                candidate = test_ref.split("::", 1)[0]
    else:
        return None
    path = _normalise_repo_path(candidate)
    if path is None:
        return None
    # pr_ready rejects the WHOLE history file if any entry names a test outside
    # its roots or with an unsupported suffix, so never export one.
    if not path.startswith(SUPPORTED_TEST_ROOTS) or not path.endswith(SUPPORTED_TEST_SUFFIXES):
        return None
    return path


def _test_stem_matches(test_stem: str, source_stem: str) -> bool:
    prefix = f"test_{source_stem}"
    return test_stem == prefix or test_stem.startswith(prefix + "_")


def _frontend_test_stem(test_name: str) -> str | None:
    for suffix in _FRONTEND_TEST_SUFFIXES:
        if test_name.endswith(suffix):
            return test_name[: -len(suffix)]
    return None


def is_confirmed_pair(file_path: str, test_path: str) -> bool:
    """True when a deterministic repo-convention link joins source to test.

    This is a *mapping* claim, not a causation claim: the naming convention
    says the test exercises the module, but a co-occurring failure still has
    to be diagnosed from the failure itself.
    """
    if file_path == test_path:
        return True
    source = PurePosixPath(file_path)
    target = PurePosixPath(test_path)
    if source.suffix == ".py" and target.suffix == ".py":
        if source.name in ("__init__.py", "conftest.py"):
            return False
        return _test_stem_matches(target.stem, source.stem)
    if source.suffix in (".ts", ".tsx", ".js", ".jsx", ".vue") and target.suffix in (".ts", ".tsx", ".js", ".jsx"):
        stem = _frontend_test_stem(target.name)
        if stem is None:
            return False
        return stem == source.stem
    return False


def _run_changed_paths(run: dict[str, Any]) -> set[str]:
    raw_changed = run.get("changed_paths")
    if not isinstance(raw_changed, list):
        return set()
    changed: set[str] = set()
    for item in raw_changed:
        path = _normalise_repo_path(item)
        if path is not None:
            changed.add(path)
    return changed


def _run_failed_tests(run: dict[str, Any]) -> set[str]:
    raw_failures = run.get("failures")
    if not isinstance(raw_failures, list):
        return set()
    failed: set[str] = set()
    for item in raw_failures:
        test_path = _as_test_file(item)
        if test_path is not None:
            failed.add(test_path)
    return failed


def _count_associations(history: dict[str, Any]) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for run in history["runs"]:
        if not isinstance(run, dict):
            continue
        changed = _run_changed_paths(run)
        failed = _run_failed_tests(run)
        for file_path in changed:
            for test_path in failed:
                counts[(file_path, test_path)] += 1
    return counts


def build_associations(history: Any) -> dict[str, Any]:
    """Build the ``associations`` export from a history payload.

    The payload is ``{"runs": [{"changed_paths": [...], "failures": [...]}]}``
    where a failure is a dict with ``file`` (and optional ``test``) or a
    ``path::test`` string. Each (file, test) pair is counted once per run.
    """
    if not isinstance(history, dict) or not isinstance(history.get("runs"), list):
        raise ValueError("--history-in must be a JSON object with a 'runs' list")
    counts = _count_associations(history)
    associations = [
        {
            "file": file_path,
            "test": test_path,
            "count": count,
            "confidence": "confirmed" if is_confirmed_pair(file_path, test_path) else "cooccurrence",
        }
        for (file_path, test_path), count in sorted(counts.items())
    ]
    return {"associations": associations}


# ---------------------------------------------------------------------------
# Duration export: historical per-file times from train-evidence-* artifacts
# ---------------------------------------------------------------------------


def _artifact_json_files(root: Path) -> tuple[list[list[Path]], int]:
    """Return one entry per ``train-evidence-*`` artifact with its JSON files.

    A directory artifact may hold one or more downloaded JSON files; a
    top-level ``train-evidence-*.json`` file is an artifact too. Files that
    resolve outside ``root`` (a symlink escape is untrusted input) are counted
    and never read.
    """
    artifacts: list[list[Path]] = []
    escaped = 0
    resolved_root = root.resolve()
    for entry in sorted(root.iterdir()):
        if not entry.name.startswith("train-evidence-"):
            continue
        candidates: list[Path]
        if entry.is_dir():
            candidates = sorted(path for path in entry.rglob("*.json") if path.is_file())
        elif entry.is_file() and entry.suffix == ".json":
            candidates = [entry]
        else:
            candidates = []
        trusted: list[Path] = []
        for candidate in candidates:
            try:
                candidate.resolve().relative_to(resolved_root)
            except ValueError:
                escaped += 1
                continue
            trusted.append(candidate)
        artifacts.append(trusted)
    return artifacts, escaped


def _valid_duration_entry(entry: Any) -> tuple[str, float] | None:
    """Validate one ``{file, seconds, outcome}`` entry; None when untrusted."""
    if not isinstance(entry, dict):
        return None
    file_path = _normalise_repo_path(entry.get("file"))
    if file_path is None:
        return None
    seconds = entry.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    value = float(seconds)
    if not math.isfinite(value) or value < 0 or value > MAX_FILE_SECONDS:
        return None
    outcome = entry.get("outcome")
    if not isinstance(outcome, str) or outcome.strip().lower() not in KNOWN_OUTCOMES:
        return None
    return file_path, value


def _read_artifact_payload(json_file: Path) -> dict[str, Any] | None:
    """Read and schema-check one artifact JSON file; None when untrusted."""
    try:
        if json_file.stat().st_size > MAX_ARTIFACT_BYTES:
            return None
        payload = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    schema_version = payload.get("schema_version")
    if schema_version is not None and (isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != SUPPORTED_EVIDENCE_SCHEMA_VERSION):
        return None
    return payload


def _accumulate_artifact_tests(tests: list[Any], totals: dict[str, list[float]], tallies: dict[str, int]) -> None:
    for entry in tests:
        validated = _valid_duration_entry(entry)
        if validated is None:
            tallies["untrusted_entries"] += 1
            continue
        file_path, seconds = validated
        bucket = totals.setdefault(file_path, [0.0, 0])
        bucket[0] += seconds
        bucket[1] += 1
        tallies["tests"] += 1


def _process_artifact(json_files: list[Path], totals: dict[str, list[float]], tallies: dict[str, int]) -> None:
    if not json_files:
        tallies["empty_artifacts"] += 1
        return
    for json_file in json_files:
        tallies["json_files"] += 1
        payload = _read_artifact_payload(json_file)
        if payload is None:
            tallies["unreadable_artifacts"] += 1
            continue
        tests = payload.get("tests")
        if not isinstance(tests, list):
            tallies["unreadable_artifacts"] += 1
            continue
        if not tests:
            tallies["empty_artifacts"] += 1
            continue
        _accumulate_artifact_tests(tests, totals, tallies)


def collect_durations(root: Path) -> tuple[dict[str, float], dict[str, int]]:
    """Aggregate mean seconds per repo-relative file from train-evidence artifacts."""
    tallies = {
        "artifacts": 0,
        "json_files": 0,
        "tests": 0,
        "untrusted_entries": 0,
        "unreadable_artifacts": 0,
        "empty_artifacts": 0,
        "escaped_entries": 0,
    }
    artifacts, escaped = _artifact_json_files(root)
    tallies["escaped_entries"] = escaped
    tallies["artifacts"] = len(artifacts)
    totals: dict[str, list[float]] = {}
    for json_files in artifacts:
        _process_artifact(json_files, totals, tallies)
    durations = {path: bucket[0] / bucket[1] for path, bucket in sorted(totals.items()) if bucket[1] > 0}
    return durations, tallies


# ---------------------------------------------------------------------------
# GitHub measurement
# ---------------------------------------------------------------------------


@dataclass
class _FetchStats:
    fetch_errors: int = 0
    runs_without_created_at: int = 0
    attempts_unmeasured: int = 0
    attempt_fetches_used: int = 0


def _fetch_jobs(client: GhClient, repo: str, run_id: int, attempt: int | None, max_pages: int) -> tuple[tuple[Job, ...], bool]:
    path = f"repos/{repo}/actions/runs/{run_id}/jobs"
    if attempt is not None:
        path = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
    try:
        page = client.paginate(path, None, items_key="jobs", max_pages=max_pages)
    except GhError:
        return (), False
    return _parse_jobs(page.items), True


def _fetch_latest_attempt(
    client: GhClient,
    repo: str,
    run_id: int,
    number: int,
    conclusion: str,
    *,
    max_pages: int,
    stats: _FetchStats,
) -> Attempt:
    jobs, available = _fetch_jobs(client, repo, run_id, None, max_pages)
    if not available:
        stats.fetch_errors += 1
        stats.attempts_unmeasured += 1
    return Attempt(number=number, conclusion=conclusion, jobs=jobs, jobs_available=available)


def _fetch_earlier_attempt(
    client: GhClient,
    repo: str,
    run_id: int,
    number: int,
    *,
    max_pages: int,
    max_attempt_fetches: int,
    stats: _FetchStats,
) -> Attempt | None:
    if stats.attempt_fetches_used >= max_attempt_fetches:
        stats.attempts_unmeasured += 1
        return None
    stats.attempt_fetches_used += 1
    try:
        attempt_payload = client.api(f"repos/{repo}/actions/runs/{run_id}/attempts/{number}")
    except GhError:
        stats.fetch_errors += 1
        stats.attempts_unmeasured += 1
        return None
    conclusion = ""
    if isinstance(attempt_payload, dict) and isinstance(attempt_payload.get("conclusion"), str):
        conclusion = attempt_payload["conclusion"]
    jobs, available = _fetch_jobs(client, repo, run_id, number, max_pages)
    if not available:
        stats.fetch_errors += 1
        stats.attempts_unmeasured += 1
    return Attempt(number=number, conclusion=conclusion, jobs=jobs, jobs_available=available)


def _fetch_attempts(
    client: GhClient,
    repo: str,
    raw_run: dict[str, Any],
    *,
    max_pages: int,
    max_attempt_fetches: int,
    stats: _FetchStats,
) -> tuple[Attempt, ...]:
    """Fetch the latest attempt's jobs plus earlier attempts when budget allows."""
    run_id = int(raw_run.get("id") or raw_run.get("databaseId") or 0)
    latest_number = int(raw_run.get("run_attempt") or 1)
    latest_conclusion = raw_run.get("conclusion")
    latest_conclusion = latest_conclusion if isinstance(latest_conclusion, str) else ""
    attempts: list[Attempt] = []

    for number in range(1, latest_number + 1):
        if number == latest_number:
            attempts.append(_fetch_latest_attempt(client, repo, run_id, number, latest_conclusion, max_pages=max_pages, stats=stats))
            continue
        earlier = _fetch_earlier_attempt(
            client,
            repo,
            run_id,
            number,
            max_pages=max_pages,
            max_attempt_fetches=max_attempt_fetches,
            stats=stats,
        )
        if earlier is not None:
            attempts.append(earlier)

    # Ensure the run always carries a record for attempt 1, even when missing.
    if not any(attempt.number == 1 for attempt in attempts):
        attempts.insert(0, Attempt(number=1, conclusion="", jobs=(), jobs_available=False))
    return tuple(sorted(attempts, key=lambda attempt: attempt.number))


def _select_runs_in_window(
    raw_items: list[dict[str, Any]],
    *,
    since: datetime,
    until: datetime,
    max_runs: int,
    stats: _FetchStats,
) -> tuple[list[dict[str, Any]], int]:
    selected: list[dict[str, Any]] = []
    for raw in raw_items:
        created = _parse_timestamp(raw.get("created_at"))
        if created is None:
            stats.runs_without_created_at += 1
            continue
        if created < since or created > until:
            continue
        selected.append(raw)
    selected.sort(key=lambda raw: _parse_timestamp(raw.get("created_at")) or datetime.min.replace(tzinfo=UTC), reverse=True)
    truncated_runs = max(0, len(selected) - max_runs)
    return selected[:max_runs], truncated_runs


def _build_workflow_run(
    client: GhClient,
    repo: str,
    raw: dict[str, Any],
    workflow_key: str,
    *,
    max_pages: int,
    max_attempt_fetches: int,
    stats: _FetchStats,
) -> WorkflowRun | None:
    created = _parse_timestamp(raw.get("created_at"))
    if created is None:
        stats.runs_without_created_at += 1
        return None
    run_id = int(raw.get("id") or raw.get("databaseId") or 0)
    attempts = _fetch_attempts(
        client,
        repo,
        raw,
        max_pages=max_pages,
        max_attempt_fetches=max_attempt_fetches,
        stats=stats,
    )
    return WorkflowRun(
        run_id=run_id,
        workflow=workflow_key,
        event=str(raw.get("event") or ""),
        status=str(raw.get("status") or ""),
        conclusion=str(raw.get("conclusion") or ""),
        created_at=created,
        attempt_count=int(raw.get("run_attempt") or 1),
        attempts=attempts,
    )


def _fetch_workflow_runs(
    client: GhClient,
    repo: str,
    workflow_file: str,
    workflow_key: str,
    since: datetime,
    until: datetime,
    *,
    max_pages: int,
    max_runs: int,
    max_attempt_fetches: int,
    stats: _FetchStats,
) -> tuple[list[WorkflowRun], dict[str, Any]]:
    path = f"repos/{repo}/actions/workflows/{workflow_file}/runs"
    # A server-side date range keeps a past ``--until`` window from being
    # starved by runs created after it on a newest-first, capped listing. The
    # exact datetime bounds are still enforced client-side below.
    params = {"created": f"{since:%Y-%m-%d}..{until:%Y-%m-%d}"}
    try:
        page = client.paginate(path, params, items_key="workflow_runs", max_pages=max_pages)
    except GhError as exc:
        raise GhError(f"could not list runs for {workflow_file}: {exc}") from exc

    selected, truncated_runs = _select_runs_in_window(page.items, since=since, until=until, max_runs=max_runs, stats=stats)
    listing = {
        "runs_listed": len(page.items),
        "runs_in_window": len(selected) + truncated_runs,
        "runs_selected": len(selected),
        "runs_truncated": truncated_runs,
        "pages": page.pages,
        "listing_truncated": page.truncated,
    }

    runs: list[WorkflowRun] = []
    for raw in selected:
        run = _build_workflow_run(
            client,
            repo,
            raw,
            workflow_key,
            max_pages=max_pages,
            max_attempt_fetches=max_attempt_fetches,
            stats=stats,
        )
        if run is not None:
            runs.append(run)
    return runs, listing


def _fetch_merged_pr_count(client: GhClient, repo: str, since: datetime, until: datetime) -> int:
    """Count PRs merged inside the window via the search API.

    GitHub search is date-granular (whole UTC days) and caps total_count at
    1000 per query; both limits are documented in ``docs/ci-efficiency.md``.
    """
    # Search dates are inclusive; align the upper date to the exclusive-midnight
    # window form so a [D 00:00, D+1 00:00) window counts day D only.
    end_date = (until - timedelta(days=1)).date() if until.time() == dt_time(0, 0, 0) else until.date()
    query = f"repo:{repo} is:pr is:merged merged:{since:%Y-%m-%d}..{end_date:%Y-%m-%d}"
    payload = client.api("search/issues", {"q": query, "per_page": "1", "page": "1"})
    if not isinstance(payload, dict):
        raise GhError("search/issues returned an unexpected payload")
    total = payload.get("total_count")
    if not isinstance(total, int):
        raise GhError("search/issues payload has no integer total_count")
    return total


def _executed(jobs: tuple[Job, ...]) -> bool:
    """True when at least one job actually ran (not all skipped/unset)."""
    return any(job.conclusion not in ("skipped", "") for job in jobs)


def _has_executed_job(jobs: tuple[Job, ...], name: str) -> bool:
    return any(job.name == name and job.conclusion not in ("skipped", "") for job in jobs)


def _job_success(jobs: tuple[Job, ...], name: str) -> bool:
    return any(job.name == name and job.conclusion == "success" for job in jobs)


def _classify_job_minutes(run: WorkflowRun, attempt: Attempt, *, is_active_train: bool) -> str:
    if run.workflow == "ci" and run.event != "pull_request":
        return "uncategorised"
    if attempt.conclusion == "cancelled":
        return "cancelled"
    if run.workflow == "ci":
        return "pr_ci_first_attempt" if attempt.number == 1 else "rerun"
    if run.workflow == "train":
        if is_active_train:
            return "train_first_attempt" if attempt.number == 1 else "rerun"
        return "train_noop_overhead"
    return "uncategorised"


def _bucketed_minutes(run: WorkflowRun) -> dict[str, float]:
    """Attribute one run's job minutes to an efficiency bucket."""
    buckets = {
        "pr_ci_first_attempt": 0.0,
        "train_first_attempt": 0.0,
        "rerun": 0.0,
        "cancelled": 0.0,
        "train_noop_overhead": 0.0,
        "uncategorised": 0.0,
    }
    for attempt in run.attempts:
        if not attempt.jobs_available:
            continue
        is_active_train = run.workflow == "train" and _has_executed_job(attempt.jobs, TRAIN_BUILD_JOB)
        for job in attempt.jobs:
            if job.skipped or job.minutes is None:
                continue
            bucket = _classify_job_minutes(run, attempt, is_active_train=is_active_train)
            buckets[bucket] += job.minutes
    return buckets


def _job_tally(run: WorkflowRun) -> dict[str, int]:
    """Count skipped jobs and jobs with missing timing across every fetched attempt."""
    skipped = 0
    missing = 0
    executed = 0
    for attempt in run.attempts:
        if not attempt.jobs_available:
            continue
        for job in attempt.jobs:
            if job.skipped:
                skipped += 1
                continue
            executed += 1
            if job.minutes is None:
                missing += 1
    return {"skipped": skipped, "missing_timing": missing, "executed": executed}


def _ratio(
    numerator: float,
    denominator: float,
    *,
    denominator_label: str,
    suppressed: str | None = None,
    sample_flags: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a labelled ratio, suppressed (value None) when data cannot support it."""
    reason = suppressed
    if reason is None and denominator <= 0:
        reason = "denominator is 0"
    value: float | None = None
    if reason is None:
        value = _round(numerator / denominator, 4)
    return {
        "value": value,
        "numerator": numerator if isinstance(numerator, int) else _round(float(numerator), 3),
        "denominator": denominator if isinstance(denominator, int) else _round(float(denominator), 3),
        "denominator_label": denominator_label,
        "suppressed": reason,
        "sample_flags": list(sample_flags),
    }


@dataclass
class _ObservedAudit:
    """Observed install-step and repeated-job tallies from run metadata."""

    install_steps: Counter[str] = field(default_factory=Counter)
    job_names: Counter[str] = field(default_factory=Counter)
    repeated_job_names: Counter[str] = field(default_factory=Counter)
    install_step_seconds: float = 0.0
    install_steps_timed: int = 0

    def record_run(self, run: WorkflowRun) -> None:
        latest = run.attempt(run.attempt_count)
        if latest is None or not latest.jobs_available:
            return
        name_counter: Counter[str] = Counter()
        for job in latest.jobs:
            self._record_job(job, name_counter)
        for job_name, count in name_counter.items():
            if count > 1:
                self.repeated_job_names[job_name] += 1

    def _record_job(self, job: Job, name_counter: Counter[str]) -> None:
        self.job_names[job.name] += 1
        if job.conclusion not in ("skipped", ""):
            name_counter[job.name] += 1
        if job.conclusion == "skipped":
            return
        for step in job.steps:
            self._record_step(step)

    def _record_step(self, step: Step) -> None:
        if step.conclusion == "skipped":
            return
        if not _INSTALL_STEP_PATTERN.search(step.name):
            return
        self.install_steps[step.name] += 1
        if step.minutes is not None:
            self.install_step_seconds += step.minutes * 60.0
            self.install_steps_timed += 1


def _count_uncategorised_ci_jobs(run: WorkflowRun) -> int:
    latest = run.attempt(run.attempt_count)
    if latest is None or not latest.jobs_available:
        return 0
    return sum(1 for job in latest.jobs if not job.skipped)


@dataclass
class _RunAccumulator:
    """Mutable counters updated while iterating over fetched runs."""

    pr_ci: dict[str, int]
    train: dict[str, int]
    minutes: dict[str, float]
    audit: _ObservedAudit = field(default_factory=_ObservedAudit)
    uncategorised_runs: int = 0
    uncategorised_jobs: int = 0
    skipped_jobs: int = 0
    missing_timing_jobs: int = 0
    retried_runs: int = 0
    cancelled_runs: int = 0

    def record(self, run: WorkflowRun) -> None:
        if run.workflow == "ci":
            if run.event != "pull_request":
                self.uncategorised_runs += 1
                self.uncategorised_jobs += _count_uncategorised_ci_jobs(run)
            else:
                self._record_pr_ci_run(run)
        elif run.workflow == "train":
            self._record_train_run(run)
        for key, value in _bucketed_minutes(run).items():
            self.minutes[key] += value
        tally = _job_tally(run)
        self.skipped_jobs += tally["skipped"]
        self.missing_timing_jobs += tally["missing_timing"]
        self.audit.record_run(run)

    def _record_pr_ci_run(self, run: WorkflowRun) -> None:
        self.pr_ci["runs"] += 1
        if run.status != "completed":
            self.pr_ci["in_progress"] += 1
        else:
            self.pr_ci["completed"] += 1
        if run.attempt_count > 1:
            self.pr_ci["retried_runs"] += 1
            self.retried_runs += 1
        if not _first_attempt_is_final(run):
            return
        self._record_pr_ci_outcome(run.attempt(1))

    def _record_pr_ci_outcome(self, first: Attempt | None) -> None:
        if first is None or not first.jobs_available:
            self.pr_ci["first_attempt_unavailable"] += 1
        elif first.conclusion == "cancelled":
            self.pr_ci["cancelled_runs"] += 1
            self.cancelled_runs += 1
        elif not _executed(first.jobs):
            self.pr_ci["noop_runs"] += 1
        elif first.conclusion == "success":
            self.pr_ci["first_attempt_success"] += 1
        elif first.conclusion in FAILURE_CONCLUSIONS:
            self.pr_ci["first_attempt_failure"] += 1
        else:
            self.pr_ci["first_attempt_other"] += 1

    def _record_train_run(self, run: WorkflowRun) -> None:
        self.train["runs"] += 1
        if run.status != "completed":
            self.train["in_progress"] += 1
        else:
            self.train["completed"] += 1
        if run.attempt_count > 1:
            self.train["retried_runs"] += 1
            self.retried_runs += 1
        if not _first_attempt_is_final(run):
            return
        self._record_train_outcome(run.attempt(1))

    def _record_train_outcome(self, first: Attempt | None) -> None:
        if first is None or not first.jobs_available:
            self.train["attempt1_unavailable"] += 1
        elif first.conclusion == "cancelled":
            self.train["cancelled_runs"] += 1
            self.cancelled_runs += 1
        elif not _executed(first.jobs) or not _has_executed_job(first.jobs, TRAIN_BUILD_JOB):
            self.train["noop_runs"] += 1
        else:
            self._record_train_active_outcome(first)

    def _record_train_active_outcome(self, first: Attempt) -> None:
        self.train["active_trains"] += 1
        if first.conclusion == "success":
            self.train["genuine_success"] += 1
        elif first.conclusion in FAILURE_CONCLUSIONS:
            self.train["genuine_failure"] += 1
        else:
            self.train["genuine_other"] += 1
        if _job_success(first.jobs, TRAIN_MERGE_JOB):
            self.train["proxy_merged"] += 1
        else:
            self.train["proxy_not_merged"] += 1


def _first_attempt_is_final(run: WorkflowRun) -> bool:
    return run.status == "completed" or run.attempt_count > 1


def _capped_reasons(
    *,
    ci_listing_truncated: bool,
    train_listing_truncated: bool,
    ci_runs_truncated: int,
    train_runs_truncated: int,
    merged_search_capped: bool,
) -> list[str]:
    reasons: list[str] = []
    if ci_listing_truncated:
        reasons.append("ci.yml listing capped at max pages")
    if train_listing_truncated:
        reasons.append("merge-queue.yml listing capped at max pages")
    if ci_runs_truncated:
        reasons.append(f"ci.yml run cap skipped {ci_runs_truncated} in-window run(s)")
    if train_runs_truncated:
        reasons.append(f"merge-queue.yml run cap skipped {train_runs_truncated} in-window run(s)")
    if merged_search_capped:
        reasons.append("merged-PR search total capped at 1000")
    return reasons


def _partial_reasons(pr_ci: dict[str, int], train: dict[str, int], missing_timing_jobs: int, *, window_whole_days: bool) -> list[str]:
    reasons: list[str] = []
    in_progress_total = pr_ci["in_progress"] + train["in_progress"]
    if in_progress_total:
        reasons.append(f"{in_progress_total} in-progress run(s) in sample")
    if missing_timing_jobs:
        reasons.append(f"{missing_timing_jobs} job(s) with missing timing")
    if not window_whole_days:
        reasons.append("window bounds are not whole UTC days (merged-PR count is date-granular)")
    return reasons


def _error_reasons(fetch_stats: _FetchStats, pr_ci: dict[str, int], train: dict[str, int]) -> list[str]:
    reasons: list[str] = []
    if fetch_stats.fetch_errors:
        reasons.append(f"{fetch_stats.fetch_errors} fetch error(s)")
    if fetch_stats.attempts_unmeasured:
        reasons.append(f"{fetch_stats.attempts_unmeasured} attempt(s) unmeasured")
    if fetch_stats.runs_without_created_at:
        reasons.append(f"{fetch_stats.runs_without_created_at} run(s) without created_at")
    unavailable_total = pr_ci["first_attempt_unavailable"] + train["attempt1_unavailable"]
    if unavailable_total:
        reasons.append(f"{unavailable_total} first attempt(s) unavailable")
    return reasons


def _sample_counts(sample: dict[str, Any]) -> dict[str, Any]:
    sample_ci_raw = sample.get("ci")
    sample_train_raw = sample.get("train")
    sample_ci: dict[str, Any] = sample_ci_raw if isinstance(sample_ci_raw, dict) else {}
    sample_train: dict[str, Any] = sample_train_raw if isinstance(sample_train_raw, dict) else {}
    return {
        "ci_runs_truncated": int(sample_ci.get("runs_truncated", 0) or 0),
        "train_runs_truncated": int(sample_train.get("runs_truncated", 0) or 0),
        "ci_listing_truncated": bool(sample_ci.get("listing_truncated", False)),
        "train_listing_truncated": bool(sample_train.get("listing_truncated", False)),
    }


def _build_quality(
    *,
    sample: dict[str, Any],
    fetch_stats: _FetchStats,
    merged_prs: int,
    since: datetime,
    until: datetime,
    pr_ci: dict[str, int],
    train: dict[str, int],
    missing_timing_jobs: int,
) -> dict[str, Any]:
    counts = _sample_counts(sample)
    merged_search_capped = merged_prs >= 1000
    in_progress_total = pr_ci["in_progress"] + train["in_progress"]
    whole_day_end = until.time() == dt_time(0, 0, 0) or (until + timedelta(microseconds=1)).time() == dt_time(0, 0, 0)
    window_whole_days = since.time() == dt_time(0, 0, 0) and whole_day_end
    capped_reasons = _capped_reasons(
        ci_listing_truncated=counts["ci_listing_truncated"],
        train_listing_truncated=counts["train_listing_truncated"],
        ci_runs_truncated=counts["ci_runs_truncated"],
        train_runs_truncated=counts["train_runs_truncated"],
        merged_search_capped=merged_search_capped,
    )
    partial_reasons = _partial_reasons(pr_ci, train, missing_timing_jobs, window_whole_days=window_whole_days)
    error_reasons = _error_reasons(fetch_stats, pr_ci, train)
    flags = [
        name
        for name, present in (
            ("capped", bool(capped_reasons)),
            ("partial", bool(partial_reasons)),
            ("error", bool(error_reasons)),
        )
        if present
    ]
    return {
        "capped": bool(capped_reasons),
        "partial": bool(partial_reasons),
        "error": bool(error_reasons),
        "flags": flags,
        "reasons": capped_reasons + partial_reasons + error_reasons,
        "capped_reasons": capped_reasons,
        "partial_reasons": partial_reasons,
        "error_reasons": error_reasons,
        "listing_truncated": {"ci": counts["ci_listing_truncated"], "train": counts["train_listing_truncated"]},
        "runs_truncated": {"ci": counts["ci_runs_truncated"], "train": counts["train_runs_truncated"]},
        "in_progress_runs": in_progress_total,
        "missing_timing_jobs": missing_timing_jobs,
        "merged_search_capped": merged_search_capped,
        "window_whole_days": window_whole_days,
    }


def _build_ratios(
    *,
    pr_ci: dict[str, int],
    train: dict[str, int],
    merged_prs: int,
    days: float,
    repeated_minutes: float,
    total_minutes: float,
    quality: dict[str, Any],
    flags: list[str],
) -> dict[str, Any]:
    suppress_unmatched_parts: list[str] = []
    if quality["capped"]:
        suppress_unmatched_parts.append("capped sample")
    if quality["partial"]:
        suppress_unmatched_parts.append("partial data")
    if quality["error"]:
        suppress_unmatched_parts.append("error/incomplete data")
    unmatched_suppressed = "; ".join(suppress_unmatched_parts) or None
    rate_suppressed = "error/incomplete data" if quality["error"] else None
    pr_decided = pr_ci["first_attempt_success"] + pr_ci["first_attempt_failure"]
    train_decided = train["genuine_success"] + train["genuine_failure"]
    return {
        "pr_ci_first_attempt_success": _ratio(
            pr_ci["first_attempt_success"],
            pr_decided,
            denominator_label="decided PR CI first attempts (success + failure)",
            suppressed=rate_suppressed,
            sample_flags=flags,
        ),
        "train_first_attempt_genuine_success": _ratio(
            train["genuine_success"],
            train_decided,
            denominator_label="active trains with a decided attempt-1 run conclusion (success + failure)",
            suppressed=rate_suppressed,
            sample_flags=flags,
        ),
        "train_first_attempt_merge_proxy_success": _ratio(
            train["proxy_merged"],
            train["active_trains"],
            denominator_label="active trains (proxy: Merge train: merge job success; not validation proof)",
            suppressed=rate_suppressed,
            sample_flags=flags,
        ),
        "runner_minutes_per_merged_pr": _ratio(
            total_minutes,
            merged_prs,
            denominator_label="merged PRs in window (GitHub search; date-granular)",
            suppressed=unmatched_suppressed,
            sample_flags=flags,
        ),
        "runner_minutes_per_day": _ratio(
            total_minutes,
            days,
            denominator_label="window days",
            suppressed=unmatched_suppressed,
            sample_flags=flags,
        ),
        "merged_prs_per_day": _ratio(
            merged_prs,
            days,
            denominator_label="window days",
            suppressed=unmatched_suppressed,
            sample_flags=flags,
        ),
        "active_trains_per_day": _ratio(
            train["active_trains"],
            days,
            denominator_label="window days (sampled active trains)",
            suppressed=unmatched_suppressed,
            sample_flags=flags,
        ),
        "repeated_spend_share_of_total": _ratio(
            repeated_minutes,
            total_minutes,
            denominator_label="measured runner minutes in sample",
            suppressed=rate_suppressed if total_minutes > 0 else "no measured minutes",
            sample_flags=flags,
        ),
    }


def compute_metrics(
    runs: Sequence[WorkflowRun],
    *,
    merged_prs: int,
    since: datetime,
    until: datetime,
    fetch_stats: _FetchStats,
    sample: dict[str, Any],
) -> dict[str, Any]:
    """Compute the efficiency metrics from fetched runs."""
    pr_ci = {
        "runs": 0,
        "completed": 0,
        "in_progress": 0,
        "noop_runs": 0,
        "cancelled_runs": 0,
        "retried_runs": 0,
        "first_attempt_success": 0,
        "first_attempt_failure": 0,
        "first_attempt_other": 0,
        "first_attempt_unavailable": 0,
    }
    train = {
        "runs": 0,
        "completed": 0,
        "in_progress": 0,
        "noop_runs": 0,
        "cancelled_runs": 0,
        "retried_runs": 0,
        "active_trains": 0,
        "genuine_success": 0,
        "genuine_failure": 0,
        "genuine_other": 0,
        "proxy_merged": 0,
        "proxy_not_merged": 0,
        "attempt1_unavailable": 0,
    }

    minutes = {
        "total": 0.0,
        "pr_ci_first_attempt": 0.0,
        "train_first_attempt": 0.0,
        "first_attempt": 0.0,
        "rerun": 0.0,
        "cancelled": 0.0,
        "train_noop_overhead": 0.0,
        "uncategorised": 0.0,
        "missing_timing_jobs": 0,
        "skipped_jobs": 0,
    }
    accumulator = _RunAccumulator(pr_ci=pr_ci, train=train, minutes=minutes)
    for run in runs:
        accumulator.record(run)

    # --- data-quality flags drive which ratios may be published ------------
    quality = _build_quality(
        sample=sample,
        fetch_stats=fetch_stats,
        merged_prs=merged_prs,
        since=since,
        until=until,
        pr_ci=pr_ci,
        train=train,
        missing_timing_jobs=accumulator.missing_timing_jobs,
    )
    flags = quality["flags"]
    unavailable_total = pr_ci["first_attempt_unavailable"] + train["attempt1_unavailable"]

    window_seconds = (until - since).total_seconds()
    days = window_seconds / 86400.0 if window_seconds > 0 else 0.0
    minutes["first_attempt"] = minutes["pr_ci_first_attempt"] + minutes["train_first_attempt"]
    minutes["total"] = minutes["first_attempt"] + minutes["rerun"] + minutes["cancelled"] + minutes["train_noop_overhead"] + minutes["uncategorised"]
    minutes["missing_timing_jobs"] = accumulator.missing_timing_jobs
    minutes["skipped_jobs"] = accumulator.skipped_jobs
    repeated_minutes = minutes["rerun"] + minutes["cancelled"]
    total_minutes = minutes["total"]

    pr_decided = pr_ci["first_attempt_success"] + pr_ci["first_attempt_failure"]
    train_decided = train["genuine_success"] + train["genuine_failure"]
    ratios = _build_ratios(
        pr_ci=pr_ci,
        train=train,
        merged_prs=merged_prs,
        days=days,
        repeated_minutes=repeated_minutes,
        total_minutes=total_minutes,
        quality=quality,
        flags=flags,
    )

    report: dict[str, Any] = {
        "generated_at": _iso(datetime.now(UTC)),
        "window": {"since": _iso(since), "until": _iso(until), "days": _round(days, 3)},
        "quality": quality,
        "sample": sample,
        "pr_ci": {
            "runs": pr_ci["runs"],
            "completed": pr_ci["completed"],
            "in_progress": pr_ci["in_progress"],
            "noop_runs": pr_ci["noop_runs"],
            "cancelled_runs": pr_ci["cancelled_runs"],
            "retried_runs": pr_ci["retried_runs"],
            "first_attempt": {
                "decided": pr_decided,
                "success": pr_ci["first_attempt_success"],
                "failure": pr_ci["first_attempt_failure"],
                "other": pr_ci["first_attempt_other"],
                "unavailable": pr_ci["first_attempt_unavailable"],
                "success_rate": ratios["pr_ci_first_attempt_success"]["value"],
            },
        },
        "train": {
            "runs": train["runs"],
            "completed": train["completed"],
            "in_progress": train["in_progress"],
            "noop_runs": train["noop_runs"],
            "cancelled_runs": train["cancelled_runs"],
            "retried_runs": train["retried_runs"],
            "active_trains": train["active_trains"],
            "genuine_first_attempt": {
                "decided": train_decided,
                "success": train["genuine_success"],
                "failure": train["genuine_failure"],
                "other": train["genuine_other"],
                "success_rate": ratios["train_first_attempt_genuine_success"]["value"],
            },
            "merge_proxy": {
                "merged": train["proxy_merged"],
                "not_merged": train["proxy_not_merged"],
                "active": train["active_trains"],
                "success_rate": ratios["train_first_attempt_merge_proxy_success"]["value"],
            },
            "unknown": {"attempt1_unavailable": train["attempt1_unavailable"]},
        },
        "merged_prs": merged_prs,
        "ratios": ratios,
        "runner_minutes": {
            "total": _round(total_minutes),
            "first_attempt": _round(minutes["first_attempt"]),
            "pr_ci_first_attempt": _round(minutes["pr_ci_first_attempt"]),
            "train_first_attempt": _round(minutes["train_first_attempt"]),
            "rerun": _round(minutes["rerun"]),
            "cancelled": _round(minutes["cancelled"]),
            "train_noop_overhead": _round(minutes["train_noop_overhead"]),
            "uncategorised": _round(minutes["uncategorised"]),
            "per_merged_pr": ratios["runner_minutes_per_merged_pr"]["value"],
            "per_day": ratios["runner_minutes_per_day"]["value"],
            "missing_timing_jobs": accumulator.missing_timing_jobs,
            "skipped_jobs": accumulator.skipped_jobs,
        },
        "throughput": {
            "merged_prs": merged_prs,
            "merged_prs_per_day": ratios["merged_prs_per_day"]["value"],
            "active_trains_per_day": ratios["active_trains_per_day"]["value"],
            "days": _round(days, 3),
        },
        "repeated_spend": {
            "minutes": _round(repeated_minutes),
            "rerun_minutes": _round(minutes["rerun"]),
            "cancelled_minutes": _round(minutes["cancelled"]),
            "share_of_total": ratios["repeated_spend_share_of_total"]["value"],
            "retried_runs": accumulator.retried_runs,
            "cancelled_runs": accumulator.cancelled_runs,
        },
        "uncategorised": {
            "runs": accumulator.uncategorised_runs,
            "jobs": accumulator.uncategorised_jobs,
            "minutes": _round(minutes["uncategorised"]),
        },
        "missing_data": {
            "fetch_errors": fetch_stats.fetch_errors,
            "runs_without_created_at": fetch_stats.runs_without_created_at,
            "attempts_unmeasured": fetch_stats.attempts_unmeasured,
            "first_attempt_unavailable": unavailable_total,
            "missing_timing_jobs": accumulator.missing_timing_jobs,
        },
        "observed_audit": {
            "install_steps": dict(accumulator.audit.install_steps.most_common(20)),
            "install_step_seconds": _round(accumulator.audit.install_step_seconds, 1),
            "install_steps_timed": accumulator.audit.install_steps_timed,
            "top_job_names": dict(accumulator.audit.job_names.most_common(15)),
            "repeated_job_names_within_run": dict(accumulator.audit.repeated_job_names.most_common(20)),
        },
    }
    return report


def measure(
    client: GhClient,
    *,
    repo: str,
    since: datetime,
    until: datetime,
    max_runs: int,
    max_pages: int,
    max_attempt_fetches: int,
) -> dict[str, Any]:
    """Fetch the bounded window and return the full metrics report."""
    max_attempt_fetches = max(max_attempt_fetches, 0)
    stats = _FetchStats()
    all_runs: list[WorkflowRun] = []
    listings: dict[str, Any] = {}

    for workflow_file, workflow_key in ((CI_WORKFLOW, "ci"), (TRAIN_WORKFLOW, "train")):
        fetched, listing = _fetch_workflow_runs(
            client,
            repo,
            workflow_file,
            workflow_key,
            since,
            until,
            max_pages=max_pages,
            max_runs=max_runs,
            max_attempt_fetches=max_attempt_fetches,
            stats=stats,
        )
        all_runs.extend(fetched)
        listings[workflow_key] = listing

    merged_prs = _fetch_merged_pr_count(client, repo, since, until)
    sample = {
        "ci": listings.get("ci", {}),
        "train": listings.get("train", {}),
        "runs_examined": len(all_runs),
    }
    return compute_metrics(all_runs, merged_prs=merged_prs, since=since, until=until, fetch_stats=stats, sample=sample)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _percent(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.1f}%"


def _ratio_text(ratios: dict[str, Any], name: str, *, percent: bool = False) -> str:
    entry = ratios.get(name, {})
    label = entry.get("denominator_label", "unlabelled")
    numerator = entry.get("numerator")
    denominator = entry.get("denominator")
    value = entry.get("value")
    if value is None:
        return f"suppressed ({entry.get('suppressed', 'unavailable')}) [numerator {numerator} / denominator {denominator}: {label}]"
    shown = _percent(value) if percent else f"{value}"
    return f"{shown} [numerator {numerator} / denominator {denominator}: {label}]"


def _render_observed_lines(observed: dict[str, Any]) -> list[str]:
    lines = [
        "## Observed audit (from run job metadata)",
        f"- Install-marked steps (skipped steps excluded): {sum(observed.get('install_steps', {}).values())} across examined runs, {observed.get('install_step_seconds', 0)} s in {observed.get('install_steps_timed', 0)} timed steps",
    ]
    for name, count in list(observed.get("install_steps", {}).items())[:8]:
        lines.append(f"  - {name}: {count}")
    repeated = observed.get("repeated_job_names_within_run")
    if repeated:
        lines.append("- Repeated job names within one run: " + ", ".join(f"{k} ({v})" for k, v in repeated.items()))
    else:
        lines.append("- Repeated job names within one run: none")
    return lines


def _render_audit_lines(audit: dict[str, Any]) -> list[str]:
    lines = ["", "## Workflow audit (static)"]
    duplicates = audit.get("within_workflow_duplicates", [])
    multi = audit.get("multiple_workflow_occurrences", [])
    guards = audit.get("within_workflow_guards", [])
    lines.append(f"- Multiple-workflow occurrences (not assumed intentional): {len(multi)}: " + ", ".join(multi))
    lines.append(f"- Within-workflow intentional guards (explicit rationale): {len(guards)}: " + ", ".join(guards))
    if duplicates:
        for entry in duplicates:
            jobs = "; ".join(f"{occ['workflow']}: {', '.join(occ['jobs'])}" for occ in entry["occurrences"])
            lines.append(f"- Duplicate within workflow: {entry['check']} ({jobs})")
    else:
        lines.append("- Duplicate within workflow: none")
    for install in audit.get("installs", []):
        occ = "; ".join(f"{item['workflow']}: {len(item['jobs'])} job(s)" for item in install["occurrences"])
        lines.append(f"- Install {install['install']}: {install['occurrence_count']} job occurrence(s) [{occ}] -> {install['classification']}")
    lines.append(f"- Jobs with dependency cache enabled: {audit.get('cached_jobs', {})}")
    if audit.get("repeated_lines_within_job"):
        lines.extend(f"- Exact repeated command in {entry['workflow']}:{entry['job']} x{entry['count']}: {entry['command']}" for entry in audit["repeated_lines_within_job"])
    if audit.get("errors"):
        lines.append("- Workflow parse errors: " + "; ".join(audit["errors"]))
    return lines


def render_report(report: dict[str, Any]) -> str:
    """Render a human-readable markdown summary of the metrics/audit report."""
    window = report.get("window", {})
    sample = report.get("sample", {})
    pr_ci = report.get("pr_ci", {})
    train = report.get("train", {})
    minutes = report.get("runner_minutes", {})
    repeated = report.get("repeated_spend", {})
    uncategorised = report.get("uncategorised", {})
    missing = report.get("missing_data", {})
    observed = report.get("observed_audit", {})

    sample_ci = sample.get("ci", {})
    sample_train = sample.get("train", {})
    listing_truncated = bool(sample_ci.get("listing_truncated", False)) or bool(sample_train.get("listing_truncated", False))
    quality = report.get("quality", {})
    ratios = report.get("ratios", {})
    pr_first = pr_ci.get("first_attempt", {})
    train_genuine = train.get("genuine_first_attempt", {})
    train_proxy = train.get("merge_proxy", {})
    train_unknown = train.get("unknown", {})

    sample_line = f"Sample: {sample.get('runs_examined', 0)} runs examined; ci truncated runs={sample_ci.get('runs_truncated', 0)}, train truncated runs={sample_train.get('runs_truncated', 0)}, listing truncated={listing_truncated}"
    quality_line = f"- Data quality: flags={quality.get('flags', []) or ['complete']}; {'; '.join(quality.get('reasons', [])) or 'no caveats'}"
    pr_line = (
        f"- PR CI first attempt (genuine): {pr_first.get('decided', 0)} decided ({pr_first.get('success', 0)} success, "
        f"{pr_first.get('failure', 0)} failure); rate {_ratio_text(ratios, 'pr_ci_first_attempt_success', percent=True)}; "
        f"other {pr_first.get('other', 0)}, unavailable {pr_first.get('unavailable', 0)}; runs {pr_ci.get('runs', 0)} "
        f"(in progress {pr_ci.get('in_progress', 0)}, cancelled {pr_ci.get('cancelled_runs', 0)}, "
        f"noop {pr_ci.get('noop_runs', 0)}, retried {pr_ci.get('retried_runs', 0)})"
    )
    train_line = (
        f"- Merge train first attempt (genuine run conclusion): {train_genuine.get('decided', 0)} decided "
        f"({train_genuine.get('success', 0)} success, {train_genuine.get('failure', 0)} failure); "
        f"rate {_ratio_text(ratios, 'train_first_attempt_genuine_success', percent=True)}; other {train_genuine.get('other', 0)}; "
        f"active trains {train.get('active_trains', 0)}; unknown attempt-1 {train_unknown.get('attempt1_unavailable', 0)}"
    )
    proxy_line = f"- Merge train merge-job proxy (NOT genuine validation success): {train_proxy.get('merged', 0)}/{train_proxy.get('active', 0)} merge jobs succeeded; rate {_ratio_text(ratios, 'train_first_attempt_merge_proxy_success', percent=True)}"
    minutes_line = (
        f"- Total: {minutes.get('total', 0)} min; per day {_ratio_text(ratios, 'runner_minutes_per_day')} min/day; "
        f"first-attempt {minutes.get('first_attempt', 0)} (PR CI {minutes.get('pr_ci_first_attempt', 0)}, "
        f"train {minutes.get('train_first_attempt', 0)}); rerun {minutes.get('rerun', 0)}; "
        f"cancelled {minutes.get('cancelled', 0)}; train no-op overhead {minutes.get('train_noop_overhead', 0)}; "
        f"uncategorised {minutes.get('uncategorised', 0)}"
    )
    per_pr_line = f"- Per merged PR: {_ratio_text(ratios, 'runner_minutes_per_merged_pr')} min ({report.get('merged_prs', 0)} merged PRs in window; date-granular search count)"
    throughput_line = f"- Throughput: merged PRs/day {_ratio_text(ratios, 'merged_prs_per_day')}; active trains/day {_ratio_text(ratios, 'active_trains_per_day')}"
    repeated_line = (
        f"- Repeated spend: {repeated.get('minutes', 0)} min; share of total {_ratio_text(ratios, 'repeated_spend_share_of_total', percent=True)}; "
        f"rerun {repeated.get('rerun_minutes', 0)} min across {repeated.get('retried_runs', 0)} retried runs; "
        f"cancelled {repeated.get('cancelled_minutes', 0)} min across {repeated.get('cancelled_runs', 0)} cancelled runs"
    )
    missing_line = f"- Missing data: fetch errors {missing.get('fetch_errors', 0)}, first attempt unavailable {missing.get('first_attempt_unavailable', 0)}, attempts unmeasured {missing.get('attempts_unmeasured', 0)}, runs without created_at {missing.get('runs_without_created_at', 0)}"

    lines = [
        "# CI efficiency (read-only)",
        "",
        f"Window: {window.get('since', '?')} .. {window.get('until', '?')} ({window.get('days', 0)} days)",
        sample_line,
        quality_line,
        "",
        "## First-attempt outcomes",
        pr_line,
        train_line,
        proxy_line,
        "",
        "## Runner minutes",
        minutes_line,
        per_pr_line,
        f"- Missing timing jobs: {minutes.get('missing_timing_jobs', 0)}; skipped jobs: {minutes.get('skipped_jobs', 0)}",
        "",
        "## Throughput and repeated spend",
        throughput_line,
        repeated_line,
        f"- Uncategorised: {uncategorised.get('runs', 0)} non-PR CI runs, {uncategorised.get('jobs', 0)} jobs, {uncategorised.get('minutes', 0)} min",
        missing_line,
        "",
    ]
    lines.extend(_render_observed_lines(observed))

    audit = report.get("workflow_audit")
    if isinstance(audit, dict) and audit.get("checks") is not None:
        lines.extend(_render_audit_lines(audit))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only CI efficiency metrics, duplicate/workflow audit, and local JSON exports.",
        epilog=("All GitHub access is read-only (gh api GETs) inside a bounded, paginated date window. Output files are written only to the explicit --json-out/--history-out/--durations-out paths."),
    )
    parser.add_argument("--repo", default=None, help="OWNER/REPO (default: $GITHUB_REPOSITORY or `gh repo view`).")
    parser.add_argument("--measure", action="store_true", help="Run the GitHub measurement (read-only).")
    parser.add_argument("--days", type=int, default=None, help=f"Window length in days ending at --until (default {DEFAULT_DAYS}); implies --measure.")
    parser.add_argument("--since", default=None, help="Window start (YYYY-MM-DD or ISO-8601, UTC). Overrides --days.")
    parser.add_argument("--until", default=None, help="Window end (YYYY-MM-DD or ISO-8601, UTC). Defaults to now.")
    parser.add_argument("--max-runs", type=int, default=DEFAULT_MAX_RUNS, help=f"Max runs selected per workflow (default {DEFAULT_MAX_RUNS}, max {MAX_MAX_RUNS}).")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, help=f"Max API pages per listing (default {DEFAULT_MAX_PAGES}, max {MAX_MAX_PAGES}).")
    parser.add_argument("--max-attempt-fetches", type=int, default=DEFAULT_MAX_ATTEMPT_FETCHES, help="Max earlier-attempt lookups for retried runs.")
    parser.add_argument("--json-out", default=None, help="Write the measurement report JSON to this path.")
    parser.add_argument("--summary-file", default=None, help="Append the markdown report to this file (e.g. $GITHUB_STEP_SUMMARY).")
    parser.add_argument("--history-in", default=None, help="Local failures+changed-paths JSON for the association export.")
    parser.add_argument("--history-out", default=None, help="Write the file->test association JSON to this path.")
    parser.add_argument("--artifacts-root", default=None, help="Directory holding train-evidence-* artifacts.")
    parser.add_argument("--durations-out", default=None, help="Write the per-file durations JSON map to this path.")
    parser.add_argument("--workflows-dir", default=str(DEFAULT_WORKFLOWS_DIR), help="Workflow directory for the static audit.")
    return parser.parse_args(argv)


def _write_json(path: str, payload: Any) -> bool:
    """Write JSON to ``path``; report a clear error and return False on failure."""
    try:
        safe_path = _safe_local_path(path, "output path")
        safe_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"error: cannot write {path}: {exc}", file=sys.stderr)
        return False
    return True


def _run_static_audit(workflows_dir: Path) -> dict[str, Any] | None:
    try:
        return audit_workflows(workflows_dir)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def _run_history(history_in: str, history_out: str | None) -> int:
    try:
        history_path = _safe_local_path(history_in, "--history-in")
    except ValueError as exc:
        print(f"error: cannot read --history-in {history_in}: {exc}", file=sys.stderr)
        return 2
    try:
        raw = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"error: cannot read --history-in {history_in}: {exc}", file=sys.stderr)
        return 2
    try:
        associations = build_associations(raw)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if history_out and not _write_json(history_out, associations):
        return 2
    confirmed = sum(1 for item in associations["associations"] if item["confidence"] == "confirmed")
    cooccurrence = len(associations["associations"]) - confirmed
    print(f"History associations: {len(associations['associations'])} (confirmed {confirmed}, cooccurrence {cooccurrence})")
    return 0


def _run_durations(artifacts_root: str, durations_out: str | None) -> int:
    try:
        root = _safe_local_path(artifacts_root, "--artifacts-root")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"error: --artifacts-root {artifacts_root} does not exist or is not a directory", file=sys.stderr)
        return 2
    try:
        durations, tallies = collect_durations(root)
    except OSError as exc:
        print(f"error: cannot read --artifacts-root {artifacts_root}: {exc}", file=sys.stderr)
        return 2
    if durations_out and not _write_json(durations_out, durations):
        return 2
    print(
        "Durations: {files} file(s), {tests} observation(s) from {artifacts} artifact(s); untrusted entries skipped {untrusted}; unreadable artifacts {unreadable}; empty {empty}; escaped {escaped}".format(
            files=len(durations),
            tests=tallies["tests"],
            artifacts=tallies["artifacts"],
            untrusted=tallies["untrusted_entries"],
            unreadable=tallies["unreadable_artifacts"],
            empty=tallies["empty_artifacts"],
            escaped=tallies["escaped_entries"],
        )
    )
    return 0


def _validate_bounds(args: argparse.Namespace) -> str | None:
    if args.max_runs < 1 or args.max_runs > MAX_MAX_RUNS:
        return f"error: --max-runs must be between 1 and {MAX_MAX_RUNS}"
    if args.max_pages < 1 or args.max_pages > MAX_MAX_PAGES:
        return f"error: --max-pages must be between 1 and {MAX_MAX_PAGES}"
    if args.max_attempt_fetches < 0 or args.max_attempt_fetches > MAX_MAX_ATTEMPT_FETCHES:
        return f"error: --max-attempt-fetches must be between 0 and {MAX_MAX_ATTEMPT_FETCHES}"
    return None


def _validate_export_args(args: argparse.Namespace) -> str | None:
    if args.history_out and not args.history_in:
        return "error: --history-out requires --history-in"
    if args.durations_out and not args.artifacts_root:
        return "error: --durations-out requires --artifacts-root"
    return None


def _wants_measure(args: argparse.Namespace) -> bool:
    return args.measure or args.repo is not None or args.since is not None or args.until is not None or args.days is not None


def _validate_window_bounds(args: argparse.Namespace, *, want_measure: bool) -> str | None:
    days = args.days if args.days is not None else DEFAULT_DAYS
    if days < 1 or days > MAX_WINDOW_DAYS:
        return f"error: --days must be between 1 and {MAX_WINDOW_DAYS}"
    if args.json_out and not want_measure:
        return "error: --json-out requires a measurement (--measure, --repo, --since, --until, or --days)"
    return None


def _validated_args(argv: Sequence[str] | None) -> tuple[argparse.Namespace | None, bool]:
    args = _parse_args(argv)
    for error in (_validate_bounds(args), _validate_export_args(args)):
        if error is not None:
            print(error, file=sys.stderr)
            return None, False
    want_measure = _wants_measure(args)
    error = _validate_window_bounds(args, want_measure=want_measure)
    if error is not None:
        print(error, file=sys.stderr)
        return None, False
    return args, want_measure


def _static_audit_for(args: argparse.Namespace, want_measure: bool) -> tuple[bool, dict[str, Any] | None]:
    """Return ``(ok, audit)``; a pure local export does not need the workflow tree."""
    has_local_export = args.history_in is not None or args.artifacts_root is not None
    if not (want_measure or not has_local_export):
        return True, None
    audit = _run_static_audit(Path(args.workflows_dir))
    return audit is not None, audit


def _run_local_exports(args: argparse.Namespace) -> int:
    if args.history_in is not None:
        code = _run_history(args.history_in, args.history_out)
        if code != 0:
            return code
    if args.artifacts_root is not None:
        code = _run_durations(args.artifacts_root, args.durations_out)
        if code != 0:
            return code
    return 0


def _parse_measure_window(args: argparse.Namespace, days: int) -> tuple[datetime, datetime] | None:
    try:
        until = _parse_date_bound(args.until, end=True) if args.until else datetime.now(UTC)
        since = _parse_date_bound(args.since, end=False) if args.since else until - timedelta(days=days)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    if since >= until:
        print("error: --since must be earlier than --until", file=sys.stderr)
        return None
    if (until - since) > timedelta(days=MAX_WINDOW_DAYS):
        print(f"error: window exceeds the {MAX_WINDOW_DAYS}-day bound; narrow --since/--days", file=sys.stderr)
        return None
    return since, until


def _run_measurement(args: argparse.Namespace, audit: dict[str, Any] | None, since: datetime, until: datetime) -> dict[str, Any] | None:
    try:
        repo = resolve_repo(args.repo)
        client = GhClient()
        report = measure(
            client,
            repo=repo,
            since=since,
            until=until,
            max_runs=args.max_runs,
            max_pages=args.max_pages,
            max_attempt_fetches=args.max_attempt_fetches,
        )
    except (GhError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    report["repo"] = repo
    report["workflow_audit"] = audit
    return report


def _measure_from_args(args: argparse.Namespace, audit: dict[str, Any] | None) -> dict[str, Any] | None:
    days = args.days if args.days is not None else DEFAULT_DAYS
    window = _parse_measure_window(args, days)
    if window is None:
        return None
    since, until = window
    return _run_measurement(args, audit, since, until)


def _render_output(report: dict[str, Any] | None, audit: dict[str, Any] | None) -> str | None:
    if report is not None:
        return render_report(report)
    if audit is not None:
        return render_audit_only(audit)
    return None


def _append_summary_file(path: str, rendered: str) -> bool:
    try:
        safe_path = _safe_local_path(path, "--summary-file")
        with safe_path.open("a", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
    except (OSError, ValueError) as exc:
        print(f"error: cannot append to --summary-file {path}: {exc}", file=sys.stderr)
        return False
    return True


def _write_outputs(args: argparse.Namespace, report: dict[str, Any] | None, rendered: str | None) -> bool:
    if report is not None and args.json_out and not _write_json(args.json_out, report):
        return False
    if rendered is None or not args.summary_file:
        return True
    return _append_summary_file(args.summary_file, rendered)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point."""
    args, want_measure = _validated_args(argv)
    if args is None:
        return 2
    audit_ok, audit = _static_audit_for(args, want_measure)
    if not audit_ok:
        return 2
    export_code = _run_local_exports(args)
    if export_code != 0:
        return export_code
    report = _measure_from_args(args, audit) if want_measure else None
    if want_measure and report is None:
        return 2
    rendered = _render_output(report, audit)
    if rendered is not None:
        print(rendered)
    if not _write_outputs(args, report, rendered):
        return 2
    return 0


def render_audit_only(audit: dict[str, Any]) -> str:
    """Render the static workflow audit when no GitHub measurement ran."""
    lines = ["# CI workflow audit (static, read-only)", ""]
    lines.extend(
        [
            f"Workflows: {', '.join(audit.get('workflows', [])) or 'none'}",
            f"Jobs: {audit.get('jobs', {})}",
            f"Jobs with dependency cache enabled: {audit.get('cached_jobs', {})}",
            "",
            "## Multiple-workflow occurrences (not assumed intentional)",
        ]
    )
    multi = audit.get("multiple_workflow_occurrences", [])
    if multi:
        lines.extend(f"- {check}" for check in multi)
    else:
        lines.append(_NONE_LINE)
    lines.append("")
    lines.append("## Within-workflow intentional guards (explicit rationale)")
    guards = audit.get("within_workflow_guards", [])
    if guards:
        lines.extend(f"- {check}" for check in guards)
    else:
        lines.append(_NONE_LINE)
    lines.append("")
    lines.append("## Duplicates within one workflow (review)")
    duplicates = audit.get("within_workflow_duplicates", [])
    if duplicates:
        for entry in duplicates:
            jobs = "; ".join(f"{occ['workflow']}: {', '.join(occ['jobs'])}" for occ in entry["occurrences"])
            lines.append(f"- {entry['check']} ({jobs}) -- {entry['rationale']}")
    else:
        lines.append(_NONE_LINE)
    lines.append("")
    lines.append("## Dependency installs")
    for install in audit.get("installs", []):
        occ = "; ".join(f"{item['workflow']}: {len(item['jobs'])} job(s)" for item in install["occurrences"])
        lines.append(f"- {install['install']}: {install['occurrence_count']} job occurrence(s) [{occ}] -> {install['classification']}")
    if audit.get("repeated_lines_within_job"):
        lines.append("")
        lines.append("## Exact repeated command lines within one job")
        lines.extend(f"- {entry['workflow']}:{entry['job']} x{entry['count']}: {entry['command']}" for entry in audit["repeated_lines_within_job"])
    if audit.get("errors"):
        lines.append("")
        lines.append("## Parse errors")
        lines.extend(f"- {error}" for error in audit["errors"])
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
