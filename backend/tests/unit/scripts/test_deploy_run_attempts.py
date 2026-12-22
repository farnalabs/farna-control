"""Unit tests for ``.github/scripts/deploy_run_attempts.py`` (FAR-2152).

A throttled ``deploy.yml`` run concludes SUCCESS while shipping nothing, so the
deploy JOBS' conclusions are the only run-level facts that say whether a deploy
was attempted. FAR-3502: a skipped production deploy job is not by itself a
throttled no-op - a staging-E2E failure after a successful staging deploy
leaves production skipped and is still a failed deploy attempt. A run is
neutral only when BOTH the staging and production deploy jobs were skipped.

These tests drive the enrichment that attaches both job conclusions and the
combined deploy-attempt classification - the input the deploy-health evaluator
and the deploy watchdog use to classify an attempt by the artefact rather than
by the run's colour.

No network, no GitHub: ``gh`` is a fake runner.
"""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

for parent in Path(__file__).resolve().parents:
    _script_path = parent / ".github" / "scripts" / "deploy_run_attempts.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find .github/scripts/deploy_run_attempts.py")

_loader = SourceFileLoader("deploy_run_attempts", str(_script_path))
attempts = module_from_spec(spec_from_loader("deploy_run_attempts", _loader))
sys.modules["deploy_run_attempts"] = attempts
_loader.exec_module(attempts)

_REPO = "farnalabs/modulo"


def _run(
    run_id: int,
    *,
    status: str = "completed",
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "databaseId": run_id,
        "status": status,
        "conclusion": conclusion,
        "headSha": f"{run_id:08d}",
        "displayTitle": f"run {run_id}",
    }


class _FakeGh:
    """A fake ``gh api`` returning per-run staging/production job conclusions."""

    def __init__(
        self,
        conclusions: dict[int, tuple[str, str]],
        *,
        returncode: int = 0,
        stdout_override: str | None = None,
    ) -> None:
        self.conclusions = conclusions
        self.returncode = returncode
        self.stdout_override = stdout_override
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        run_id = 0
        for part in argv:
            if "/actions/runs/" in part:
                run_id = int(part.split("/actions/runs/")[1].split("/")[0])
        if self.stdout_override is not None:
            stdout = self.stdout_override
        else:
            staging, production = self.conclusions.get(run_id, ("", ""))
            stdout = json.dumps({"staging": staging, "production": production}) + "\n"
        return subprocess.CompletedProcess(argv, self.returncode, stdout, "")


def test_enrich_attaches_both_job_conclusions_and_combined_attempt() -> None:
    gh = _FakeGh(
        {
            111: ("skipped", "skipped"),
            222: ("success", "skipped"),
            333: ("failure", "skipped"),
            444: ("success", "success"),
        }
    )
    result = attempts.enrich(
        [
            _run(111),
            _run(222, conclusion="failure"),
            _run(333, conclusion="failure"),
            _run(444, conclusion="success"),
        ],
        repo=_REPO,
        runner=gh,
    )
    assert [r.get("staging_deploy_job_conclusion") for r in result] == ["skipped", "success", "failure", "success"]
    assert [r.get("production_deploy_job_conclusion") for r in result] == ["skipped", "skipped", "skipped", "success"]
    assert [r.get("deploy_job_conclusion") for r in result] == ["skipped", "success", "failure", "success"]


def test_staging_e2e_failure_after_staging_deploy_is_not_neutral() -> None:
    """FAR-3502: staging succeeded, production skipped, run failed in staging E2E."""
    gh = _FakeGh({111: ("success", "skipped")})
    result = attempts.enrich([_run(111, conclusion="failure")], repo=_REPO, runner=gh)
    assert result[0]["deploy_job_conclusion"] != "skipped"
    assert result[0]["deploy_job_conclusion"] == "success"


def test_throttle_only_both_deploy_jobs_skipped_is_neutral() -> None:
    gh = _FakeGh({111: ("skipped", "skipped")})
    result = attempts.enrich([_run(111, conclusion="success")], repo=_REPO, runner=gh)
    assert result[0]["deploy_job_conclusion"] == "skipped"


def test_classify_attempt_conclusion_neutral_only_when_both_jobs_skipped() -> None:
    assert attempts.classify_attempt_conclusion("skipped", "skipped") == "skipped"
    assert attempts.classify_attempt_conclusion("success", "skipped") == "success"
    assert attempts.classify_attempt_conclusion("failure", "skipped") == "failure"
    assert attempts.classify_attempt_conclusion("skipped", "success") == "success"
    assert attempts.classify_attempt_conclusion("success", "success") == "success"


def test_enrich_queries_both_deploy_jobs_with_a_full_job_page() -> None:
    gh = _FakeGh({111: ("skipped", "skipped")})
    attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert len(gh.calls) == 1
    argv = gh.calls[0]
    assert argv[0] == "gh"
    assert f"repos/{_REPO}/actions/runs/111/jobs?per_page=100" in argv
    jq_program = argv[argv.index("--jq") + 1]
    assert attempts.STAGING_DEPLOY_JOB_NAME in jq_program
    assert attempts.DEPLOY_JOB_NAME in jq_program
    assert "select(.name ==" in jq_program


def test_enrich_ignores_in_progress_runs() -> None:
    """Only a COMPLETED run has deploy-job conclusions worth reading."""
    gh = _FakeGh({111: ("success", "success")})
    result = attempts.enrich(
        [_run(111, status="in_progress", conclusion=""), _run(222, status="queued", conclusion="")],
        repo=_REPO,
        runner=gh,
    )
    assert not gh.calls
    assert "deploy_job_conclusion" not in result[0]
    assert "deploy_job_conclusion" not in result[1]


def test_enrich_is_bounded_by_the_limit() -> None:
    runs = [_run(index) for index in range(1, 8)]
    gh = _FakeGh(dict.fromkeys(range(1, 8), ("success", "success")))
    result = attempts.enrich(runs, repo=_REPO, limit=3, runner=gh)
    assert len(gh.calls) == 3
    assert result[3].get("deploy_job_conclusion") is None


def test_five_run_window_uses_the_same_both_jobs_classification() -> None:
    """FAR-3502: the default five-run enrichment window classifies each attempt
    with the same both-deploy-jobs rule (no run is neutral because production
    alone was skipped)."""
    gh = _FakeGh(
        {
            101: ("success", "skipped"),  # staging-E2E failure after staging deploy
            102: ("skipped", "skipped"),  # throttle-only / both skipped
            103: ("failure", "skipped"),  # staging deploy failure
            104: ("success", "success"),  # full deploy success
            105: ("skipped", "skipped"),  # both skipped again
            106: ("success", "skipped"),  # beyond the window
            107: ("skipped", "skipped"),  # beyond the window
        }
    )
    runs = [_run(run_id, conclusion="failure" if run_id in (101, 103) else "success") for run_id in range(101, 108)]
    result = attempts.enrich(runs, repo=_REPO, runner=gh)
    assert attempts.DEFAULT_LIMIT == 5
    assert len(gh.calls) == 5
    assert [r.get("deploy_job_conclusion") for r in result] == [
        "success",
        "skipped",
        "failure",
        "success",
        "skipped",
        None,
        None,
    ]
    assert "staging_deploy_job_conclusion" not in result[5]
    assert "staging_deploy_job_conclusion" not in result[6]


def test_enrich_fails_open_when_gh_errors() -> None:
    """An unreadable lookup leaves the fields ABSENT (unknown), never invented."""
    gh = _FakeGh({111: ("skipped", "skipped")}, returncode=1)
    result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert "deploy_job_conclusion" not in result[0]
    assert result[0]["databaseId"] == 111


def test_enrich_fails_open_when_gh_is_missing() -> None:
    def missing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh")

    result = attempts.enrich([_run(111)], repo=_REPO, runner=missing)
    assert "deploy_job_conclusion" not in result[0]


def test_enrich_handles_a_missing_job_name_as_unknown() -> None:
    """An empty jq result (the job was renamed) must not read as "skipped"."""
    gh = _FakeGh({})
    result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert "deploy_job_conclusion" not in result[0]


def test_enrich_fails_open_when_one_deploy_job_conclusion_is_missing() -> None:
    """Neutral needs BOTH deploy jobs skipped; one unknown leaves it UNKNOWN."""
    for pair in (("success", ""), ("", "skipped")):
        gh = _FakeGh({111: pair})
        result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
        assert "deploy_job_conclusion" not in result[0]


def test_enrich_fails_open_on_empty_job_output() -> None:
    gh = _FakeGh({}, stdout_override="")
    result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert "deploy_job_conclusion" not in result[0]


def test_enrich_fails_open_on_malformed_job_output() -> None:
    gh = _FakeGh({}, stdout_override="not-json\n")
    result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert "deploy_job_conclusion" not in result[0]


def test_enrich_fails_open_on_non_object_job_output() -> None:
    gh = _FakeGh({}, stdout_override="[1, 2]\n")
    result = attempts.enrich([_run(111)], repo=_REPO, runner=gh)
    assert "deploy_job_conclusion" not in result[0]


def test_enrich_preserves_order_and_every_other_field() -> None:
    gh = _FakeGh({111: ("skipped", "skipped")})
    runs = [_run(111), _run(222, status="in_progress", conclusion="")]
    result = attempts.enrich(runs, repo=_REPO, runner=gh)
    assert [r["databaseId"] for r in result] == [111, 222]
    assert result[0]["headSha"] == "00000111"
    assert result[1]["status"] == "in_progress"


def test_cli_writes_the_enriched_payload(tmp_path: Path) -> None:
    runs_path = tmp_path / "runs.json"
    out_path = tmp_path / "out.json"
    runs_path.write_text(json.dumps([_run(111)]), encoding="utf-8")
    original = attempts._deploy_job_conclusions
    attempts._deploy_job_conclusions = lambda repo, run_id, **kwargs: ("skipped", "skipped")  # type: ignore[assignment]
    try:
        exit_code = attempts.main(
            [
                "enrich",
                "--runs-json",
                str(runs_path),
                "--out",
                str(out_path),
                "--repo",
                _REPO,
            ]
        )
    finally:
        attempts._deploy_job_conclusions = original  # type: ignore[assignment]
    assert exit_code == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written[0]["deploy_job_conclusion"] == "skipped"
    assert written[0]["staging_deploy_job_conclusion"] == "skipped"
    assert written[0]["production_deploy_job_conclusion"] == "skipped"


def test_cli_rejects_a_non_list_payload(tmp_path: Path) -> None:
    runs_path = tmp_path / "runs.json"
    runs_path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    exit_code = attempts.main(
        [
            "enrich",
            "--runs-json",
            str(runs_path),
            "--out",
            str(tmp_path / "out.json"),
            "--repo",
            _REPO,
        ]
    )
    assert exit_code == 2
