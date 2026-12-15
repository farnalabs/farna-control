"""Unit tests for scripts/ci_efficiency.py: metrics, gh fetch, and workflow audit.

Everything here is offline: the ``gh`` runner is a fake driven through the
public ``GhClient``/``measure`` seam, and the workflow audit runs against small
YAML fixtures in ``tmp_path``.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import ci_efficiency
import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeGh:
    """In-memory stand-in for ``gh api`` used as the ``GhClient`` runner."""

    def __init__(self) -> None:
        self.workflow_runs: dict[str, list[dict[str, Any]]] = {"ci.yml": [], "merge-queue.yml": []}
        self.latest_jobs: dict[int, list[dict[str, Any]]] = {}
        self.attempt_conclusions: dict[tuple[int, int], str] = {}
        self.attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.merged_prs = 0
        self.fail_job_runs: set[int] = set()
        self.calls: list[str] = []

    def _page(self, items: list[dict[str, Any]], query: dict[str, list[str]]) -> str:
        page = int(query.get("page", ["1"])[0])
        per_page = int(query.get("per_page", ["100"])[0])
        start = (page - 1) * per_page
        return json.dumps({"total_count": len(items), "jobs": items[start : start + per_page]})

    def __call__(self, args: list[str]) -> str:
        assert args[0] == "api"
        endpoint = args[1]
        self.calls.append(endpoint)
        parsed = urlparse("gh://x/" + endpoint.lstrip("/"))
        path = parsed.path.lstrip("/")
        query = parse_qs(parsed.query)

        match = re.match(r"repos/[^/]+/[^/]+/actions/workflows/([^/]+)/runs$", path)
        if match:
            items = self.workflow_runs.get(match.group(1), [])
            page = int(query.get("page", ["1"])[0])
            per_page = int(query.get("per_page", ["100"])[0])
            start = (page - 1) * per_page
            return json.dumps(items[start : start + per_page])

        match = re.match(r"repos/[^/]+/[^/]+/actions/runs/(\d+)/attempts/(\d+)/jobs$", path)
        if match:
            run_id, attempt = int(match.group(1)), int(match.group(2))
            return self._page(self.attempt_jobs.get((run_id, attempt), []), query)

        match = re.match(r"repos/[^/]+/[^/]+/actions/runs/(\d+)/attempts/(\d+)$", path)
        if match:
            run_id, attempt = int(match.group(1)), int(match.group(2))
            return json.dumps({"conclusion": self.attempt_conclusions.get((run_id, attempt), "")})

        match = re.match(r"repos/[^/]+/[^/]+/actions/runs/(\d+)/jobs$", path)
        if match:
            run_id = int(match.group(1))
            if run_id in self.fail_job_runs:
                raise ci_efficiency.GhError("simulated jobs API failure")
            return self._page(self.latest_jobs.get(run_id, []), query)

        if path == "search/issues":
            return json.dumps({"total_count": self.merged_prs, "items": []})

        raise AssertionError(f"unexpected gh endpoint: {endpoint}")


def _raw_run(
    run_id: int,
    *,
    conclusion: str = "success",
    status: str = "completed",
    event: str = "pull_request",
    attempt: int = 1,
    created_at: str = "2026-12-14T12:00:00Z",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "conclusion": conclusion,
        "status": status,
        "event": event,
        "created_at": created_at,
    }


def _raw_job(
    name: str,
    conclusion: str = "success",
    *,
    started: str | None = "2026-12-14T12:00:00Z",
    completed: str | None = "2026-12-14T12:10:00Z",
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "conclusion": conclusion,
        "started_at": started,
        "completed_at": completed,
        "steps": steps or [],
    }


def _job(name: str, conclusion: str = "success", minutes: float | None = 10.0) -> ci_efficiency.Job:
    return ci_efficiency.Job(name=name, conclusion=conclusion, minutes=minutes)


def _attempt(number: int, conclusion: str, jobs: tuple[ci_efficiency.Job, ...], available: bool = True) -> ci_efficiency.Attempt:
    return ci_efficiency.Attempt(number=number, conclusion=conclusion, jobs=jobs, jobs_available=available)


def _run(
    *,
    workflow: str,
    attempts: tuple[ci_efficiency.Attempt, ...],
    run_id: int = 1,
    event: str = "pull_request",
    status: str = "completed",
    conclusion: str = "success",
    attempt_count: int = 1,
) -> ci_efficiency.WorkflowRun:
    return ci_efficiency.WorkflowRun(
        run_id=run_id,
        workflow=workflow,
        event=event,
        status=status,
        conclusion=conclusion,
        created_at=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
        attempt_count=attempt_count,
        attempts=attempts,
    )


# ---------------------------------------------------------------------------
# Pure metric computation
# ---------------------------------------------------------------------------


def test_compute_metrics_classifies_retries_noops_skips_cancellations_and_missing() -> None:
    """Every messy run shape lands in the right bucket and no minutes vanish."""
    runs = [
        # PR CI: success first attempt (30 min)
        _run(workflow="ci", attempts=(_attempt(1, "success", (_job("Lint", "success", 10.0), _job("Test", "success", 20.0))),)),
        # PR CI: failure first attempt (5 min)
        _run(workflow="ci", run_id=2, conclusion="failure", attempts=(_attempt(1, "failure", (_job("Test", "failure", 5.0),)),)),
        # PR CI: cancelled first attempt (3 min)
        _run(workflow="ci", run_id=3, conclusion="cancelled", attempts=(_attempt(1, "cancelled", (_job("Init", "cancelled", 3.0),)),)),
        # PR CI: no-op (all jobs skipped)
        _run(workflow="ci", run_id=4, attempts=(_attempt(1, "success", (_job("Lint", "skipped", 0.0),)),)),
        # Non-PR CI run -> uncategorised
        _run(workflow="ci", run_id=5, event="workflow_dispatch", attempts=(_attempt(1, "success", (_job("Lint", "success", 4.0),)),)),
        # PR CI: retried. Attempt 1 failed (6 min), attempt 2 succeeded (4 min)
        _run(
            workflow="ci",
            run_id=6,
            attempt_count=2,
            attempts=(
                _attempt(1, "failure", (_job("Test", "failure", 6.0),)),
                _attempt(2, "success", (_job("Test", "success", 4.0),)),
            ),
        ),
        # PR CI: job with missing timing
        _run(workflow="ci", run_id=7, attempts=(_attempt(1, "success", (_job("Test", "success", None),)),)),
        # Train: active and merged first attempt (5 min)
        _run(
            workflow="train",
            run_id=8,
            event="schedule",
            attempts=(_attempt(1, "success", (_job("Merge train: build", "success", 2.0), _job("Merge train: merge", "success", 3.0))),),
        ),
        # Train: active but merge failed (5 min)
        _run(
            workflow="train",
            run_id=9,
            event="schedule",
            conclusion="failure",
            attempts=(_attempt(1, "failure", (_job("Merge train: build", "success", 2.0), _job("Merge train: merge", "failure", 3.0))),),
        ),
        # Train: no-op (build skipped; eligibility gate only)
        _run(
            workflow="train",
            run_id=10,
            event="schedule",
            attempts=(_attempt(1, "success", (_job("Merge-train eligibility gate", "success", 1.0), _job("Merge train: build", "skipped", 0.0))),),
        ),
        # Train: cancelled (2 min)
        _run(
            workflow="train",
            run_id=11,
            event="schedule",
            conclusion="cancelled",
            attempts=(_attempt(1, "cancelled", (_job("Merge train: build", "cancelled", 2.0),)),),
        ),
    ]
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    until = since + timedelta(days=1)

    report = ci_efficiency.compute_metrics(
        runs,
        merged_prs=4,
        since=since,
        until=until,
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": len(runs)},
    )

    pr_ci = report["pr_ci"]
    assert pr_ci["runs"] == 6
    first = pr_ci["first_attempt"]
    assert first["decided"] == 4
    assert first["success"] == 2
    assert first["failure"] == 2
    assert first["other"] == 0
    assert first["unavailable"] == 0
    assert first["success_rate"] == pytest.approx(0.5)
    assert pr_ci["cancelled_runs"] == 1
    assert pr_ci["noop_runs"] == 1
    assert pr_ci["retried_runs"] == 1

    train = report["train"]
    assert train["active_trains"] == 2
    genuine = train["genuine_first_attempt"]
    assert genuine["success"] == 1
    assert genuine["failure"] == 1
    assert genuine["success_rate"] == pytest.approx(0.5)
    proxy = train["merge_proxy"]
    assert proxy["merged"] == 1
    assert proxy["not_merged"] == 1
    assert proxy["success_rate"] == pytest.approx(0.5)
    assert train["noop_runs"] == 1
    assert train["cancelled_runs"] == 1

    minutes = report["runner_minutes"]
    assert minutes["pr_ci_first_attempt"] == pytest.approx(41.0)
    assert minutes["train_first_attempt"] == pytest.approx(10.0)
    assert minutes["first_attempt"] == pytest.approx(51.0)
    assert minutes["rerun"] == pytest.approx(4.0)
    assert minutes["cancelled"] == pytest.approx(5.0)
    assert minutes["train_noop_overhead"] == pytest.approx(1.0)
    assert minutes["uncategorised"] == pytest.approx(4.0)
    assert minutes["total"] == pytest.approx(65.0)
    # The missing-timing job makes the sample partial, so unmatched ratios are suppressed.
    assert minutes["per_merged_pr"] is None
    assert minutes["missing_timing_jobs"] == 1
    assert minutes["skipped_jobs"] == 2

    repeated = report["repeated_spend"]
    assert repeated["minutes"] == pytest.approx(9.0)
    assert repeated["rerun_minutes"] == pytest.approx(4.0)
    assert repeated["cancelled_minutes"] == pytest.approx(5.0)
    assert repeated["share_of_total"] == pytest.approx(0.1385)
    assert repeated["retried_runs"] == 1
    assert repeated["cancelled_runs"] == 2

    throughput = report["throughput"]
    assert throughput["merged_prs_per_day"] is None
    assert throughput["active_trains_per_day"] is None

    quality = report["quality"]
    assert quality["flags"] == ["partial"]
    assert quality["partial"] is True
    assert quality["capped"] is False
    assert quality["error"] is False
    assert any("missing timing" in reason for reason in quality["reasons"])

    ratios = report["ratios"]
    assert ratios["runner_minutes_per_merged_pr"]["value"] is None
    assert "partial" in ratios["runner_minutes_per_merged_pr"]["suppressed"]
    assert ratios["runner_minutes_per_merged_pr"]["denominator_label"]
    assert ratios["pr_ci_first_attempt_success"]["value"] == pytest.approx(0.5)
    assert ratios["pr_ci_first_attempt_success"]["denominator_label"]
    assert ratios["train_first_attempt_genuine_success"]["value"] == pytest.approx(0.5)
    assert ratios["train_first_attempt_merge_proxy_success"]["value"] == pytest.approx(0.5)
    assert "proxy" in ratios["train_first_attempt_merge_proxy_success"]["denominator_label"]

    uncategorised = report["uncategorised"]
    assert uncategorised["runs"] == 1
    assert uncategorised["jobs"] == 1
    assert uncategorised["minutes"] == pytest.approx(4.0)

    assert report["missing_data"]["first_attempt_unavailable"] == 0


def test_compute_metrics_handles_unavailable_first_attempt_and_rates_are_none() -> None:
    """An unreadable first attempt is counted and yields no fabricated rate."""
    failed_attempt = _attempt(1, "", (), available=False)
    runs = [
        _run(workflow="ci", attempts=(failed_attempt,)),
        _run(workflow="train", run_id=2, attempts=(failed_attempt,)),
    ]
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        runs,
        merged_prs=0,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 2},
    )

    assert report["pr_ci"]["first_attempt"]["unavailable"] == 1
    assert report["train"]["unknown"]["attempt1_unavailable"] == 1
    assert report["pr_ci"]["first_attempt"]["success_rate"] is None
    assert report["train"]["genuine_first_attempt"]["success_rate"] is None
    assert report["train"]["merge_proxy"]["success_rate"] is None
    assert report["runner_minutes"]["per_merged_pr"] is None
    assert report["missing_data"]["first_attempt_unavailable"] == 2
    assert report["quality"]["error"] is True
    assert report["ratios"]["pr_ci_first_attempt_success"]["suppressed"] == "error/incomplete data"


def test_compute_metrics_ignores_in_progress_runs_for_outcomes_but_keeps_spend() -> None:
    """An in-progress run is not a no-op or decided outcome; its spent minutes count."""
    in_progress_ci = _run(
        workflow="ci",
        status="in_progress",
        conclusion="",
        attempts=(_attempt(1, "", (_job("Test", "", 7.0),)),),
    )
    in_progress_train = _run(
        workflow="train",
        run_id=2,
        status="in_progress",
        conclusion="",
        attempts=(
            _attempt(
                1,
                "",
                (),
            ),
        ),
    )
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [in_progress_ci, in_progress_train],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 2},
    )

    assert report["pr_ci"]["in_progress"] == 1
    assert report["pr_ci"]["noop_runs"] == 0
    assert report["pr_ci"]["first_attempt"]["decided"] == 0
    assert report["pr_ci"]["first_attempt"]["success_rate"] is None
    assert report["train"]["in_progress"] == 1
    assert report["train"]["noop_runs"] == 0
    assert report["train"]["genuine_first_attempt"]["success_rate"] is None
    assert report["runner_minutes"]["pr_ci_first_attempt"] == pytest.approx(7.0)
    assert report["quality"]["partial"] is True
    assert any("in-progress" in reason for reason in report["quality"]["partial_reasons"])


def test_observed_audit_counts_install_named_steps_only() -> None:
    """Observed install steps exclude lockfile-drift wording and skipped steps/jobs."""
    steps = [
        {"name": "Install backend deps", "conclusion": "success", "started_at": "2026-12-14T12:00:00Z", "completed_at": "2026-12-14T12:01:00Z"},
        {"name": "Sync backend dependencies", "conclusion": "success", "started_at": "2026-12-14T12:01:00Z", "completed_at": "2026-12-14T12:02:00Z"},
        {"name": "Install skipped step", "conclusion": "skipped", "started_at": "2026-12-14T12:01:00Z", "completed_at": "2026-12-14T12:02:00Z"},
        {"name": "Check backend/uv.lock is in sync with backend/pyproject.toml", "conclusion": "success", "started_at": "2026-12-14T12:02:00Z", "completed_at": "2026-12-14T12:03:00Z"},
        {"name": "Lint (Backend)", "conclusion": "success", "started_at": "2026-12-14T12:03:00Z", "completed_at": "2026-12-14T12:04:00Z"},
    ]
    raw = _raw_job("Lint (Backend)", steps=steps)
    skipped_job = _raw_job(
        "Skipped install job",
        "skipped",
        steps=[{"name": "Install backend deps", "conclusion": "skipped", "started_at": "2026-12-14T12:00:00Z", "completed_at": "2026-12-14T12:01:00Z"}],
    )
    jobs = ci_efficiency._parse_jobs([raw, skipped_job])
    run = _run(workflow="ci", attempts=(_attempt(1, "success", jobs),))
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    install_steps = report["observed_audit"]["install_steps"]
    assert install_steps.get("Install backend deps") == 1
    assert install_steps.get("Sync backend dependencies") == 1
    assert "Install skipped step" not in install_steps
    assert "Check backend/uv.lock is in sync with backend/pyproject.toml" not in install_steps
    assert "Lint (Backend)" not in install_steps
    assert report["observed_audit"]["install_step_seconds"] == pytest.approx(120.0)


# ---------------------------------------------------------------------------
# measure() over the fake gh client
# ---------------------------------------------------------------------------


def _measure_since() -> datetime:
    return datetime(2026, 12, 14, 0, 0, tzinfo=UTC)


def _measure_until() -> datetime:
    return datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


def test_measure_fetches_bounded_window_paginates_and_reports_retries() -> None:
    """measure sends the created bound and page params, drops out-of-window runs."""
    fake = FakeGh()
    fake.workflow_runs["ci.yml"] = [
        _raw_run(101, created_at="2026-12-14T10:00:00Z", attempt=2, conclusion="success"),
        _raw_run(102, created_at="2026-12-14T11:00:00Z"),
        _raw_run(103, created_at="2026-12-10T11:00:00Z"),  # before the window
    ]
    fake.latest_jobs[101] = [_raw_job("Test (Backend) affected")]
    fake.latest_jobs[102] = [_raw_job("Test (Backend) affected")]
    fake.attempt_conclusions[(101, 1)] = "failure"
    fake.attempt_jobs[(101, 1)] = [_raw_job("Test (Backend) affected", "failure")]
    fake.workflow_runs["merge-queue.yml"] = []
    fake.merged_prs = 3

    client = ci_efficiency.GhClient(runner=fake)
    report = ci_efficiency.measure(
        client,
        repo="farnalabs/farna-control",
        since=_measure_since(),
        until=_measure_until(),
        max_runs=10,
        max_pages=2,
        max_attempt_fetches=5,
    )

    assert report["sample"]["runs_examined"] == 2
    assert report["sample"]["ci"]["runs_selected"] == 2
    assert report["merged_prs"] == 3
    assert report["pr_ci"]["retried_runs"] == 1
    assert report["pr_ci"]["first_attempt"]["failure"] == 1
    assert report["pr_ci"]["first_attempt"]["success"] == 1
    assert report["pr_ci"]["first_attempt"]["success_rate"] == pytest.approx(0.5)
    assert report["repeated_spend"]["rerun_minutes"] == pytest.approx(10.0)
    assert report["quality"]["capped"] is False
    assert report["quality"]["error"] is False

    workflow_calls = [call for call in fake.calls if "/actions/workflows/ci.yml/runs" in call]
    assert workflow_calls
    assert all("created=2026-12-14..2026-12-15" in call for call in workflow_calls)
    assert all("per_page=100" in call for call in workflow_calls)
    assert any("page=1" in call for call in workflow_calls)
    assert any("/actions/runs/101/attempts/1" in call for call in fake.calls)


def test_measure_paginates_a_full_first_page_into_the_second_page() -> None:
    """A full first page is followed by page 2 when the page budget allows."""
    fake = FakeGh()
    runs: list[dict[str, Any]] = []
    for index in range(101):
        runs.append(_raw_run(1000 + index, created_at="2026-12-14T10:00:00Z"))
    fake.workflow_runs["ci.yml"] = runs
    fake.workflow_runs["merge-queue.yml"] = []
    fake.latest_jobs[1000] = [_raw_job("Test (Backend) affected")]

    client = ci_efficiency.GhClient(runner=fake)
    report = ci_efficiency.measure(
        client,
        repo="farnalabs/farna-control",
        since=_measure_since(),
        until=_measure_until(),
        max_runs=1,
        max_pages=2,
        max_attempt_fetches=0,
    )

    assert report["sample"]["ci"]["runs_listed"] == 101
    assert report["sample"]["ci"]["pages"] == 2
    assert report["sample"]["ci"]["listing_truncated"] is False
    assert report["sample"]["ci"]["runs_truncated"] == 100
    assert report["sample"]["runs_examined"] == 1


def test_measure_records_truncation_when_page_budget_is_exhausted() -> None:
    """Reaching max_pages on a full page marks the listing truncated, not complete."""
    fake = FakeGh()
    fake.workflow_runs["ci.yml"] = [_raw_run(2000 + index, created_at="2026-12-14T10:00:00Z") for index in range(101)]
    fake.workflow_runs["merge-queue.yml"] = []
    fake.latest_jobs[2000] = [_raw_job("Test (Backend) affected")]

    client = ci_efficiency.GhClient(runner=fake)
    report = ci_efficiency.measure(
        client,
        repo="farnalabs/farna-control",
        since=_measure_since(),
        until=_measure_until(),
        max_runs=1,
        max_pages=1,
        max_attempt_fetches=0,
    )

    assert report["sample"]["ci"]["pages"] == 1
    assert report["sample"]["ci"]["listing_truncated"] is True


def test_measure_tolerates_jobs_api_failure_as_missing_data() -> None:
    """A jobs API failure is tallied and does not crash the measurement."""
    fake = FakeGh()
    fake.workflow_runs["ci.yml"] = [_raw_run(301)]
    fake.workflow_runs["merge-queue.yml"] = []
    fake.fail_job_runs.add(301)

    client = ci_efficiency.GhClient(runner=fake)
    report = ci_efficiency.measure(
        client,
        repo="farnalabs/farna-control",
        since=_measure_since(),
        until=_measure_until(),
        max_runs=5,
        max_pages=1,
        max_attempt_fetches=0,
    )

    assert report["missing_data"]["fetch_errors"] == 1
    assert report["missing_data"]["attempts_unmeasured"] == 1
    assert report["missing_data"]["first_attempt_unavailable"] == 1
    assert report["runner_minutes"]["total"] == pytest.approx(0.0)


def test_measure_raises_gh_error_when_workflow_listing_fails() -> None:
    """A failed workflow listing is a hard error, not an empty result."""

    def runner(args: list[str]) -> str:
        raise ci_efficiency.GhError("rate limited")

    client = ci_efficiency.GhClient(runner=runner)
    with pytest.raises(ci_efficiency.GhError, match="rate limited"):
        ci_efficiency.measure(
            client,
            repo="farnalabs/farna-control",
            since=_measure_since(),
            until=_measure_until(),
            max_runs=1,
            max_pages=1,
            max_attempt_fetches=0,
        )


def test_measure_without_retries_does_not_call_attempts_endpoint() -> None:
    """Attempt-1 runs fetch only their jobs endpoint."""
    fake = FakeGh()
    fake.workflow_runs["ci.yml"] = [_raw_run(401)]
    fake.workflow_runs["merge-queue.yml"] = []
    fake.latest_jobs[401] = [_raw_job("Test (Backend) affected")]

    client = ci_efficiency.GhClient(runner=fake)
    ci_efficiency.measure(
        client,
        repo="farnalabs/farna-control",
        since=_measure_since(),
        until=_measure_until(),
        max_runs=5,
        max_pages=1,
        max_attempt_fetches=2,
    )

    assert not any("/attempts/" in call for call in fake.calls)


# ---------------------------------------------------------------------------
# Static workflow audit (fixtures)
# ---------------------------------------------------------------------------


def _write_workflow(path: Path, name: str, jobs: dict[str, Any]) -> None:
    import yaml

    path.write_text(yaml.safe_dump({"name": name, "jobs": jobs}), encoding="utf-8")


def test_audit_workflows_classifies_parity_duplicates_and_installs(tmp_path: Path) -> None:
    """Cross-workflow parity, a true within-workflow duplicate, and installs are distinct."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    _write_workflow(
        workflows / "ci.yml",
        "CI",
        {
            "lint": {
                "steps": [
                    {"uses": "astral-sh/setup-uv@sha", "with": {"enable-cache": True}},
                    {"run": "uv sync --frozen"},
                    {"run": "uv run ruff check ."},
                    {"run": "uv run pytest tests/architecture/test_a.py"},
                ]
            },
            "arch": {"steps": [{"run": "uv run pytest tests/architecture/"}]},
            "dup": {"steps": [{"run": "uv run pytest tests/architecture/test_a.py"}]},
        },
    )
    _write_workflow(
        workflows / "merge-validate.yml",
        "Train",
        {
            "frontend": {
                "steps": [
                    {"uses": "actions/setup-node@sha", "with": {"cache": "pnpm"}},
                    {"run": "pnpm install --frozen-lockfile --ignore-scripts"},
                    {"run": "pnpm run lint"},
                ]
            },
            "backend": {"steps": [{"run": "uv sync --frozen"}, {"run": "uv run pytest tests/architecture/"}]},
        },
    )

    audit = ci_efficiency.audit_workflows(workflows)

    assert audit["workflows"] == ["ci.yml", "merge-validate.yml"]
    assert not audit["errors"]

    checks = {entry["check"]: entry for entry in audit["checks"]}
    assert checks["pytest-suite:tests/architecture"]["classification"] == "multiple-workflow-occurrences"
    assert checks["pytest-suite:tests/architecture"]["scope"] == "multiple-workflow"
    assert "pytest-suite:tests/architecture" in audit["multiple_workflow_occurrences"]
    assert "pytest-suite:tests/architecture" not in audit["within_workflow_guards"]
    assert checks["frontend-lint"]["classification"] == "single"
    duplicate = checks["pytest-file:tests/architecture/test_a.py"]
    assert duplicate["classification"] == "duplicate-within-workflow"
    assert [entry["check"] for entry in audit["within_workflow_duplicates"]] == ["pytest-file:tests/architecture/test_a.py"]

    installs = {entry["install"]: entry for entry in audit["installs"]}
    assert installs["uv-sync"]["occurrence_count"] == 2
    assert installs["uv-sync"]["classification"] == "per-job-isolation"
    assert installs["pnpm-install"]["occurrence_count"] == 1
    assert audit["cached_jobs"] == {"ci.yml": 1, "merge-validate.yml": 1}


def test_audit_workflows_flags_a_repeated_install_in_one_job(tmp_path: Path) -> None:
    """Two install commands in the same job are a duplicate, not isolation."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    _write_workflow(
        workflows / "ci.yml",
        "CI",
        {"one": {"steps": [{"run": "uv sync --frozen"}, {"run": "uv sync --frozen --group dev"}]}},
    )

    audit = ci_efficiency.audit_workflows(workflows)

    installs = {entry["install"]: entry for entry in audit["installs"]}
    assert installs["uv-sync"]["classification"] == "duplicate: repeated within one job"


def test_audit_workflows_flags_exact_repeated_command_line_in_one_job(tmp_path: Path) -> None:
    """The same check command written twice in one job is surfaced."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    _write_workflow(
        workflows / "ci.yml",
        "CI",
        {"one": {"steps": [{"run": "uv run ruff check .\nuv run ruff check ."}]}},
    )

    audit = ci_efficiency.audit_workflows(workflows)

    assert len(audit["repeated_lines_within_job"]) == 1
    assert audit["repeated_lines_within_job"][0]["command"] == "uv run ruff check ."
    assert audit["repeated_lines_within_job"][0]["count"] == 2


def test_audit_workflows_records_yaml_errors_without_crashing(tmp_path: Path) -> None:
    """A malformed workflow is reported in errors, never silently ignored."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("jobs: [unclosed", encoding="utf-8")

    audit = ci_efficiency.audit_workflows(workflows)

    assert audit["errors"]
    assert not audit["workflows"]


def test_audit_workflows_records_undecodable_workflow_without_crashing(tmp_path: Path) -> None:
    """A workflow with invalid UTF-8 bytes is reported in errors, never crashing the audit."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "ci.yml").write_bytes(b"\xff\xfe\x80")

    audit = ci_efficiency.audit_workflows(workflows)

    assert audit["errors"]
    assert not audit["workflows"]


def test_audit_workflows_raises_when_directory_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        ci_efficiency.audit_workflows(tmp_path / "absent")


def test_real_repo_audit_has_no_unexplained_within_workflow_duplicates() -> None:
    """The checked-in workflows' repeats are all classified as intentional."""
    audit = ci_efficiency.audit_workflows(Path(ci_efficiency.DEFAULT_WORKFLOWS_DIR))

    assert audit["workflows"]
    assert not audit["within_workflow_duplicates"]
    assert not audit["errors"]
    guards = [entry for entry in audit["checks"] if entry["scope"] == "within-workflow-guard"]
    for entry in guards:
        assert entry["classification"] == "intentional-parity"
        assert entry["rationale"].strip()


def test_every_known_intentional_repeat_has_a_rationale_and_classifies_as_a_guard(tmp_path: Path) -> None:
    """Each rationale entry is non-empty and actually turns its repeat into a guard."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    for (workflow_name, check), rationale in sorted(ci_efficiency._KNOWN_INTENTIONAL_REPEATS.items()):
        assert rationale.strip()
        named_commands = {"frontend-build": "pnpm run build", "frontend-unit-tests": "pnpm exec vitest run src"}
        command = named_commands.get(check, f"python3 .github/scripts/{check.removeprefix('script:')}")
        case_dir = tmp_path / workflow_name.replace(".yml", "") / check.replace(":", "-")
        case_dir.mkdir(parents=True)
        _write_workflow(
            case_dir / workflow_name,
            "Case",
            {"first": {"steps": [{"run": command}]}, "second": {"steps": [{"run": command}]}},
        )
        audit = ci_efficiency.audit_workflows(case_dir)
        checks = {entry["check"]: entry for entry in audit["checks"]}
        assert not audit["within_workflow_duplicates"]
        assert check in audit["within_workflow_guards"]
        assert checks[check]["classification"] == "intentional-parity"
        assert checks[check]["rationale"] == rationale


def test_merge_validate_train_shards_repeat_is_classified_intentional(tmp_path: Path) -> None:
    """A merge-validate repeat of script:train_shards.py is an intentional guard."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    _write_workflow(
        workflows / "merge-validate.yml",
        "Validate",
        {
            "train-shard-plan": {"steps": [{"run": "python3 ../scripts/train_shards.py plan --out /tmp/train_shards.json"}]},
            "unit-shard-1": {"steps": [{"run": "python3 ../scripts/train_shards.py select --shard 1 --from /tmp/train_shards.json"}]},
            "integration-shard-1": {"steps": [{"run": "python3 ../scripts/train_shards.py select --shard 1 --from /tmp/train_shards.json"}]},
        },
    )

    audit = ci_efficiency.audit_workflows(workflows)
    checks = {entry["check"]: entry for entry in audit["checks"]}

    assert not audit["errors"]
    assert not audit["within_workflow_duplicates"]
    assert "script:train_shards.py" in audit["within_workflow_guards"]
    assert checks["script:train_shards.py"]["classification"] == "intentional-parity"
    assert checks["script:train_shards.py"]["scope"] == "within-workflow-guard"
    assert checks["script:train_shards.py"]["rationale"] == ci_efficiency._KNOWN_INTENTIONAL_REPEATS[(ci_efficiency.VALIDATE_WORKFLOW, "script:train_shards.py")]


def test_merged_train_workflow_repeats_are_all_explained_guards(tmp_path: Path) -> None:
    """The merged merge-train workflows' deliberate repeats classify as guards, not duplicates."""
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    _write_workflow(
        workflows / "merge-queue.yml",
        "Queue",
        {
            "eligibility-gate": {"steps": [{"run": "python3 .github/scripts/merge_train_eligibility.py"}]},
            "freeze-gate": {"steps": [{"run": "python3 .github/scripts/release-freeze-check.py"}]},
            "admit": {"steps": [{"run": "python3 .github/scripts/merge_train_admit.py --out /tmp/train_manifest.json\npython3 .github/scripts/merge_train_triage.py --out /tmp/triage.json"}]},
            "build": {"steps": [{"run": "python3 .github/scripts/merge_train_build.py \\\n  --asset scripts/train_evidence.py \\\n  --asset .github/scripts/merge_train_admit.py \\\n  --asset .github/scripts/merge_train_eligibility.py \\\n  --asset .github/scripts/merge_train_triage.py"}]},
            "merge": {
                "steps": [
                    {"run": "python3 .github/scripts/merge_train_build.py --verify-composed-tree"},
                    {"run": "python3 .github/scripts/merge_train_triage.py --out /tmp/triage.json"},
                    {"run": "python3 .github/scripts/release-freeze-check.py"},
                ]
            },
        },
    )
    validate_jobs = {
        job: {"steps": [{"run": f"python3 ../scripts/train_evidence.py collect --shard {job}"}]}
        for job in (
            "backend-non-unit",
            "backend-unit",
            "bdd",
            "frontend",
            "frontend-unit-parity",
            "integration",
            "tier1b",
        )
    }
    validate_jobs["frontend"]["steps"].append({"run": "pnpm exec vitest run src --coverage"})
    validate_jobs["frontend"]["steps"].append({"run": "pnpm run build"})
    validate_jobs["frontend-unit-parity"]["steps"].append({"run": "pnpm exec vitest run src"})
    validate_jobs["bdd"]["steps"].append({"run": "pnpm run build"})
    _write_workflow(workflows / "merge-validate.yml", "Validate", validate_jobs)

    audit = ci_efficiency.audit_workflows(workflows)
    checks = {entry["check"]: entry for entry in audit["checks"]}

    assert not audit["errors"]
    assert not audit["within_workflow_duplicates"]
    expected_guards = (
        "frontend-build",
        "frontend-unit-tests",
        "script:merge_train_admit.py",
        "script:merge_train_build.py",
        "script:merge_train_eligibility.py",
        "script:merge_train_triage.py",
        "script:release-freeze-check.py",
        "script:train_evidence.py",
    )
    assert sorted(audit["within_workflow_guards"]) == sorted(expected_guards)
    for check in expected_guards:
        assert checks[check]["classification"] == "intentional-parity"
        assert checks[check]["rationale"].strip()


# ---------------------------------------------------------------------------
# Argument validation and CLI error paths
# ---------------------------------------------------------------------------


def test_history_out_without_history_in_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = ci_efficiency.main(["--history-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "--history-out requires --history-in" in capsys.readouterr().err


def test_durations_out_without_artifacts_root_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = ci_efficiency.main(["--durations-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "--durations-out requires --artifacts-root" in capsys.readouterr().err


def test_window_over_the_bound_is_rejected(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")
    code = ci_efficiency.main(["--measure", "--repo", "a/b", "--since", "2026-01-01", "--until", "2026-12-01", "--workflows-dir", str(workflows)])

    assert code == 2
    assert "window exceeds" in capsys.readouterr().err


def test_max_runs_above_the_cap_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    code = ci_efficiency.main(["--measure", "--max-runs", "100000"])

    assert code == 2
    assert "--max-runs must be between" in capsys.readouterr().err


def test_invalid_since_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    code = ci_efficiency.main(["--measure", "--repo", "a/b", "--since", "not-a-date", "--workflows-dir", str(workflows)])

    assert code == 2
    assert "invalid date" in capsys.readouterr().err


def test_missing_workflows_dir_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = ci_efficiency.main(["--workflows-dir", str(tmp_path / "absent")])

    assert code == 2
    assert "workflows directory not found" in capsys.readouterr().err


def test_gh_error_exits_two_with_message(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed gh read returns exit 2 with the error on stderr, not a traceback."""

    class FailingClient:
        def paginate(self, *args: Any, **kwargs: Any) -> Any:
            raise ci_efficiency.GhError("bad credentials")

        def api(self, *args: Any, **kwargs: Any) -> Any:
            raise ci_efficiency.GhError("bad credentials")

    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")
    monkeypatch.setattr(ci_efficiency, "GhClient", lambda: FailingClient())

    code = ci_efficiency.main(["--measure", "--repo", "a/b", "--workflows-dir", str(workflows)])

    assert code == 2
    assert "bad credentials" in capsys.readouterr().err


def test_audit_only_run_prints_static_report(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """With no measurement flags, the command prints the static audit only."""
    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text(
        "name: CI\njobs:\n  lint:\n    steps:\n      - run: uv sync --frozen\n      - run: uv run ruff check .\n",
        encoding="utf-8",
    )

    code = ci_efficiency.main(["--workflows-dir", str(workflows)])

    assert code == 0
    out = capsys.readouterr().out
    assert "CI workflow audit" in out
    assert "uv-sync" in out


def test_measure_writes_json_and_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful measure writes the JSON report and appends to --summary-file."""
    fake = FakeGh()
    fake.workflow_runs["ci.yml"] = [_raw_run(501)]
    fake.workflow_runs["merge-queue.yml"] = []
    fake.latest_jobs[501] = [_raw_job("Test (Backend) affected")]
    fake.merged_prs = 2
    real_client_cls = ci_efficiency.GhClient

    class FakeClient:
        def paginate(self, path: str, params: Any = None, *, items_key: str | None = None, max_pages: int = 1, per_page: int = 100) -> Any:
            client = real_client_cls(runner=fake)
            return client.paginate(path, params, items_key=items_key, max_pages=max_pages, per_page=per_page)

        def api(self, path: str, params: Any = None) -> Any:
            client = real_client_cls(runner=fake)
            return client.api(path, params)

    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")
    json_out = tmp_path / "report.json"
    summary = tmp_path / "summary.md"
    summary.write_text("existing\n", encoding="utf-8")
    monkeypatch.setattr(ci_efficiency, "GhClient", FakeClient)

    code = ci_efficiency.main(
        [
            "--measure",
            "--repo",
            "farnalabs/farna-control",
            "--since",
            "2026-12-14",
            "--until",
            "2026-12-15",
            "--max-runs",
            "5",
            "--max-pages",
            "1",
            "--workflows-dir",
            str(workflows),
            "--json-out",
            str(json_out),
            "--summary-file",
            str(summary),
        ]
    )

    assert code == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["repo"] == "farnalabs/farna-control"
    assert payload["merged_prs"] == 2
    assert "workflow_audit" in payload
    contents = summary.read_text(encoding="utf-8")
    assert contents.startswith("existing\n")
    assert "CI efficiency (read-only)" in contents
    out = capsys.readouterr().out
    assert "CI efficiency (read-only)" in out


# ---------------------------------------------------------------------------
# Additional edge-case coverage
# ---------------------------------------------------------------------------


def test_parse_date_bound_preserves_time_of_day_for_iso_timestamps() -> None:
    since = ci_efficiency._parse_date_bound("2026-12-14T10:30:00", end=False)
    until = ci_efficiency._parse_date_bound("2026-12-15T10:30:00", end=True)

    assert since == datetime(2026, 12, 14, 10, 30, tzinfo=UTC)
    assert until == datetime(2026, 12, 15, 10, 30, tzinfo=UTC)


def test_parse_date_bound_bare_dates_span_whole_days() -> None:
    since = ci_efficiency._parse_date_bound("2026-12-14", end=False)
    until = ci_efficiency._parse_date_bound("2026-12-15", end=True)

    assert since == datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    assert until == datetime(2026, 12, 15, 23, 59, 59, 999999, tzinfo=UTC)


def test_days_zero_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")

    code = ci_efficiency.main(["--measure", "--repo", "a/b", "--days", "0", "--workflows-dir", str(workflows)])

    assert code == 2
    assert "--days must be between" in capsys.readouterr().err


def test_huge_days_is_a_usage_error_not_an_overflow(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")

    code = ci_efficiency.main(["--measure", "--repo", "a/b", "--days", "1000000", "--workflows-dir", str(workflows)])

    assert code == 2
    assert "--days must be between" in capsys.readouterr().err


def test_json_out_without_a_measurement_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")

    code = ci_efficiency.main(["--json-out", str(tmp_path / "report.json"), "--workflows-dir", str(workflows)])

    assert code == 2
    assert "--json-out requires a measurement" in capsys.readouterr().err


def test_other_first_attempt_conclusion_is_outside_the_rate_denominator() -> None:
    runs = [
        _run(workflow="ci", run_id=1, attempts=(_attempt(1, "success", (_job("Test", "success", 10.0),)),)),
        _run(workflow="ci", run_id=2, conclusion="neutral", attempts=(_attempt(1, "neutral", (_job("Test", "neutral", 10.0),)),)),
    ]
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        runs,
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 2},
    )

    pr_ci = report["pr_ci"]
    assert pr_ci["first_attempt"]["decided"] == 1
    assert pr_ci["first_attempt"]["success"] == 1
    assert pr_ci["first_attempt"]["other"] == 1
    assert pr_ci["first_attempt"]["success_rate"] == pytest.approx(1.0)
    assert not report["quality"]["flags"]
    assert report["runner_minutes"]["per_merged_pr"] == pytest.approx(20.0)
    assert report["throughput"]["merged_prs_per_day"] == pytest.approx(1.0)
    assert report["throughput"]["active_trains_per_day"] == pytest.approx(0.0)
    ratio = report["ratios"]["runner_minutes_per_merged_pr"]
    assert ratio["denominator_label"] == "merged PRs in window (GitHub search; date-granular)"
    assert ratio["numerator"] == pytest.approx(20.0)
    assert ratio["denominator"] == 1
    assert ratio["suppressed"] is None


def test_job_tally_includes_missing_timing_and_skips_from_earlier_attempts() -> None:
    run = _run(
        workflow="ci",
        attempt_count=2,
        attempts=(
            _attempt(1, "failure", (_job("Test", "failure", None), _job("Build", "skipped", 0.0))),
            _attempt(2, "success", (_job("Test", "success", 4.0),)),
        ),
    )
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    assert report["runner_minutes"]["missing_timing_jobs"] == 1
    assert report["runner_minutes"]["skipped_jobs"] == 1


def test_in_progress_rerun_still_counts_a_final_first_attempt_outcome() -> None:
    run = _run(
        workflow="ci",
        status="in_progress",
        conclusion="",
        attempt_count=2,
        attempts=(
            _attempt(1, "failure", (_job("Test", "failure", 5.0),)),
            _attempt(2, "", (_job("Test", "", 2.0),)),
        ),
    )
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    assert report["pr_ci"]["in_progress"] == 1
    assert report["pr_ci"]["noop_runs"] == 0
    assert report["pr_ci"]["first_attempt"]["decided"] == 1
    assert report["pr_ci"]["first_attempt"]["failure"] == 1
    assert report["pr_ci"]["first_attempt"]["success_rate"] == pytest.approx(0.0)


def test_cancelled_non_pr_ci_run_is_uncategorised_not_cancelled_spend() -> None:
    run = _run(
        workflow="ci",
        event="workflow_dispatch",
        conclusion="cancelled",
        attempts=(_attempt(1, "cancelled", (_job("Lint", "cancelled", 3.0),)),),
    )
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    assert report["pr_ci"]["runs"] == 0
    assert report["uncategorised"]["runs"] == 1
    assert report["uncategorised"]["jobs"] == 1
    assert report["uncategorised"]["minutes"] == pytest.approx(3.0)
    assert report["repeated_spend"]["cancelled_minutes"] == pytest.approx(0.0)


def test_audit_workflows_does_not_auto_parity_multiple_workflows_and_keeps_explicit_guards(tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    _write_workflow(workflows / "ci.yml", "CI", {"lint": {"steps": [{"run": "uv run ruff check ."}]}})
    _write_workflow(workflows / "merge-validate.yml", "Train", {"lint": {"steps": [{"run": "uv run ruff check ."}]}})
    _write_workflow(
        workflows / "merge-queue.yml",
        "Queue",
        {
            "build": {"steps": [{"run": "python3 .github/scripts/merge_train_build.py --manifest x"}]},
            "merge": {"steps": [{"run": "python3 .github/scripts/merge_train_build.py --verify-composed-tree"}]},
        },
    )

    audit = ci_efficiency.audit_workflows(workflows)
    checks = {entry["check"]: entry for entry in audit["checks"]}

    assert "backend-ruff" in audit["multiple_workflow_occurrences"]
    assert "backend-ruff" not in audit["within_workflow_guards"]
    assert checks["backend-ruff"]["classification"] == "multiple-workflow-occurrences"
    assert checks["backend-ruff"]["scope"] == "multiple-workflow"
    assert "script:merge_train_build.py" not in audit["multiple_workflow_occurrences"]
    assert "script:merge_train_build.py" in audit["within_workflow_guards"]
    assert checks["script:merge_train_build.py"]["classification"] == "intentional-parity"
    assert checks["script:merge_train_build.py"]["scope"] == "within-workflow-guard"


def test_audit_workflows_does_not_call_a_two_workflow_check_single(tmp_path: Path) -> None:
    workflows = tmp_path / "wf"
    workflows.mkdir()
    _write_workflow(workflows / "ci.yml", "CI", {"lint": {"steps": [{"run": "uv run ruff check ."}]}})
    _write_workflow(workflows / "merge-queue.yml", "Queue", {"lint": {"steps": [{"run": "uv run ruff check ."}]}})

    audit = ci_efficiency.audit_workflows(workflows)
    checks = {entry["check"]: entry for entry in audit["checks"]}

    assert checks["backend-ruff"]["classification"] == "multiple-workflow-occurrences"
    assert checks["backend-ruff"]["scope"] == "multiple-workflow"
    assert "ci.yml" in checks["backend-ruff"]["rationale"]
    assert "merge-queue.yml" in checks["backend-ruff"]["rationale"]


def test_capped_sample_suppresses_unmatched_ratios_and_labels_denominators() -> None:
    run = _run(workflow="ci", attempts=(_attempt(1, "success", (_job("Test", "success", 10.0),)),))
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=5,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={
            "runs_examined": 1,
            "ci": {"listing_truncated": True, "runs_truncated": 3},
            "train": {"listing_truncated": False, "runs_truncated": 0},
        },
    )

    assert report["quality"]["capped"] is True
    assert report["quality"]["flags"] == ["capped"]
    assert any("capped" in reason for reason in report["quality"]["capped_reasons"])
    for key in (
        "runner_minutes_per_merged_pr",
        "runner_minutes_per_day",
        "merged_prs_per_day",
        "active_trains_per_day",
    ):
        ratio = report["ratios"][key]
        assert ratio["value"] is None
        assert ratio["suppressed"] == "capped sample"
        assert ratio["denominator_label"]
        assert isinstance(ratio["numerator"], (int, float))
        assert isinstance(ratio["denominator"], (int, float))
    assert report["runner_minutes"]["per_merged_pr"] is None
    assert report["throughput"]["merged_prs_per_day"] is None
    assert report["throughput"]["active_trains_per_day"] is None

    # A matched rate over the sampled decisions stays, labelled as sampled.
    pr_rate = report["ratios"]["pr_ci_first_attempt_success"]
    assert pr_rate["value"] == pytest.approx(1.0)
    assert pr_rate["sample_flags"] == ["capped"]
    assert pr_rate["denominator_label"] == "decided PR CI first attempts (success + failure)"


def test_partial_window_and_in_progress_suppress_unmatched_ratios() -> None:
    run = _run(workflow="ci", attempts=(_attempt(1, "success", (_job("Test", "success", 10.0),)),))
    since = datetime(2026, 12, 14, 10, 30, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=2,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    assert report["quality"]["partial"] is True
    assert any("whole UTC days" in reason for reason in report["quality"]["partial_reasons"])
    assert report["runner_minutes"]["per_merged_pr"] is None
    assert "partial" in report["ratios"]["runner_minutes_per_merged_pr"]["suppressed"]
    assert report["throughput"]["active_trains_per_day"] is None
    assert report["ratios"]["pr_ci_first_attempt_success"]["value"] == pytest.approx(1.0)


def test_train_genuine_first_attempt_is_separate_from_merge_job_proxy() -> None:
    def active_run(run_id: int, conclusion: str, merge_conclusion: str, *, event: str = "schedule") -> ci_efficiency.WorkflowRun:
        return _run(
            workflow="train",
            run_id=run_id,
            event=event,
            conclusion=conclusion,
            attempts=(
                _attempt(
                    1,
                    conclusion,
                    (
                        _job("Merge train: build", "success", 2.0),
                        _job("Merge train: merge", merge_conclusion, 2.0),
                    ),
                ),
            ),
        )

    runs = [
        active_run(1, "success", "success"),
        active_run(2, "failure", "success"),
        active_run(3, "failure", "failure"),
    ]
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        runs,
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 3},
    )

    train = report["train"]
    assert train["active_trains"] == 3
    genuine = train["genuine_first_attempt"]
    assert genuine["decided"] == 3
    assert genuine["success"] == 1
    assert genuine["failure"] == 2
    assert genuine["success_rate"] == pytest.approx(0.3333)
    proxy = train["merge_proxy"]
    assert proxy["active"] == 3
    assert proxy["merged"] == 2
    assert proxy["not_merged"] == 1
    assert proxy["success_rate"] == pytest.approx(0.6667)
    assert "proxy" in report["ratios"]["train_first_attempt_merge_proxy_success"]["denominator_label"]
    assert "run conclusion" in report["ratios"]["train_first_attempt_genuine_success"]["denominator_label"]
    assert not report["quality"]["flags"]


def test_train_unknown_attempt1_is_not_counted_as_noop_or_rate() -> None:
    run = _run(
        workflow="train",
        event="schedule",
        attempts=(_attempt(1, "", (), available=False),),
    )
    since = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)

    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=since,
        until=since + timedelta(days=1),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1},
    )

    train = report["train"]
    assert train["noop_runs"] == 0
    assert train["unknown"]["attempt1_unavailable"] == 1
    assert train["active_trains"] == 0
    assert train["genuine_first_attempt"]["success_rate"] is None
    assert train["merge_proxy"]["success_rate"] is None
    assert report["quality"]["error"] is True
