"""Executable tests for .github/scripts/merge_train_triage.py.

These run the ACTUAL triage decision helper (not a copy of its rules) against
temporary evidence reports, PR changed-files maps and failed job strings, and
pin the conservative attribution contract:

* incomplete evidence (empty failed job list, missing report, parse error,
  empty report, unattributed failing file, non-test failing job) is ALWAYS
  inconclusive;
* every failed job is parsed (a later job is never lost);
* unknown/partial attribution notifies every admitted PR and implicates nobody.
"""

from __future__ import annotations

import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any


def _load(script_name: str) -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    module = module_from_spec(spec_from_loader(module_name, loader))
    loader.exec_module(module)
    return module


triage = _load("merge_train_triage.py")


def _write_evidence(directory: Path, shard: str, tests: list[dict[str, Any]], parse_errors: list[str] | None = None) -> None:
    payload = {
        "schema_version": 1,
        "shard": shard,
        "suite": "python",
        "tests": tests,
        "parse_errors": parse_errors or [],
    }
    (directory / f"{shard}.json").write_text(json.dumps(payload), encoding="utf-8")


def _four_unit_shards(directory: Path, failing_file: str) -> None:
    for shard in range(1, 5):
        tests = [{"file": "backend/tests/unit/test_ok.py", "seconds": 0.1, "outcome": "passed"}]
        if shard == 1:
            tests.append({"file": failing_file, "seconds": 0.2, "outcome": "failed"})
        _write_evidence(directory, f"backend-unit-shard-{shard}", tests)


def test_conclusive_when_every_failing_file_is_touched_by_an_admitted_pr(tmp_path: Path) -> None:
    """All unit shards present + attributed file -> conclusive implicated subset."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["backend/src/unrelated.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is True
    assert decision["implicated"] == [12]
    assert decision["notify"] == [12]
    assert decision["failed_jobs"] == ["backend-unit"]


def test_partial_match_is_inconclusive_and_notifies_everyone(tmp_path: Path) -> None:
    """One attributed file plus one unattributed file notifies all, blames none."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    with (evidence / "backend-unit-shard-2.json").open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    payload["tests"].append({"file": "backend/tests/unit/test_other.py", "seconds": 0.1, "outcome": "error"})
    (evidence / "backend-unit-shard-2.json").write_text(json.dumps(payload), encoding="utf-8")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["backend/src/x.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]
    assert "tests/unit/test_other.py" in decision["unattributed_files"]
    assert "not touched by any admitted PR" in decision["reason"]


def test_missing_shard_report_is_inconclusive(tmp_path: Path) -> None:
    """A missing matrix shard report makes the whole attribution inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    for shard in (1, 2, 3):
        _write_evidence(
            evidence,
            f"backend-unit-shard-{shard}",
            [{"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"}],
        )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert "missing train-evidence report" in decision["reason"]
    assert decision["notify"] == [12]


def test_parse_errors_and_empty_reports_are_inconclusive(tmp_path: Path) -> None:
    """Parse errors (including missing files) and empty reports are never conclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(evidence, "backend-unit-shard-2", [], parse_errors=["missing report: unit-shard-2.xml"])
    parsed = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert parsed["conclusive"] is False
    assert "parse error" in parsed["reason"]
    _write_evidence(evidence, "backend-unit-shard-2", [])
    empty = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert empty["conclusive"] is False
    assert "empty train-evidence report" in empty["reason"]


def test_empty_failed_jobs_is_inconclusive(tmp_path: Path) -> None:
    """An empty failed job list never yields a conclusive attribution."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="",
        admitted=[12],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert "empty or unavailable" in decision["reason"]
    assert not decision["implicated"]


def test_all_failed_jobs_are_parsed_and_non_test_jobs_block_conclusive(tmp_path: Path) -> None:
    """A later non-test job is not lost to greedy parsing and keeps it inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    for shard in range(1, 5):
        _write_evidence(
            evidence,
            f"integration-shard-{shard}",
            [{"file": "backend/tests/integration/test_a.py", "seconds": 0.1, "outcome": "failed"}] if shard == 1 else [{"file": "backend/tests/integration/test_a.py", "seconds": 0.1, "outcome": "passed"}],
        )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/integration/test_a.py"]},
        failed_jobs_raw="integration (failure), sonar (failure)",
        admitted=[12],
        blocked=False,
    )
    assert decision["failed_jobs"] == ["integration", "sonar"]
    assert decision["conclusive"] is False
    assert "sonar" in decision["reason"]
    assert decision["notify"] == [12]


def test_blocked_revalidation_is_not_treated_as_a_failure() -> None:
    """The revalidation-blocked path is inconclusive and blames nobody."""
    decision = triage.decide(
        report_dir=None,
        pr_files=None,
        failed_jobs_raw="",
        admitted=[12, 13],
        blocked=True,
    )
    assert decision["conclusive"] is False
    assert "revalidation was skipped" in decision["reason"]
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]


def test_cli_writes_decision_file(tmp_path: Path) -> None:
    """The CLI writes the decision JSON consumed by the workflow."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(json.dumps({"12": ["backend/tests/unit/test_a.py"]}), encoding="utf-8")
    out = tmp_path / "decision.json"
    code = triage.main(
        [
            "--evidence-dir",
            str(evidence),
            "--pr-files",
            str(pr_files),
            "--failed-jobs",
            "backend-unit (failure)",
            "--admitted",
            "12",
            "--blocked",
            "false",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    decision = json.loads(out.read_text(encoding="utf-8"))
    assert decision["conclusive"] is True
    assert decision["implicated"] == [12]


def test_parse_failed_jobs_handles_multiple_results() -> None:
    """Every comma-separated entry survives, regardless of result spelling."""
    parsed = triage.parse_failed_jobs("backend-unit (failure), bdd (timed_out), sonar-new-issues (cancelled)")
    assert parsed == ["backend-unit", "bdd", "sonar-new-issues"]


def test_every_failed_job_must_record_a_failure_outcome(tmp_path: Path) -> None:
    """A failed job whose report is non-empty but all-passing keeps attribution inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(
        evidence,
        "frontend",
        [{"file": "frontend/src/__tests__/App.spec.ts", "seconds": 0.1, "outcome": "passed"}],
    )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["frontend/src/__tests__/App.spec.ts"]},
        failed_jobs_raw="backend-unit (failure), frontend (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]
    assert "frontend" in decision["reason"]
    assert "no recorded failed/error test outcome" in decision["reason"]


def test_mixed_failed_jobs_are_conclusive_when_each_has_failure_evidence(tmp_path: Path) -> None:
    """Every failed job recording a failure outcome still allows conclusive attribution."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(
        evidence,
        "frontend",
        [{"file": "frontend/src/__tests__/App.spec.ts", "seconds": 0.1, "outcome": "error"}],
    )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={
            "12": ["backend/tests/unit/test_a.py"],
            "13": ["frontend/src/__tests__/App.spec.ts"],
        },
        failed_jobs_raw="backend-unit (failure), frontend (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is True
    assert decision["implicated"] == [12, 13]
    assert decision["notify"] == [12, 13]
