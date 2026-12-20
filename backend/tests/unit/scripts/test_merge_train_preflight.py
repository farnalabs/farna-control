"""Executable tests for the diagnostic-evidence-driven targeted preflight (FAR-3469).

Pins the contract that a known-failing merge-train composition is preflighted
with ONLY its previously failing test selection before a full validation:

* planning reuses the recorded failing selection and a passed preflight result
  is cached only for the exact composition inputs fingerprint (a changed input
  invalidates it);
* a complete failing preflight fast-fails (skips the full suite) and yields a
  reliable, unattributed candidate-only regression decision - a failing test
  file no admitted PR touched stays valid evidence and no PR attribution is
  invented;
* a passing preflight never replaces the full validation (fast_fail stays false
  and the caller proceeds to the full required validation);
* missing/unreliable evidence, transient infrastructure exit codes, cancelled or
  contradictory evidence NEVER fast-fail;
* the merge-queue/merge-validate workflow wiring gates the full validation on a
  reliable preflight fast-fail and every merge step still requires the full
  validation job to have succeeded.
"""

from __future__ import annotations

import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest
import train_evidence as te
import yaml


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


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github" / "workflows" / "merge-queue.yml").exists():
            return parent
    raise RuntimeError("Could not find the repository root")


triage = _load("merge_train_triage.py")
fingerprint = _load("merge_train_fingerprint.py")
REPO_ROOT = _repo_root()


def _write_evidence(directory: Path, shard: str, tests: list[dict[str, Any]], parse_errors: list[str] | None = None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "shard": shard,
        "suite": "mixed",
        "tests": tests,
        "parse_errors": parse_errors or [],
    }
    (directory / f"train-evidence-{shard}.json").write_text(json.dumps(payload), encoding="utf-8")


def _test_entry(file: str, outcome: str) -> dict[str, Any]:
    return {"file": file, "seconds": 0.1, "outcome": outcome}


def _preflight_plan(selection: str) -> dict[str, Any]:
    return triage.plan_preflight(selection)


def _decision_for_failing_backend(tmp_path: Path) -> dict[str, Any]:
    plan = _preflight_plan("backend/tests/unit/test_a.py")
    evidence = tmp_path / "evidence"
    _write_evidence(evidence, "preflight-backend", [_test_entry("backend/tests/unit/test_a.py", "failed")])
    return triage.decide_preflight(plan, evidence, {"backend": "1", "frontend": ""})


def test_selection_planning_splits_sides_and_drops_unsafe_or_unrun_entries() -> None:
    raw = "\n".join(
        [
            "backend/tests/unit/test_a.py",
            "backend/tests/unit/test_a.py",
            "backend/tests/integration/test_db.py",
            "backend/tests/bdd/steps/test_auth.py",
            "backend/tests/architecture/test_x.py",
            "frontend/src/__tests__/A.spec.ts",
            "frontend/src/helpers/format.ts",
            "frontend/tests/e2e/flow.spec.ts",
            "../escape.py",
            "/abs/test_x.py",
            "backend/src/farna/not_a_test.py",
            "frontend/src/not-a-test.txt",
        ]
    )
    plan = triage.plan_preflight(raw)

    assert plan["selected"] == [
        "backend/tests/unit/test_a.py",
        "frontend/src/__tests__/A.spec.ts",
    ]
    assert plan["backend"] == ["tests/unit/test_a.py"]
    assert plan["frontend"] == ["src/__tests__/A.spec.ts"]


def test_selection_planning_caps_at_the_hard_ceiling() -> None:
    raw = "\n".join(f"backend/tests/unit/test_{index}.py" for index in range(80))
    plan = triage.plan_preflight(raw, max_tests=999)

    assert len(plan["selected"]) == triage.HARD_MAX_PREFLIGHT_TESTS


def test_preflight_plan_uses_recorded_selection_and_invalidates_on_changed_inputs(tmp_path: Path) -> None:
    inputs_a = "a" * 64
    train_a = "b" * 64
    record_body = te.format_failure_record(
        inputs_a,
        train_a,
        1_700_000_000,
        ["backend/tests/unit/test_a.py", "frontend/src/__tests__/A.spec.ts"],
        ["backend-unit", "frontend"],
    )
    comments_path = tmp_path / "comments.json"
    comments = [{"body": record_body, "created_at": None}]
    comments_path.write_text(json.dumps(comments), encoding="utf-8")
    current_path = tmp_path / "current.json"
    current_path.write_text(json.dumps({"inputs_fingerprint": inputs_a, "train_fingerprint": train_a}), encoding="utf-8")

    # A recorded failure selection with no cached outcome plans a targeted preflight,
    # even when the composition inputs have changed (a re-admitted composition).
    changed_path = tmp_path / "changed.json"
    changed_path.write_text(json.dumps({"inputs_fingerprint": "c" * 64, "train_fingerprint": train_a}), encoding="utf-8")
    changed = fingerprint.preflight_plan(current_path=changed_path, comments_path=comments_path)
    assert changed["required"] is True
    assert changed["selection"] == ["backend/tests/unit/test_a.py", "frontend/src/__tests__/A.spec.ts"]
    assert not changed["cached_outcome"]

    # A passed preflight for THIS exact inputs fingerprint is cached: no rerun needed.
    passed = te.format_preflight_record(inputs_a, "passed", 1_700_000_100, reason="preflight passed")
    comments.append({"body": passed, "created_at": None})
    comments_path.write_text(json.dumps(comments), encoding="utf-8")
    same = fingerprint.preflight_plan(current_path=current_path, comments_path=comments_path)
    assert same["required"] is False
    assert same["cached_outcome"] == "passed"

    # The same passed marker is IGNORED when the composition inputs changed.
    changed_after = fingerprint.preflight_plan(current_path=changed_path, comments_path=comments_path)
    assert changed_after["required"] is True
    assert not changed_after["cached_outcome"]


def test_preflight_plan_fails_open_when_comments_are_missing_or_unreadable(tmp_path: Path) -> None:
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "a" * 64, "train_fingerprint": "b" * 64}), encoding="utf-8")

    missing = fingerprint.preflight_plan(current_path=current, comments_path=tmp_path / "missing.json")
    assert missing["required"] is False
    assert not missing["selection"]

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    unreadable = fingerprint.preflight_plan(current_path=current, comments_path=corrupt)
    assert unreadable["required"] is False
    assert not unreadable["selection"]


@pytest.mark.parametrize(
    ("files", "origin_jobs", "reason_fragment"),
    [
        (["backend/tests/unit/test_a.py"], ["integration"], "not reproduced"),
        (["backend/tests/unit/test_a.py"], ["backend-unit", "bdd"], "not reproduced"),
        (["backend/tests/unit/test_a.py"], ["frontend"], "backend unit tests but did not originate"),
        (["frontend/src/__tests__/A.spec.ts"], ["backend-unit"], "frontend unit tests but did not originate"),
        (["backend/tests/unit/test_a.py"], [], "no originating validation job"),
    ],
)
def test_preflight_plan_falls_back_for_non_matching_origin_environments(
    tmp_path: Path,
    files: list[str],
    origin_jobs: list[str],
    reason_fragment: str,
) -> None:
    body = te.format_failure_record("a" * 64, "b" * 64, 1_700_000_000, files, origin_jobs)
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "c" * 64, "train_fingerprint": "d" * 64}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"body": body, "created_at": None}]), encoding="utf-8")

    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments)

    assert plan["required"] is False
    assert not plan["selection"]
    assert reason_fragment in plan["reason"]


def test_preflight_plan_treats_a_legacy_originless_marker_as_not_preflightable(tmp_path: Path) -> None:
    legacy = f"<!-- merge-train-failing-files:{'a' * 64}:{'b' * 64}:100:backend/tests/unit/test_a.py -->"
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "c" * 64}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"body": legacy, "created_at": None}]), encoding="utf-8")

    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments)

    assert plan["required"] is False
    assert not plan["selection"]
    assert "no originating validation job" in plan["reason"]


def test_empty_selection_record_clears_an_older_selection(tmp_path: Path) -> None:
    old_body = te.format_failure_record("a" * 64, "b" * 64, 1_000, ["backend/tests/unit/test_old.py"], ["backend-unit"])
    clearing = te.format_failure_record("a" * 64, "b" * 64, 2_000, [], ["backend-unit"])
    assert "merge-train-failing-files:" in clearing
    assert te.latest_failing_selection([{"body": old_body}, {"body": clearing}]) is None

    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "c" * 64}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text(
        json.dumps([{"body": old_body, "created_at": None}, {"body": clearing, "created_at": None}]),
        encoding="utf-8",
    )
    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments)

    assert plan["required"] is False
    assert not plan["selection"]
    assert "no recorded failing test selection" in plan["reason"]


def test_newer_fingerprint_only_failure_record_clears_an_older_selection(tmp_path: Path) -> None:
    """A newer legacy-shaped failure record (fingerprint only) beats an older selection."""
    old_body = te.format_failure_record("a" * 64, "b" * 64, 1_000, ["backend/tests/unit/test_old.py"], ["backend-unit"])
    newer_fingerprint_only = te.format_marker("a" * 64, "b" * 64, 2_000)
    comments = [
        {"body": old_body, "created_at": None},
        {"body": newer_fingerprint_only, "created_at": None},
    ]

    assert te.latest_failing_selection(comments) is None

    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "c" * 64, "train_fingerprint": "d" * 64}), encoding="utf-8")
    comments_path = tmp_path / "comments.json"
    comments_path.write_text(json.dumps(comments), encoding="utf-8")
    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments_path)

    assert plan["required"] is False
    assert not plan["selection"]


def test_non_unit_and_playwright_selection_paths_are_never_preflightable() -> None:
    """bdd/integration/tier1b/architecture/non-unit and Playwright specs are never selected."""
    paths = [
        "backend/tests/bdd/steps/test_auth.py",
        "backend/tests/integration/test_rate_bucket_redis.py",
        "backend/tests/integration/test_tier1b_connector.py",
        "backend/tests/architecture/test_x.py",
        "backend/tests/connectors/test_contract.py",
        "backend/tests/conformance/test_provider.py",
        "frontend/tests/e2e/flow.spec.ts",
        "frontend/tests/e2e/journeys/pipeline-lifecycle.spec.ts",
        "frontend/tests/e2e/canvas.visual.spec.ts",
    ]
    for path in paths:
        assert te.selection_path(path) is None, f"{path} must not be preflightable"
    assert not te.selection_paths(paths)


@pytest.mark.parametrize("origin_job", ["integration", "tier1b", "bdd", "backend-non-unit"])
def test_non_unit_originating_jobs_never_preflight_even_a_unit_looking_path(tmp_path: Path, origin_job: str) -> None:
    """The originating job must match the preflight environment, not just the path shape."""
    body = te.format_failure_record("a" * 64, "b" * 64, 1_700_000_000, ["backend/tests/unit/test_a.py"], [origin_job])
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "c" * 64, "train_fingerprint": "d" * 64}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([{"body": body, "created_at": None}]), encoding="utf-8")

    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments)

    assert plan["required"] is False
    assert not plan["selection"]
    assert "not reproduced" in plan["reason"]


def test_preflight_environment_reason_validates_selection_and_origin_jobs() -> None:
    assert te.selection_environment("scripts/not-a-selection.py") is None
    assert "no valid target test selection" in te.preflight_environment_reason([], ["backend-unit"])
    body = te.format_failure_record(
        "a" * 64,
        "b" * 64,
        100,
        ["backend/tests/unit/test_a.py"],
        ["", "bad job", "backend-unit"],
    )
    assert "backend-unit" in body
    assert "bad job" not in body


def test_preflight_plan_reads_dict_wrapped_comments(tmp_path: Path) -> None:
    inputs_fp = "a" * 64
    record_body = te.format_failure_record(
        inputs_fp,
        "b" * 64,
        1_700_000_000,
        ["backend/tests/unit/test_a.py"],
        ["backend-unit"],
    )
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": inputs_fp, "train_fingerprint": "b" * 64}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps({"comments": [{"body": record_body, "created_at": None}]}), encoding="utf-8")

    plan = fingerprint.preflight_plan(current_path=current, comments_path=comments)

    assert plan["required"] is True
    assert plan["selection"] == ["backend/tests/unit/test_a.py"]


def test_preflight_plan_cli_exits_nonzero_on_invalid_fingerprint(tmp_path: Path) -> None:
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"inputs_fingerprint": "not-a-fingerprint"}), encoding="utf-8")
    comments = tmp_path / "comments.json"
    comments.write_text("[]", encoding="utf-8")

    code = fingerprint.main(["preflight-plan", "--current", str(current), "--comments", str(comments)])

    assert code == 2


def test_failed_preflight_fast_fails_and_never_invents_pr_attribution(tmp_path: Path) -> None:
    decision = _decision_for_failing_backend(tmp_path)

    assert decision["outcome"] == "failed"
    assert decision["reliable"] is True
    assert decision["fast_fail"] is True
    assert decision["failing_files"] == ["backend/tests/unit/test_a.py"]

    attempt = triage.decide_from_preflight(decision, [12, 13])
    assert attempt["conclusive"] is False
    assert attempt["reliable"] is True
    assert not attempt["implicated"]
    assert attempt["notify"] == [12, 13]
    assert attempt["failed_jobs"] == ["preflight"]
    assert attempt["unattributed_files"] == ["tests/unit/test_a.py"]
    assert attempt["failing_selection"] == ["backend/tests/unit/test_a.py"]
    assert attempt["failing_origin_jobs"] == ["backend-unit"]
    assert "no PR attribution inferred" in attempt["reason"]


def test_failed_preflight_with_a_file_no_admitted_pr_touched_is_still_valid_evidence(tmp_path: Path) -> None:
    plan = _preflight_plan("backend/tests/unit/test_untouched_by_any_pr.py")
    evidence = tmp_path / "evidence"
    _write_evidence(
        evidence,
        "preflight-backend",
        [_test_entry("backend/tests/unit/test_untouched_by_any_pr.py", "error")],
    )

    decision = triage.decide_preflight(plan, evidence, {"backend": "1"})
    assert decision["fast_fail"] is True
    assert decision["failing_files"] == ["backend/tests/unit/test_untouched_by_any_pr.py"]

    attempt = triage.decide_from_preflight(decision, [7])
    assert attempt["reliable"] is True
    assert not attempt["implicated"]
    assert attempt["notify"] == [7]
    assert attempt["unattributed_files"] == ["tests/unit/test_untouched_by_any_pr.py"]
    assert attempt["failing_selection"] == ["backend/tests/unit/test_untouched_by_any_pr.py"]


def test_failed_frontend_preflight_records_frontend_origin(tmp_path: Path) -> None:
    plan = _preflight_plan("frontend/src/__tests__/A.spec.ts")
    evidence = tmp_path / "evidence"
    _write_evidence(evidence, "preflight-frontend", [_test_entry("frontend/src/__tests__/A.spec.ts", "failed")])
    decision = triage.decide_preflight(plan, evidence, {"frontend": "1"})

    attempt = triage.decide_from_preflight(decision, [3])

    assert attempt["reliable"] is True
    assert attempt["failing_selection"] == ["frontend/src/__tests__/A.spec.ts"]
    assert attempt["failing_origin_jobs"] == ["frontend"]


def test_passed_preflight_never_replaces_full_validation(tmp_path: Path) -> None:
    plan = triage.plan_preflight("backend/tests/unit/test_a.py\nfrontend/src/__tests__/A.spec.ts")
    evidence = tmp_path / "evidence"
    _write_evidence(evidence, "preflight-backend", [_test_entry("backend/tests/unit/test_a.py", "passed")])
    _write_evidence(evidence, "preflight-frontend", [_test_entry("frontend/src/__tests__/A.spec.ts", "passed")])

    decision = triage.decide_preflight(plan, evidence, {"backend": "0", "frontend": "0"})

    assert decision["outcome"] == "passed"
    assert decision["reliable"] is True
    assert decision["fast_fail"] is False
    assert not decision["failing_files"]


def test_transient_infrastructure_exit_code_never_fast_fails_even_with_failure_outcomes(tmp_path: Path) -> None:
    plan = _preflight_plan("backend/tests/unit/test_a.py")
    evidence = tmp_path / "evidence"
    _write_evidence(evidence, "preflight-backend", [_test_entry("backend/tests/unit/test_a.py", "failed")])

    for transient in (124, 137, 143):
        decision = triage.decide_preflight(plan, evidence, {"backend": str(transient)})
        assert decision["fast_fail"] is False
        assert decision["reliable"] is False
        assert decision["outcome"] == "inconclusive"
        assert "transient infrastructure code" in decision["reason"]


def test_missing_or_unreliable_preflight_evidence_never_fast_fails(tmp_path: Path) -> None:
    file_name = "backend/tests/unit/test_a.py"
    plan = _preflight_plan(file_name)

    missing_dir = tmp_path / "missing"
    missing = triage.decide_preflight(plan, missing_dir, {"backend": "1"})
    assert missing["fast_fail"] is False
    assert missing["outcome"] == "inconclusive"
    assert "missing train-evidence report" in missing["reason"]

    parse_dir = tmp_path / "parse_error"
    _write_evidence(parse_dir, "preflight-backend", [_test_entry(file_name, "failed")], parse_errors=["unparseable report"])
    parse_error = triage.decide_preflight(plan, parse_dir, {"backend": "1"})
    assert parse_error["fast_fail"] is False
    assert "parse error" in parse_error["reason"]

    empty_dir = tmp_path / "empty"
    _write_evidence(empty_dir, "preflight-backend", [])
    empty = triage.decide_preflight(plan, empty_dir, {"backend": "1"})
    assert empty["fast_fail"] is False
    assert "empty preflight backend evidence" in empty["reason"]

    no_exit_dir = tmp_path / "no_exit"
    _write_evidence(no_exit_dir, "preflight-backend", [_test_entry(file_name, "failed")])
    no_exit = triage.decide_preflight(plan, no_exit_dir, {"backend": ""})
    assert no_exit["fast_fail"] is False
    assert "missing exit code" in no_exit["reason"]

    passed_dir = tmp_path / "passed_but_nonzero"
    _write_evidence(passed_dir, "preflight-backend", [_test_entry(file_name, "passed")])
    nonzero_pass = triage.decide_preflight(plan, passed_dir, {"backend": "2"})
    assert nonzero_pass["fast_fail"] is False
    assert "without a recorded failing test outcome" in nonzero_pass["reason"]

    contradiction_dir = tmp_path / "contradiction"
    _write_evidence(contradiction_dir, "preflight-backend", [_test_entry(file_name, "failed")])
    contradiction = triage.decide_preflight(plan, contradiction_dir, {"backend": "0"})
    assert contradiction["fast_fail"] is False
    assert "contradictory" in contradiction["reason"]

    outside_dir = tmp_path / "outside_selection"
    _write_evidence(outside_dir, "preflight-backend", [_test_entry("backend/tests/unit/test_other.py", "failed")])
    outside = triage.decide_preflight(plan, outside_dir, {"backend": "1"})
    assert outside["fast_fail"] is False
    assert "outside the planned selection" in outside["reason"]

    missing_file_dir = tmp_path / "missing_planned_file"
    _write_evidence(missing_file_dir, "preflight-backend", [_test_entry("backend/tests/unit/test_a.py", "passed")])
    two_files_plan = _preflight_plan("backend/tests/unit/test_a.py\nbackend/tests/unit/test_b.py")
    missing_file = triage.decide_preflight(two_files_plan, missing_file_dir, {"backend": "0"})
    assert missing_file["fast_fail"] is False
    assert "missing planned file" in missing_file["reason"]

    no_selection = triage.decide_preflight(triage.plan_preflight(""), missing_dir, {"backend": "1"})
    assert no_selection["fast_fail"] is False
    assert "no valid target test selection" in no_selection["reason"]


def test_unreliable_preflight_decision_is_not_recordable(tmp_path: Path) -> None:
    plan = _preflight_plan("backend/tests/unit/test_a.py")
    unreliable = triage.decide_preflight(plan, tmp_path / "no_evidence", {"backend": "1"})
    attempt = triage.decide_from_preflight(unreliable, [5, 6])

    assert attempt["reliable"] is False
    assert attempt["conclusive"] is False
    assert not attempt["implicated"]
    assert attempt["notify"] == [5, 6]
    assert not attempt["failing_selection"]


def test_full_validation_decision_records_unattributed_failing_file_in_the_selection(tmp_path: Path) -> None:
    """The failure record's selection includes a failing file no PR touched (the attribution gap)."""
    report_dir = tmp_path / "evidence"
    for shard in range(1, 7):
        tests = [_test_entry("backend/tests/unit/test_ok.py", "passed")]
        if shard == 1:
            tests.append(_test_entry("backend/tests/unit/test_untouched.py", "failed"))
        _write_evidence(report_dir, f"backend-unit-shard-{shard}", tests)
    decision = triage.decide(
        report_dir=report_dir,
        pr_files={"12": ["backend/src/unrelated.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )

    assert decision["reliable"] is True
    assert decision["conclusive"] is False
    assert decision["notify"] == [12]
    assert not decision["implicated"]
    assert decision["failing_selection"] == ["backend/tests/unit/test_untouched.py"]
    assert decision["failing_origin_jobs"] == ["backend-unit"]
    assert "not touched by any admitted PR" in decision["reason"]


def test_failure_record_and_preflight_markers_round_trip() -> None:
    inputs_fp = "a" * 64
    train_fp = "b" * 64
    old_body = te.format_failure_record(inputs_fp, train_fp, 1_000, ["backend/tests/unit/test_old.py"], ["backend-unit"])
    body = te.format_failure_record(
        inputs_fp,
        train_fp,
        2_000,
        ["backend/tests/unit/test_new.py", "frontend/src/__tests__/New.spec.ts", "../escape.py"],
        ["backend-unit", "frontend-unit-parity"],
    )
    comments = [
        {"body": "ordinary comment", "created_at": None},
        {"body": old_body, "created_at": None},
        {"body": body, "created_at": None},
    ]

    latest = te.latest_failing_selection(comments)
    assert latest is not None
    assert latest["recorded_epoch"] == 2_000
    assert latest["files"] == ["backend/tests/unit/test_new.py", "frontend/src/__tests__/New.spec.ts"]
    assert latest["origin_jobs"] == ["backend-unit", "frontend-unit-parity"]

    passed = te.format_preflight_record(inputs_fp, "passed", 2_100, reason="ok", failing_files=[])
    failed = te.format_preflight_record(inputs_fp, "failed", 2_200, reason="still failing", failing_files=["backend/tests/unit/test_new.py"])
    comments.extend([{"body": passed, "created_at": None}, {"body": failed, "created_at": None}])
    outcome = te.latest_preflight_outcome(comments, inputs_fp)
    assert outcome is not None
    assert outcome["outcome"] == "failed"
    assert te.latest_preflight_outcome(comments, "c" * 64) is None

    with pytest.raises(ValueError, match="invalid preflight outcome"):
        te.format_preflight_marker(inputs_fp, "maybe", 2_300)


def _workflow(name: str) -> dict[str, Any]:
    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _job(name: str, job_id: str) -> dict[str, Any]:
    job = _workflow(name).get("jobs", {}).get(job_id)
    assert isinstance(job, dict), f"{name}: job {job_id!r} missing"
    return job


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def test_workflow_runs_targeted_preflight_before_full_validation() -> None:
    queue = _workflow("merge-queue.yml")
    jobs = queue["jobs"]
    build = jobs["build"]
    preflight = jobs["preflight"]
    validate = jobs["validate"]

    assert "preflight_required" in str(build.get("outputs") or "")
    assert "preflight_selection" in str(build.get("outputs") or "")
    preflight_plan_step = next(step for step in _steps(build) if step.get("id") == "preflight_plan")
    assert "merge_train_fingerprint.py preflight-plan" in str(preflight_plan_step.get("run") or "")

    assert preflight.get("uses") == "./.github/workflows/merge-validate.yml"
    assert "build" in str(preflight.get("needs") or "")
    preflight_if = str(preflight.get("if") or "")
    assert "needs.build.result == 'success'" in preflight_if
    assert "needs.build.outputs.preflight_required == 'true'" in preflight_if
    assert "needs.build.outputs.revalidation_blocked != 'true'" in preflight_if
    assert "preflight_decision_present" in (REPO_ROOT / ".github" / "workflows" / "merge-queue.yml").read_text(encoding="utf-8")
    preflight_with = preflight.get("with") or {}
    assert preflight_with.get("test_selection") == "${{ needs.build.outputs.preflight_selection }}"

    # Preflight-before-cost: build must not reserve full-validation spend when a
    # reliable targeted preflight is required; the reservation runs only AFTER
    # the preflight and only when the full validation is allowed to proceed.
    build_reserve_step = next(step for step in _steps(build) if step.get("id") == "cost_reserve")
    build_reserve_if = str(build_reserve_step.get("if") or "")
    assert "steps.preflight_plan.outputs.preflight_required != 'true'" in build_reserve_if
    assert "steps.preflight_plan.outputs.preflight_selection == ''" in build_reserve_if

    reserve_validation = jobs["reserve-validation"]
    assert reserve_validation.get("needs") == ["build", "preflight"]
    reserve_validation_if = str(reserve_validation.get("if") or "")
    assert "needs.preflight.outputs.preflight_fast_fail != 'true'" in reserve_validation_if
    assert "needs.build.outputs.cost_validation_reserved != 'true'" in reserve_validation_if
    reserve_validation_step = next(step for step in _steps(reserve_validation) if step.get("id") == "cost_reserve")
    assert "merge_cost_ledger.py reserve" in str(reserve_validation_step.get("run") or "")
    assert "--kind validation" in str(reserve_validation_step.get("run") or "")

    validate_if = str(validate.get("if") or "")
    assert "needs.build.result == 'success'" in validate_if
    assert "needs.build.outputs.should_validate == 'true'" in validate_if
    assert "needs.build.outputs.revalidation_blocked != 'true'" in validate_if
    assert "needs.preflight.outputs.preflight_fast_fail != 'true'" in validate_if
    assert "needs.build.outputs.cost_validation_reserved == 'true'" in validate_if
    assert "needs.reserve-validation.outputs.reserved == 'true'" in validate_if
    assert validate.get("uses") == "./.github/workflows/merge-validate.yml"
    assert "preflight" in str(validate.get("needs") or "")
    assert "reserve-validation" in str(validate.get("needs") or "")

    merge = jobs["merge"]
    assert "preflight" in str(merge.get("needs") or "")
    assert "reserve-validation" in str(merge.get("needs") or "")
    settle = next(step for step in _steps(merge) if step.get("name") == "Settle merge-cost ledger reservations from GitHub records")
    validation_reserved = str((settle.get("env") or {}).get("VALIDATION_RESERVED") or "")
    assert "needs.build.outputs.cost_validation_reserved == 'true'" in validation_reserved
    assert "needs.reserve-validation.outputs.reserved == 'true'" in validation_reserved
    ghmerge = next(step for step in _steps(merge) if step.get("id") == "ghmerge")
    assert "needs.validate.result == 'success'" in str(ghmerge.get("if") or "")
    stale = next(step for step in _steps(merge) if step.get("id") == "stale_train")
    assert "needs.validate.result == 'success'" in str(stale.get("if") or "")


def test_workflow_validate_preflight_mode_is_targeted_and_reuses_existing_setup() -> None:
    validate_workflow = _workflow("merge-validate.yml")
    on_block = validate_workflow.get("on") or validate_workflow.get(True) or {}
    call_inputs = (on_block.get("workflow_call") or {}).get("inputs") or {}
    dispatch_inputs = (on_block.get("workflow_dispatch") or {}).get("inputs") or {}
    assert "test_selection" in call_inputs
    assert "test_selection" in dispatch_inputs

    call_outputs = (on_block.get("workflow_call") or {}).get("outputs") or {}
    for output_name in ("preflight_outcome", "preflight_reliable", "preflight_fast_fail", "preflight_failing_files", "preflight_reason"):
        assert output_name in call_outputs

    jobs = validate_workflow["jobs"]
    preflight = jobs["preflight"]
    assert str(preflight.get("if") or "") == "${{ inputs.test_selection != '' }}"
    preflight_run = "\n".join(str(step.get("run") or "") for step in _steps(preflight))
    assert "merge_train_triage.py --mode preflight-plan" in preflight_run
    assert "merge_train_triage.py --mode preflight-decide" in preflight_run
    assert "pytest" in preflight_run
    assert '-W "error::pytest.PytestUnraisableExceptionWarning"' in preflight_run
    assert "--disable-warnings" in preflight_run
    assert "vitest run" in preflight_run
    assert "train_evidence.py collect" in preflight_run
    uploads = [str((step.get("with") or {}).get("name") or "") for step in _steps(preflight) if str(step.get("uses") or "").startswith("actions/upload-artifact@")]
    assert "train-preflight-decision" in uploads
    assert "train-evidence-preflight" in uploads

    plan_step = next(step for step in _steps(preflight) if step.get("id") == "plan")
    plan_run = str(plan_step.get("run") or "")
    assert "plan_ok=false" in plan_run
    assert 'echo "plan_ok=true" >> "$GITHUB_OUTPUT"' in plan_run
    gated_steps = [step for step in _steps(preflight) if "plan.outputs." in str(step.get("if") or "")]
    assert gated_steps
    for step in gated_steps:
        condition = str(step.get("if") or "")
        assert "steps.plan.outputs.plan_ok == 'true'" in condition, f"preflight step {step.get('name')!r} is not gated on a completed plan"
    pnpm_setup = next(step for step in _steps(preflight) if str(step.get("uses") or "").startswith("pnpm/action-setup@"))
    package_manager = json.loads((REPO_ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))["packageManager"]
    assert (pnpm_setup.get("with") or {}).get("version") == package_manager.removeprefix("pnpm@")

    full_jobs = [job_id for job_id in jobs if job_id not in ("preflight", "summary")]
    for job_id in full_jobs:
        condition = str((jobs[job_id] or {}).get("if") or "")
        assert "inputs.test_selection == ''" in condition, f"merge-validate.yml/{job_id} is not skipped in preflight mode"
    assert "preflight" in str((jobs["summary"] or {}).get("needs") or "")


def test_preflight_cli_writes_plan_and_decision_github_outputs(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.json"
    plan_out = tmp_path / "plan-out.txt"
    plan_code = triage.main(
        [
            "--mode",
            "preflight-plan",
            "--selection",
            "backend/tests/unit/test_a.py",
            "--out",
            str(plan_file),
            "--github-output",
            str(plan_out),
        ]
    )
    assert plan_code == 0
    plan_text = plan_out.read_text(encoding="utf-8")
    assert "backend_count=1" in plan_text
    assert "frontend_count=0" in plan_text

    evidence = tmp_path / "evidence"
    _write_evidence(evidence, "preflight-backend", [_test_entry("backend/tests/unit/test_a.py", "failed")])
    decision_file = tmp_path / "decision.json"
    decision_out = tmp_path / "decision-out.txt"
    decide_code = triage.main(
        [
            "--mode",
            "preflight-decide",
            "--plan",
            str(plan_file),
            "--evidence-dir",
            str(evidence),
            "--backend-exit-code",
            "1",
            "--frontend-exit-code",
            "",
            "--out",
            str(decision_file),
            "--github-output",
            str(decision_out),
        ]
    )
    assert decide_code == 0
    decision_text = decision_out.read_text(encoding="utf-8")
    assert "outcome=failed" in decision_text
    assert "reliable=true" in decision_text
    assert "fast_fail=true" in decision_text
    assert "failing_files=backend/tests/unit/test_a.py" in decision_text


def test_preflight_github_output_rejects_paths_outside_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    isolated_tmp = (tmp_path / "isolated_tmp").resolve()
    isolated_tmp.mkdir()
    monkeypatch.setattr(triage.tempfile, "gettempdir", lambda: str(isolated_tmp))
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    escape = tmp_path / "escape_plan_out.txt"

    with pytest.raises(SystemExit, match="refusing path"):
        triage.main(["--mode", "preflight-plan", "--github-output", str(escape)])
    assert not escape.exists()


def test_preflight_github_output_accepts_runner_temp(monkeypatch, tmp_path: Path) -> None:
    isolated_tmp = (tmp_path / "isolated_tmp").resolve()
    isolated_tmp.mkdir()
    monkeypatch.setattr(triage.tempfile, "gettempdir", lambda: str(isolated_tmp))
    runner_temp = (tmp_path / "runner_temp").resolve()
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    output_file = runner_temp / "plan-out.txt"

    code = triage.main(
        [
            "--mode",
            "preflight-plan",
            "--selection",
            "backend/tests/unit/test_a.py",
            "--github-output",
            str(output_file),
        ]
    )

    assert code == 0
    assert "backend_count=1" in output_file.read_text(encoding="utf-8")


def test_failure_and_preflight_record_clis_render_durable_comments(capsys: pytest.CaptureFixture[str]) -> None:
    failure_code = te.main(
        [
            "failure-record",
            "--inputs-fingerprint",
            "a" * 64,
            "--train-fingerprint",
            "b" * 64,
            "--epoch",
            "100",
            "--files",
            "tests/unit/test_a.py",
            "--jobs",
            "backend-unit",
        ]
    )
    assert failure_code == 0
    failure_out = capsys.readouterr().out
    assert "<!-- merge-train-failure-fingerprint:" in failure_out
    assert "<!-- merge-train-failing-files:" in failure_out
    assert "backend/tests/unit/test_a.py" in failure_out
    assert ":backend-unit -->" in failure_out

    preflight_code = te.main(
        [
            "preflight-record",
            "--inputs-fingerprint",
            "a" * 64,
            "--outcome",
            "failed",
            "--epoch",
            "200",
            "--reason",
            "still failing",
            "--files",
            "backend/tests/unit/test_a.py",
        ]
    )
    assert preflight_code == 0
    preflight_out = capsys.readouterr().out
    assert "<!-- merge-train-preflight:" in preflight_out
    assert "Outcome: failed" in preflight_out


def test_workflow_preflight_decision_artifact_matches_merge_queue_download() -> None:
    validate_steps = _steps(_job("merge-validate.yml", "preflight"))
    upload = next(step for step in validate_steps if str(step.get("uses") or "").startswith("actions/upload-artifact@") and (step.get("with") or {}).get("name") == "train-preflight-decision")
    upload_path = str((upload.get("with") or {}).get("path") or "")
    uploaded_name = Path(upload_path).name
    assert uploaded_name
    decide = next(step for step in validate_steps if step.get("id") == "decide")
    assert f'--out "${{RUNNER_TEMP}}/preflight/{uploaded_name}"' in str(decide.get("run") or "")

    queue_steps = _steps(_job("merge-queue.yml", "merge"))
    download = next(step for step in queue_steps if str(step.get("name") or "").startswith("Download preflight decision"))
    download_run = str(download.get("run") or "")
    assert f"/tmp/train-preflight-decision/{uploaded_name}" in download_run
    assert f"/tmp/train-preflight-decision/train-preflight-decision/{uploaded_name}" in download_run


def test_workflow_validate_preflight_outputs_are_wired() -> None:
    validate_workflow = _workflow("merge-validate.yml")
    on_block = validate_workflow.get("on") or validate_workflow.get(True) or {}
    call_outputs = (on_block.get("workflow_call") or {}).get("outputs") or {}
    assert call_outputs["preflight_fast_fail"]["value"] == "${{ jobs.preflight.outputs.fast_fail }}"
    assert call_outputs["preflight_outcome"]["value"] == "${{ jobs.preflight.outputs.outcome }}"
    job_outputs = (validate_workflow["jobs"]["preflight"] or {}).get("outputs") or {}
    assert job_outputs["fast_fail"] == "${{ steps.decide.outputs.fast_fail }}"
    queue_validate = _workflow("merge-queue.yml")["jobs"]["validate"]
    assert (queue_validate.get("with") or {}).get("test_selection") == ""


def test_workflow_triage_records_a_reliable_preflight_failure_and_fails_the_run() -> None:
    queue = _workflow("merge-queue.yml")
    merge = queue["jobs"]["merge"]
    steps = _steps(merge)
    triage = next(step for step in steps if step.get("name") == "Triage build/validation failure")
    condition = str(triage.get("if") or "")
    assert "needs.preflight.outputs.preflight_fast_fail == 'true'" in condition
    env = triage.get("env") or {}
    assert "PREFLIGHT_FAST_FAIL" in env
    assert env.get("PREFLIGHT_FAST_FAIL") == "${{ needs.preflight.outputs.preflight_fast_fail }}"
    run = str(triage.get("run") or "")
    assert "--preflight-decision /tmp/train_preflight_decision.json" in run
    assert "train_evidence.py failure-record" in run
    assert 'if [ "$BLOCKED" != "true" ] && [ -n "$FAIL_FILES" ] && { { [ "$FAILURE_RELIABLE" = "true" ] && [ "${VALIDATE_RESULT:-}" = "failure" ]; } || [ "$PREFLIGHT_FAST_FAIL" = "true" ]; }; then' in run
    assert "PREFLIGHT_FAST_FAIL" in run
    assert "exit 1" in run
    # The failure record is still written from the triage helper's reliable decision.
    assert '--files "$FAIL_SELECTION"' in run
    assert '--jobs "$FAIL_ORIGIN_JOBS"' in run

    record_step = next(step for step in steps if step.get("name") == "Record the targeted preflight outcome")
    record_env = record_step.get("env") or {}
    assert record_env.get("PREFLIGHT_OUTCOME") == "${{ needs.preflight.outputs.preflight_outcome }}"
    assert "train_evidence.py preflight-record" in str(record_step.get("run") or "")
