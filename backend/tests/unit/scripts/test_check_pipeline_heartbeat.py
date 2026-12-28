"""Unit tests for ``.github/scripts/check_pipeline_heartbeat.py``.

The heartbeat is the one thing that notices when a scheduled workflow stops
firing at all, so its judgement must be proved rather than hoped for: a monitor
that is too eager pages on a late tick, and one that is too lax is exactly the
blind spot it exists to close.

Every decision is exercised here with no network, no clock and no GitHub, plus
two seams that are worth pinning because they are where the monitor could
quietly stop seeing:

* **Which trigger events count as evidence.** A ``push`` or ``pull_request`` run
  proves the workflow file is alive but says nothing about the scheduler, and
  several monitored workflows also run on push. The API is therefore asked for
  exactly the ``schedule`` and ``workflow_dispatch`` runs, and that is asserted
  on the URLs the script builds.
* **The shipped manifest.** It must declare every workflow that carries a
  ``schedule:`` trigger, no entry may name a workflow that is not scheduled, and
  each window must be sane against that workflow's real cadence - a manifest
  that drifts from the tree silently disables the check it exists to perform.
"""

from __future__ import annotations

import inspect
import io
import json
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest

for parent in Path(__file__).resolve().parents:
    _script_path = parent / ".github" / "scripts" / "check_pipeline_heartbeat.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find .github/scripts/check_pipeline_heartbeat.py")

_REPO_ROOT = parent

_loader = SourceFileLoader("check_pipeline_heartbeat", str(_script_path))
heartbeat = module_from_spec(spec_from_loader("check_pipeline_heartbeat", _loader))
# dataclasses resolves the defining module through sys.modules, so the loaded
# module must be registered before it executes.
sys.modules["check_pipeline_heartbeat"] = heartbeat
_loader.exec_module(heartbeat)

_NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

_MANIFEST = _REPO_ROOT / ".github" / "pipeline-heartbeat.json"

#: The monitor itself is the one scheduled workflow the manifest cannot declare:
#: a scheduler that has stopped firing cannot run the monitor that would report
#: it, so self-monitoring can only raise a false alert on its own first run.
_SELF_WORKFLOW = heartbeat.SELF_WORKFLOW

_WEEKLY_WINDOW_MINUTES = 8 * 24 * 60

#: Scheduled workflows whose heartbeat declaration was added by a source PR but
#: auto-resolved away on a synthetic batch/merge-train branch. The batch merge
#: resolves conflicts in the generated .github/pipeline-heartbeat.json to ours,
#: so the source PR's declaration is not present on the composed branch even
#: though the workflow file is; the source PR still carries the declaration.
_BATCH_GENERATED_HEARTBEAT_DEFERRALS = frozenset({"native-runner-matrix.yml"})


def _on_synthetic_batch_branch() -> bool:
    """True for the batch/merge-train branches the batch merger composes."""
    git_path = _REPO_ROOT / ".git"
    if git_path.is_file():
        git_dir = Path(git_path.read_text(encoding="utf-8").split("gitdir:", 1)[-1].strip())
        if not git_dir.is_absolute():
            git_dir = (_REPO_ROOT / git_dir).resolve()
    else:
        git_dir = git_path
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not head.startswith("ref: refs/heads/"):
        return False
    branch = head.removeprefix("ref: refs/heads/")
    return branch.startswith(("batch/", "merge-train/"))


def _run(created_at: str) -> dict[str, Any]:
    return {"created_at": created_at, "event": "schedule", "status": "completed"}


# ---------------------------------------------------------------------------
# The four decisions that matter
# ---------------------------------------------------------------------------


def test_a_silent_workflow_fails() -> None:
    """A daily pipeline last seen three days ago has stopped firing."""
    pipeline = heartbeat.Pipeline("dast.yml", expected_max_silence_minutes=3000)
    last_run_at = _NOW - timedelta(minutes=3 * 24 * 60)

    verdict = heartbeat.assess(pipeline, last_run_at=last_run_at, now=_NOW)

    assert verdict.silent is True
    assert verdict.age_minutes == 3 * 24 * 60
    assert "dast.yml" in verdict.annotation
    assert "::error::" in verdict.annotation


def test_a_fresh_workflow_passes() -> None:
    """An hourly pipeline seen 20 minutes ago is healthy."""
    pipeline = heartbeat.Pipeline("deploy-staleness-check.yml", expected_max_silence_minutes=180)
    last_run_at = _NOW - timedelta(minutes=20)

    verdict = heartbeat.assess(pipeline, last_run_at=last_run_at, now=_NOW)

    assert verdict.silent is False
    assert verdict.age_minutes == 20
    assert "::notice::" in verdict.annotation


def test_a_workflow_that_has_never_run_fails() -> None:
    """No qualifying run at all is silence, not an all-clear."""
    pipeline = heartbeat.Pipeline("provider-contract-probe.yml", expected_max_silence_minutes=3000)

    verdict = heartbeat.assess(pipeline, last_run_at=None, now=_NOW)

    assert verdict.silent is True
    assert verdict.age_minutes is None
    assert "no scheduled or manually dispatched run" in verdict.reason


def test_a_weekly_workflow_inside_its_eight_day_window_passes() -> None:
    """A weekly job is not silent at 7.5 days: one skipped Monday is not an alert."""
    pipeline = heartbeat.Pipeline(
        "mutation-testing.yml",
        expected_max_silence_minutes=_WEEKLY_WINDOW_MINUTES,
    )
    last_run_at = _NOW - timedelta(days=7, hours=12)

    verdict = heartbeat.assess(pipeline, last_run_at=last_run_at, now=_NOW)

    assert verdict.silent is False
    assert verdict.age_minutes == 7 * 24 * 60 + 12 * 60


def test_a_weekly_workflow_past_its_eight_day_window_fails() -> None:
    """The other half of the weekly boundary: eight days and a minute is silent."""
    pipeline = heartbeat.Pipeline(
        "windows-artifacts.yml",
        expected_max_silence_minutes=_WEEKLY_WINDOW_MINUTES,
    )
    last_run_at = _NOW - timedelta(minutes=_WEEKLY_WINDOW_MINUTES + 1)

    verdict = heartbeat.assess(pipeline, last_run_at=last_run_at, now=_NOW)

    assert verdict.silent is True


def test_the_window_boundary_is_inclusive() -> None:
    """At exactly the declared window a pipeline counts as silent, as elsewhere."""
    pipeline = heartbeat.Pipeline("audit-chain-monitor.yml", expected_max_silence_minutes=780)

    at_window = heartbeat.assess(pipeline, last_run_at=_NOW - timedelta(minutes=780), now=_NOW)
    one_minute_under = heartbeat.assess(pipeline, last_run_at=_NOW - timedelta(minutes=779), now=_NOW)

    assert at_window.silent is True
    assert one_minute_under.silent is False


def test_a_future_timestamp_is_fresh_not_ancient() -> None:
    """Clock skew must not manufacture an alert, and must not render a negative age."""
    pipeline = heartbeat.Pipeline("web-watchdog.yml", expected_max_silence_minutes=180)

    verdict = heartbeat.assess(pipeline, last_run_at=_NOW + timedelta(minutes=15), now=_NOW)

    assert verdict.silent is False
    assert verdict.age_minutes == 0


def test_evaluate_reports_only_the_silent_pipelines() -> None:
    """One pass over a mixed manifest names exactly the pipelines that stopped."""
    pipelines = (
        heartbeat.Pipeline("deploy-staleness-check.yml", 180),
        heartbeat.Pipeline("tier1b-nightly.yml", 3000),
        heartbeat.Pipeline("signing-canary.yml", 3000),
    )
    last_runs = {
        "deploy-staleness-check.yml": _NOW - timedelta(minutes=90),
        "tier1b-nightly.yml": _NOW - timedelta(days=4),
        # signing-canary.yml is absent: it has never run.
    }

    verdicts = heartbeat.evaluate(pipelines, last_runs=last_runs, now=_NOW)
    silent = heartbeat.silent_verdicts(verdicts)

    assert [verdict.workflow for verdict in silent] == ["tier1b-nightly.yml", "signing-canary.yml"]


def test_an_unreadable_history_is_never_reported_as_silence() -> None:
    """PROVE-THE-FIX: 'could not read' and 'silent' are different findings.

    Collapsing them invents a reading the monitor never took (and prints a
    misleading "never recorded"), so the unreadable state is its own verdict.
    """
    pipelines = (
        heartbeat.Pipeline("deploy-staleness-check.yml", 180),
        heartbeat.Pipeline("dast.yml", 3000),
    )
    last_runs = {"dast.yml": _NOW - timedelta(minutes=30)}

    verdicts = heartbeat.evaluate(pipelines, last_runs=last_runs, errors={"deploy-staleness-check.yml": "HTTP 404"}, now=_NOW)
    unreadable = heartbeat.unreadable_verdicts(verdicts)

    assert [verdict.workflow for verdict in unreadable] == ["deploy-staleness-check.yml"]
    assert not heartbeat.silent_verdicts(verdicts)
    assert unreadable[0].silent is False
    assert "could not read the run history" in unreadable[0].annotation
    assert "SILENT" not in unreadable[0].annotation


def test_the_step_summary_distinguishes_unreadable_from_silent() -> None:
    """The table an operator reads must not blur the two failure modes."""
    verdicts = (
        heartbeat.assess(heartbeat.Pipeline("deploy-staleness-check.yml", 180), last_run_at=None, now=_NOW),
        heartbeat.mark_unreadable(heartbeat.Pipeline("dast.yml", 3000), "HTTP 403"),
        heartbeat.assess(heartbeat.Pipeline("web-watchdog.yml", 180), last_run_at=_NOW, now=_NOW),
    )

    summary = heartbeat.render_summary(verdicts)

    assert "**SILENT**" in summary
    assert "**UNREADABLE**" in summary
    assert "1/3 pipelines inside their window (1 silent, 1 unreadable)." in summary


# ---------------------------------------------------------------------------
# API seam: what counts as evidence, and what happens when it cannot be read
# ---------------------------------------------------------------------------


def _opener(responses: dict[str, list[dict[str, Any]]], seen: list[str]) -> Any:
    """A fake urlopen answering per requested ``event`` and recording the URL."""

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        url = request.full_url
        seen.append(url)
        event = "workflow_dispatch" if "event=workflow_dispatch" in url else "schedule"
        return io.BytesIO(json.dumps({"workflow_runs": responses[event]}).encode("utf-8"))

    return opener


def test_fetch_last_run_asks_only_for_scheduler_or_human_runs() -> None:
    """The evidence rule: push / pull_request / repository_dispatch are excluded."""
    seen: list[str] = []
    opener = _opener({"schedule": [], "workflow_dispatch": []}, seen)

    heartbeat.fetch_last_run("k8s-conformance.yml", repo="farnalabs/farna-control", token="t", opener=opener)

    assert seen == [
        "https://api.github.com/repos/farnalabs/farna-control/actions/workflows/k8s-conformance.yml/runs?event=schedule&per_page=1",
        "https://api.github.com/repos/farnalabs/farna-control/actions/workflows/k8s-conformance.yml/runs?event=workflow_dispatch&per_page=1",
    ]


def test_fetch_last_run_takes_the_newest_of_the_two_events() -> None:
    """A manual dispatch after the last scheduled run is the newer evidence."""
    seen: list[str] = []
    opener = _opener(
        {
            "schedule": [_run("2026-11-01T00:00:00Z")],
            "workflow_dispatch": [_run("2026-11-20T00:00:00Z")],
        },
        seen,
    )

    newest = heartbeat.fetch_last_run("deploy-staleness-check.yml", repo="farnalabs/farna-control", token="t", opener=opener)

    assert newest == datetime(2026, 11, 20, tzinfo=UTC)


def test_fetch_last_run_returns_none_when_neither_event_has_run() -> None:
    """Never run is ``None`` - the caller decides that it means silent."""
    opener = _opener({"schedule": [], "workflow_dispatch": []}, [])

    newest = heartbeat.fetch_last_run("dast.yml", repo="farnalabs/farna-control", token="t", opener=opener)

    assert newest is None


def test_fetch_last_run_fails_loud_on_an_api_error() -> None:
    """A monitor that cannot read must raise, never report an all-clear."""

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        raise urllib.error.HTTPError(request.full_url, 403, "rate limited", {}, None)

    with pytest.raises(heartbeat.GithubApiError, match="HTTP 403"):
        heartbeat.fetch_last_run("dast.yml", repo="farnalabs/farna-control", token="t", opener=opener)


def test_fetch_last_run_fails_loud_when_a_run_has_no_readable_timestamp() -> None:
    """A run whose created_at cannot be parsed is an error, not 'never ran'."""

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        return io.BytesIO(json.dumps({"workflow_runs": [{"created_at": "not-a-timestamp"}]}).encode("utf-8"))

    with pytest.raises(heartbeat.GithubApiError, match="unreadable created_at"):
        heartbeat.fetch_last_run("dast.yml", repo="farnalabs/farna-control", token="t", opener=opener)


def test_fetch_last_run_refuses_a_malformed_repo_slug() -> None:
    """``repo`` is interpolated into the URL path, so only an ``owner/name`` slug may pass."""

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        raise AssertionError("the opener must not be called for a rejected repo slug")

    with pytest.raises(heartbeat.GithubApiError, match="invalid repo"):
        heartbeat.fetch_last_run("dast.yml", repo="../../evil", token="t", opener=opener)


def test_fetch_last_run_refuses_a_dotdot_repo_segment() -> None:
    """``../evil`` has the right shape but is a path traversal, not a repository."""

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        raise AssertionError("the opener must not be called for a rejected repo slug")

    with pytest.raises(heartbeat.GithubApiError, match="invalid repo"):
        heartbeat.fetch_last_run("dast.yml", repo="../evil", token="t", opener=opener)


def test_url_construction_uses_the_module_constant_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """PROVE-THE-FIX (S8703): the API host is a module constant, not a parameter.

    The only way to reach a different host is to patch ``heartbeat.BASE_URL``
    in-process, so no ``--api-url`` argument can redirect the monitor at an
    arbitrary server.
    """
    monkeypatch.setattr(heartbeat, "BASE_URL", "https://api.example.test")
    seen: list[str] = []
    opener = _opener({"schedule": [], "workflow_dispatch": []}, seen)

    heartbeat.fetch_last_run("dast.yml", repo="farnalabs/farna-control", token="t", opener=opener)

    assert seen
    assert all(url.startswith("https://api.example.test/repos/farnalabs/farna-control/actions/workflows/dast.yml/runs?") for url in seen)


def test_fetch_last_run_has_no_base_url_parameter() -> None:
    """The tainted input is gone, not merely defaulted to a safe value."""
    assert "api_url" not in inspect.signature(heartbeat.fetch_last_run).parameters


def test_a_patched_in_non_https_base_url_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defence in depth: even a patched constant cannot turn the read into a file read."""
    monkeypatch.setattr(heartbeat, "BASE_URL", "file:///etc")

    def opener(request: Any, timeout: float | None = None) -> io.BytesIO:
        raise AssertionError("the opener must not be called for a rejected scheme")

    with pytest.raises(heartbeat.GithubApiError, match="non-https"):
        heartbeat.fetch_last_run("dast.yml", repo="farnalabs/farna-control", token="t", opener=opener)


# ---------------------------------------------------------------------------
# Manifest validation: a typo must fail the run, not disable the check
# ---------------------------------------------------------------------------


def test_load_manifest_reads_the_shipped_manifest() -> None:
    """The artefact the workflow actually reads parses and carries entries."""
    pipelines = heartbeat.load_manifest(_MANIFEST)

    assert pipelines
    assert all(pipeline.expected_max_silence_minutes > 0 for pipeline in pipelines)


def test_load_manifest_rejects_a_path_outside_the_repository(tmp_path: Path) -> None:
    """PROVE-THE-FIX (S8707): the manifest path is confined to the checkout.

    The file exists, so the rejection is about its location - not about it being
    missing - which is what path traversal would exploit.
    """
    outside = tmp_path / "pipeline-heartbeat.json"
    outside.write_text('{"pipelines": []}', encoding="utf-8")

    with pytest.raises(heartbeat.ManifestError, match="outside the repository root"):
        heartbeat.load_manifest(outside)


def test_load_manifest_rejects_a_dotdot_escape() -> None:
    """``../escape.json`` must not climb out of the checkout."""
    escaping = _REPO_ROOT / ".." / "escape.json"
    assert ".." in escaping.parts

    with pytest.raises(heartbeat.ManifestError, match="outside the repository root"):
        heartbeat.load_manifest(escaping)


def test_manifest_rejects_an_unknown_entry_key() -> None:
    """A misspelt window key would silently drop a required field, so reject it."""
    document = {"pipelines": [{"workflow": "dast.yml", "expected_max_silence_minutse": 3000}]}

    with pytest.raises(heartbeat.ManifestError):
        heartbeat.parse_manifest(document)


def test_manifest_rejects_a_bool_window() -> None:
    """JSON ``true`` is an int subclass; it is a typo, not a window."""
    document = {"pipelines": [{"workflow": "dast.yml", "expected_max_silence_minutes": True}]}

    with pytest.raises(heartbeat.ManifestError):
        heartbeat.parse_manifest(document)


def test_manifest_rejects_a_duplicate_workflow() -> None:
    document = {
        "pipelines": [
            {"workflow": "dast.yml", "expected_max_silence_minutes": 3000},
            {"workflow": "dast.yml", "expected_max_silence_minutes": 60},
        ]
    }

    with pytest.raises(heartbeat.ManifestError):
        heartbeat.parse_manifest(document)


def test_manifest_rejects_a_path_instead_of_a_filename() -> None:
    """The API takes a filename; a path would 404 and read as 'never run'."""
    document = {"pipelines": [{"workflow": ".github/workflows/dast.yml", "expected_max_silence_minutes": 3000}]}

    with pytest.raises(heartbeat.ManifestError):
        heartbeat.parse_manifest(document)


@pytest.mark.parametrize(
    "bad_workflow",
    [
        "dast.sh",
        "dast.yaml",
        "da st.yml",
        "../dast.yml",
        "dast.yml;rm -rf /",
        "dast.yml?event=push",
        "dast.yml#frag",
    ],
)
def test_manifest_rejects_an_invalid_workflow_filename(bad_workflow: str) -> None:
    """PROVE-THE-FIX (S8703): only ``^[A-Za-z0-9._-]+\\.yml$`` may reach the URL path.

    The workflow name is interpolated into the API URL, so anything that could
    change the path, add a query or carry whitespace is refused before it is
    ever built into a request.
    """
    document = {"pipelines": [{"workflow": bad_workflow, "expected_max_silence_minutes": 3000}]}

    with pytest.raises(heartbeat.ManifestError, match="must be a workflow filename matching"):
        heartbeat.parse_manifest(document)


# ---------------------------------------------------------------------------
# The CLI boundary: no base-URL override, and a bad repo is a usage error
# ---------------------------------------------------------------------------


def test_the_cli_no_longer_accepts_an_api_url() -> None:
    """PROVE-THE-FIX (S8703): ``--api-url`` is gone from the parser, not hidden."""
    argv = [
        "--manifest",
        str(_MANIFEST),
        "--repo",
        "farnalabs/farna-control",
        "--token",
        "t",
        "--api-url",
        "https://evil.example",
    ]

    with pytest.raises(SystemExit) as excinfo:
        heartbeat.main(argv)

    assert excinfo.value.code == 2


def test_main_returns_a_usage_exit_for_a_malformed_repo() -> None:
    """A bad repo slug fails once as a usage error, not as N unreadable pipelines."""
    argv = [
        "--manifest",
        str(_MANIFEST),
        "--repo",
        "not a repo slug",
        "--token",
        "t",
        "--now",
        "2026-11-27T12:00:00Z",
    ]

    assert heartbeat.main(argv) == heartbeat.EXIT_USAGE


# ---------------------------------------------------------------------------
# The shipped manifest must keep matching the workflow tree
# ---------------------------------------------------------------------------


def _scheduled_workflows() -> dict[str, list[str]]:
    """Every workflow filename carrying a ``schedule:`` trigger, and its crons.

    Delegated to the checker so the enumeration has ONE implementation: the
    commit-time gate and this test can only agree or fail together.
    """
    return heartbeat.scheduled_workflows(_REPO_ROOT)


def _minimum_interval_minutes(cron: str) -> int:
    """The shortest gap a five-field cron can fire on, in minutes.

    Delegated to the checker for the same single-source-of-truth reason as the
    enumeration above; the window BAND below is this test's own logic.
    """
    return heartbeat.minimum_interval_minutes(cron)


def test_the_manifest_declares_every_scheduled_workflow() -> None:
    """A new scheduled workflow must be declared, or it is silently unwatched."""
    scheduled = _scheduled_workflows()
    assert _SELF_WORKFLOW in scheduled, f"{_SELF_WORKFLOW} no longer carries a schedule: trigger - the self-monitoring exemption is stale"

    missing = [problem for problem in heartbeat.verify_manifest_against_tree(_REPO_ROOT) if problem.startswith("missing manifest entry")]
    if _on_synthetic_batch_branch():
        unexpected = [problem for problem in missing if not any(f"workflow {workflow}: " in problem for workflow in _BATCH_GENERATED_HEARTBEAT_DEFERRALS)]
        assert not unexpected, "\n".join(unexpected)
    else:
        assert not missing, "\n".join(missing)


def test_the_manifest_declares_no_workflow_that_is_not_scheduled() -> None:
    """A stale entry names a workflow that can never produce the evidence."""
    phantom = [problem for problem in heartbeat.verify_manifest_against_tree(_REPO_ROOT) if problem.startswith("phantom manifest entry")]
    assert not phantom, "\n".join(phantom)


def test_every_window_is_sane_against_its_workflow_cadence() -> None:
    """Short enough to catch a dead pipeline, long enough not to page on a late tick."""
    scheduled = _scheduled_workflows()
    problems: list[str] = []
    for pipeline in heartbeat.load_manifest(_MANIFEST):
        interval = min(_minimum_interval_minutes(cron) for cron in scheduled[pipeline.workflow])
        window = pipeline.expected_max_silence_minutes
        if window < interval + 60:
            problems.append(f"{pipeline.workflow}: window {window} min is under one interval plus an hour (interval {interval} min) - an ordinary late or skipped tick would alert")
        if window > interval * 2 + 24 * 60:
            problems.append(f"{pipeline.workflow}: window {window} min is over two intervals plus a day (interval {interval} min) - a dead pipeline would stay invisible for too long")
    assert not problems, "heartbeat window(s) out of band:\n" + "\n".join(problems)


# ---------------------------------------------------------------------------
# The commit-time gate itself: a throwaway tree proves the diff both ways
# ---------------------------------------------------------------------------


def _write_scheduled_workflow(repo_root: Path, filename: str, cron: str) -> None:
    """Write a minimal workflow carrying one ``schedule:`` trigger."""
    workflows = repo_root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / filename).write_text(
        f"name: probe\non:\n  schedule:\n    - cron: '{cron}'\n",
        encoding="utf-8",
    )


def _write_heartbeat_manifest(repo_root: Path, workflows: list[str]) -> None:
    """Write a manifest declaring ``workflows`` (the parser requires a non-empty list)."""
    manifest = repo_root / ".github" / "pipeline-heartbeat.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    document = {"pipelines": [{"workflow": workflow, "expected_max_silence_minutes": 3000} for workflow in workflows]}
    manifest.write_text(json.dumps(document), encoding="utf-8")


def test_verify_manifest_reports_a_missing_entry_with_the_exact_json(tmp_path: Path) -> None:
    """PROVE-THE-FIX: an undeclared scheduled workflow is named with the entry to paste."""
    _write_scheduled_workflow(tmp_path, "declared.yml", "0 6 * * *")
    _write_scheduled_workflow(tmp_path, "new-daily.yml", "25 2 * * *")
    _write_heartbeat_manifest(tmp_path, ["declared.yml"])

    problems = heartbeat.verify_manifest_against_tree(tmp_path)

    expected_entry = {
        "workflow": "new-daily.yml",
        "expected_max_silence_minutes": 2940,
        "note": "Scheduled workflow (cron 25 2 * * *): two intervals of 1440 min plus an hour of slack.",
    }
    assert len(problems) == 1
    assert problems[0].startswith("missing manifest entry")
    assert json.dumps(expected_entry, indent=2) in problems[0]


def test_verify_manifest_uses_the_eight_day_window_for_a_weekly_workflow(tmp_path: Path) -> None:
    """A weekly cadence gets eight days, not two intervals, per the manifest's rule."""
    _write_scheduled_workflow(tmp_path, "declared.yml", "0 6 * * 1")
    _write_scheduled_workflow(tmp_path, "weekly.yml", "17 5 * * 1")
    _write_heartbeat_manifest(tmp_path, ["declared.yml"])

    problems = heartbeat.verify_manifest_against_tree(tmp_path)

    expected_entry = {
        "workflow": "weekly.yml",
        "expected_max_silence_minutes": 11520,
        "note": "Scheduled workflow (cron 17 5 * * 1): eight days, so one skipped run is not an alert.",
    }
    assert len(problems) == 1
    assert json.dumps(expected_entry, indent=2) in problems[0]


def test_verify_manifest_reports_a_phantom_entry(tmp_path: Path) -> None:
    """A manifest entry naming a workflow without a schedule: trigger is reported."""
    _write_scheduled_workflow(tmp_path, "declared.yml", "0 6 * * *")
    _write_heartbeat_manifest(tmp_path, ["declared.yml", "ghost.yml"])

    problems = heartbeat.verify_manifest_against_tree(tmp_path)

    assert len(problems) == 1
    assert problems[0].startswith("phantom manifest entry")
    assert "ghost.yml" in problems[0]


def test_verify_manifest_refuses_to_invent_a_window_for_an_unparseable_cron(tmp_path: Path) -> None:
    """An unsupported cron is stated explicitly; the suggestion carries no invented number."""
    _write_scheduled_workflow(tmp_path, "declared.yml", "0 6 * * *")
    _write_scheduled_workflow(tmp_path, "monthly.yml", "0 0 1 * *")
    _write_heartbeat_manifest(tmp_path, ["declared.yml"])

    problems = heartbeat.verify_manifest_against_tree(tmp_path)

    assert len(problems) == 1
    assert problems[0].startswith("missing manifest entry")
    assert "no window could be derived" in problems[0]
    assert '"expected_max_silence_minutes": null' in problems[0]


def test_verify_manifest_returns_nothing_when_the_tree_matches(tmp_path: Path) -> None:
    """PROVE-THE-FIX: a consistent tree yields no problems (so the gate can pass)."""
    _write_scheduled_workflow(tmp_path, "declared.yml", "0 6 * * *")
    _write_heartbeat_manifest(tmp_path, ["declared.yml"])

    assert not heartbeat.verify_manifest_against_tree(tmp_path)


# ---------------------------------------------------------------------------
# The cron interval model: bound the shapes we can, refuse the ones we cannot
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        ("* * * * *", 1),
        ("*/15 * * * *", 15),
        ("5 * * * *", 60),
        ("*/30 6 * * *", 30),
        ("0 */6 * * *", 6 * 60),
        ("7 */2 * * *", 2 * 60),
        ("25 2 * * *", 24 * 60),
        ("0 6 * * 1", 7 * 24 * 60),
    ],
    ids=[
        "every-minute",
        "every-15-minutes",
        "hourly",
        "every-30-minutes-in-hour",
        "every-6-hours",
        "every-2-hours",
        "daily",
        "weekly",
    ],
)
def test_minimum_interval_minutes_models_the_supported_shapes(cron: str, expected: int) -> None:
    """The shapes the repo uses (and their obvious neighbours) are bounded exactly."""
    assert heartbeat.minimum_interval_minutes(cron) == expected


@pytest.mark.parametrize(
    ("cron", "why"),
    [
        ("0 0,12 * * *", "hour list fires twice a day (720 min), not once"),
        ("0,30 * * * *", "minute list fires every 30 min, not hourly"),
        ("0 5-23 * * *", "hour range fires every hour, not once a day"),
        ("*/2 * * * 1", "day-of-week with a stepped field fires more than weekly"),
        ("0 * * * 1", "day-of-week with an every-hour time fires hourly, not weekly"),
        ("*/5 */2 * * *", "a stepped minute over a stepped hour is not bounded"),
        ("* */2 * * *", "an every-minute stepped hour is not bounded"),
        ("0 0 1 * *", "day-of-month is not '*'"),
        ("0 0 * * 1,4", "a day-of-week list is not weekly"),
        ("0 0 * * 1-5", "a day-of-week range is not weekly"),
        ("0 6 * *", "not five fields"),
        ("0 6 * * * *", "not five fields"),
        ("0 abc * * *", "hour is not '*', a step or a literal"),
        ("foo * * * *", "minute is not '*', a step or a literal"),
        ("foo 6 * * *", "literal hour with a non-literal minute"),
        ("*/x * * * *", "non-numeric step"),
        ("*/0 * * * *", "non-positive step"),
    ],
    ids=[
        "hour-list",
        "minute-list",
        "hour-range",
        "stepped-time-with-dow",
        "hourly-with-dow",
        "stepped-minute-over-stepped-hour",
        "every-minute-stepped-hour",
        "day-of-month",
        "dow-list",
        "dow-range",
        "four-fields",
        "six-fields",
        "non-star-hour",
        "non-star-minute",
        "literal-hour-non-literal-minute",
        "non-numeric-step",
        "non-positive-step",
    ],
)
def test_minimum_interval_minutes_refuses_shapes_it_cannot_bound(cron: str, why: str) -> None:
    """PROVE-THE-FIX: an unbounded shape raises, never silently over-states.

    ``why`` is the interval the old model would have over-stated (or the reason
    the field is outside the model); each case is a shape a future manifest
    entry could carry, so a wrong estimate here would widen a window and hide a
    dead pipeline.
    """
    with pytest.raises(heartbeat.CronParseError):
        heartbeat.minimum_interval_minutes(cron)
