"""Unit tests for the bounded batch repair eligibility and patch-only contract (FAR-3474)."""

from __future__ import annotations

import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest


def _load() -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / "batch_repair.py"
        if script_path.exists():
            break
    else:
        raise RuntimeError("Could not find .github/scripts/batch_repair.py")
    loader = SourceFileLoader("batch_repair", str(script_path))
    module = module_from_spec(spec_from_loader("batch_repair", loader))
    loader.exec_module(module)
    return module


batch_repair = _load()
te = batch_repair.te

BASE_SHA = "a" * 40
CANDIDATE_SHA = "b" * 40
COMPOSITION = "c" * 64
TRAIN_FP = "d" * 64
EPOCH = 1_760_000_000
FAILING_FILE = "backend/tests/unit/test_example.py"


def _comments(*, known: bool = True, repair_fp: str = "") -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    if known:
        comments.append({"body": te.format_marker(COMPOSITION, TRAIN_FP, EPOCH), "created_at": None, "user": "github-actions[bot]"})
    if repair_fp:
        comments.append({"body": batch_repair.format_repair_marker(repair_fp, CANDIDATE_SHA, EPOCH), "created_at": None, "user": "github-actions[bot]"})
    return comments


def _triage(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "conclusive": True,
        "reliable": True,
        "reason": "every failing file is touched by an admitted PR",
        "failed_jobs": ["backend-unit"],
        "failing_files": [FAILING_FILE],
        "implicated": [101],
        "notify": [101],
    }
    value.update(overrides)
    return value


def _evidence(side: str, *, failed: bool, head: str | None = None) -> dict[str, Any]:
    tests = [{"file": FAILING_FILE, "seconds": 0.1, "outcome": "failed" if failed else "passed"}]
    return {
        "schema_version": 1,
        "shard": f"diagnose-{side}",
        "suite": "mixed",
        "parse_errors": [],
        "tests": tests,
        "subset": {
            "side": side,
            "head_sha": head if head is not None else (BASE_SHA if side == "base" else CANDIDATE_SHA),
            "files": [FAILING_FILE],
            "composition_fingerprint": COMPOSITION,
            "repair_context": {
                "batch_id": "batch-1",
                "batch_prs": "101",
                "branch_ref": "merge-train-batch-1",
                "base_sha": BASE_SHA,
                "candidate_sha": CANDIDATE_SHA,
                "composition_fingerprint": COMPOSITION,
                "validation_result": "failure",
                "revalidation_blocked": False,
                "source_run_url": "https://example.test/run/1",
                "triage": _triage(),
            },
        },
    }


def _batch_state(**overrides: Any) -> dict[str, Any]:
    batch: dict[str, Any] = {
        "batch_id": "batch-1",
        "status": "active",
        "base_sha": BASE_SHA,
        "batch_head": CANDIDATE_SHA,
        "repair_commit": None,
        "sources": [{"number": 101, "head_sha": "e" * 40, "squash_commit": "f" * 40, "state": "validating"}],
        "validation_attempts": [],
        "approval": None,
        "landing_commit": None,
        "reason": "",
    }
    batch.update(overrides)
    return {"schema_version": 1, "revision": 1, "batches": {"batch-1": batch}, "artefacts": {}}


def _decide(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "triage": _triage(),
        "validation_result": "failure",
        "base_evidence": _evidence("base", failed=False),
        "candidate_evidence": _evidence("candidate", failed=True),
        "expected_base_sha": BASE_SHA,
        "expected_candidate_sha": CANDIDATE_SHA,
        "composition_fingerprint": COMPOSITION,
        "batch_state": _batch_state(),
        "batch_id": "batch-1",
        "comments": _comments(),
        "current_main_sha": BASE_SHA,
        "revalidation_blocked": False,
        "now_epoch": EPOCH,
    }
    kwargs.update(overrides)
    return batch_repair.decide(**kwargs)


# --- allow path and payload -------------------------------------------------


def test_candidate_only_reproducible_failure_is_allowed_with_bounded_marker() -> None:
    decision = _decide()
    assert decision["allow"] is True
    assert decision["outputMode"] == "patch-only"
    assert decision["failing_files"] == [FAILING_FILE]
    assert decision["candidate_sha"] == CANDIDATE_SHA
    assert decision["composition_fingerprint"] == COMPOSITION
    assert batch_repair.parse_repair_markers([{"body": decision["repair_marker"]}]) == [{"composition_fingerprint": COMPOSITION, "candidate_sha": CANDIDATE_SHA, "epoch": EPOCH}]
    payload = batch_repair.build_dispatch_payload(
        decision=decision,
        repository="owner/name",
        branch="merge-train-batch-1",
        batch_prs="101",
        run_url="https://example.test/run/1",
    )
    assert payload["taskKind"] == "batch-repair"
    assert payload["outputMode"] == "patch-only"
    assert payload["branchName"] == "merge-train-batch-1"
    assert payload["candidateSha"] == CANDIDATE_SHA
    assert payload["baseSha"] == BASE_SHA
    assert payload["failureFiles"] == FAILING_FILE
    assert "backend-unit" in payload["failureDescription"]
    assert "push" in payload["forbiddenActions"]
    assert "merge" in payload["forbiddenActions"]
    assert "weaken_gates" in payload["forbiddenActions"]


# --- infrastructure / inconclusive denials ----------------------------------


@pytest.mark.parametrize("result", ["cancelled", "timed_out", "skipped", "", "success"])
def test_non_failure_validation_result_never_dispatches(result: str) -> None:
    decision = _decide(validation_result=result)
    assert decision["allow"] is False
    assert "infrastructure or non-validation failure" in decision["reason"]


def test_revalidation_blocked_path_never_dispatches() -> None:
    decision = _decide(revalidation_blocked=True)
    assert decision["allow"] is False
    assert "revalidation skipped" in decision["reason"]


def test_infrastructure_failing_job_never_dispatches() -> None:
    decision = _decide(triage=_triage(failed_jobs=["docker-build"]))
    assert decision["allow"] is False
    assert "infrastructure failure" in decision["reason"]


def test_unreliable_infrastructure_evidence_never_dispatches() -> None:
    decision = _decide(triage=_triage(reliable=False, reason="failed job(s) without test-level evidence: docker-build"))
    assert decision["allow"] is False
    assert "inconclusive or infrastructure failure evidence" in decision["reason"]


@pytest.mark.parametrize("overrides", [{"reliable": False}, {"conclusive": False}, {"failed_jobs": []}, {"failing_files": []}])
def test_inconclusive_triage_evidence_never_dispatches(overrides: dict[str, Any]) -> None:
    decision = _decide(triage=_triage(**overrides))
    assert decision["allow"] is False
    assert "inconclusive" in decision["reason"] or "infrastructure" in decision["reason"]


def test_missing_known_failing_record_or_stale_record_denies() -> None:
    missing = _decide(comments=[])
    assert missing["allow"] is False
    assert "no recorded known-failing fingerprint" in missing["reason"]
    stale = [{"body": te.format_marker("9" * 64, TRAIN_FP, EPOCH), "created_at": None, "user": "github-action[bot]"}]
    denied = _decide(comments=stale)
    assert denied["allow"] is False
    assert "no recorded known-failing fingerprint" in denied["reason"]


def test_diagnostic_parse_errors_and_incomplete_evidence_deny() -> None:
    candidate = _evidence("candidate", failed=True)
    candidate["parse_errors"] = ["unparseable report: junit.xml"]
    decision = _decide(candidate_evidence=candidate)
    assert decision["allow"] is False
    assert "parse errors" in decision["reason"]
    missing = _decide(candidate_evidence={"subset": {"head_sha": CANDIDATE_SHA}, "tests": []})
    assert missing["allow"] is False
    assert "incomplete" in missing["reason"]


def test_diagnostic_subset_must_cover_all_failing_files() -> None:
    base = _evidence("base", failed=False)
    candidate = _evidence("candidate", failed=True)
    other = ["backend/tests/unit/test_other.py"]
    base["subset"]["files"] = other
    candidate["subset"]["files"] = list(other)
    decision = _decide(base_evidence=base, candidate_evidence=candidate)
    assert decision["allow"] is False
    assert "does not cover all failing test files" in decision["reason"]


def test_diagnostic_subset_mismatch_denies() -> None:
    base = _evidence("base", failed=False)
    base["subset"]["files"] = ["backend/tests/unit/test_other.py"]
    decision = _decide(base_evidence=base)
    assert decision["allow"] is False
    assert "subsets differ" in decision["reason"]


# --- base/main and intermittent denials -------------------------------------


def test_failure_reproducing_on_base_is_never_dispatched() -> None:
    decision = _decide(base_evidence=_evidence("base", failed=True))
    assert decision["allow"] is False
    assert "also reproduces on base/main" in decision["reason"]


def test_intermittent_unreproduced_failure_is_never_dispatched() -> None:
    candidate = _evidence("candidate", failed=True)
    candidate["tests"][0]["outcome"] = "passed"
    decision = _decide(candidate_evidence=candidate)
    assert decision["allow"] is False
    assert "intermittent or unreproduced failure" in decision["reason"]


def test_intermittent_partial_reproduction_is_never_dispatched() -> None:
    triage = _triage(failing_files=[FAILING_FILE, "backend/tests/unit/test_second.py"])
    decision = _decide(triage=triage)
    assert decision["allow"] is False
    assert "does not cover all failing test files" in decision["reason"]
    candidate = _evidence("candidate", failed=True)
    candidate["subset"]["files"] = [FAILING_FILE, "backend/tests/unit/test_second.py"]
    base = _evidence("base", failed=False)
    base["subset"]["files"] = [FAILING_FILE, "backend/tests/unit/test_second.py"]
    decision = _decide(triage=triage, base_evidence=base, candidate_evidence=candidate)
    assert decision["allow"] is False
    assert "intermittent or inconsistent failure" in decision["reason"]


# --- one repair cycle and already-repaired compositions ---------------------


def test_recorded_repair_marker_for_same_composition_denies_second_cycle() -> None:
    decision = _decide(comments=_comments(repair_fp=COMPOSITION))
    assert decision["allow"] is False
    assert "already-repaired composition" in decision["reason"]


def test_stale_repair_marker_for_other_composition_does_not_block_new_composition() -> None:
    decision = _decide(comments=_comments(repair_fp="8" * 64))
    assert decision["allow"] is True


def test_batch_with_recorded_repair_commit_is_already_repaired() -> None:
    decision = _decide(batch_state=_batch_state(repair_commit="7" * 40))
    assert decision["allow"] is False
    assert "already-repaired composition" in decision["reason"]


@pytest.mark.parametrize("status", ["parked", "landed", "aborted", "uncertain"])
def test_inactive_batch_never_dispatches_repair(status: str) -> None:
    decision = _decide(batch_state=_batch_state(status=status))
    assert decision["allow"] is False
    assert "already-repaired or inactive batch" in decision["reason"]


# --- stale hash handling ----------------------------------------------------


def test_stale_main_hash_denies() -> None:
    decision = _decide(current_main_sha="9" * 40)
    assert decision["allow"] is False
    assert "stale base hash" in decision["reason"]


def test_missing_main_hash_denies() -> None:
    decision = _decide(current_main_sha="")
    assert decision["allow"] is False
    assert "stale or unavailable main hash" in decision["reason"]


def test_stale_batch_head_denies() -> None:
    decision = _decide(batch_state=_batch_state(batch_head="6" * 40))
    assert decision["allow"] is False
    assert "stale candidate hash" in decision["reason"]


def test_stale_batch_base_denies() -> None:
    decision = _decide(batch_state=_batch_state(base_sha="6" * 40))
    assert decision["allow"] is False
    assert "stale base hash" in decision["reason"]


def test_stale_base_diagnostic_hash_denies() -> None:
    decision = _decide(base_evidence=_evidence("base", failed=False, head="6" * 40))
    assert decision["allow"] is False
    assert "stale base diagnostic hash" in decision["reason"]


def test_stale_candidate_diagnostic_hash_denies() -> None:
    decision = _decide(candidate_evidence=_evidence("candidate", failed=True, head="6" * 40))
    assert decision["allow"] is False
    assert "stale candidate diagnostic hash" in decision["reason"]


def test_stale_composition_fingerprint_denies() -> None:
    base = _evidence("base", failed=False)
    base["subset"]["composition_fingerprint"] = "5" * 64
    decision = _decide(base_evidence=base)
    assert decision["allow"] is False
    assert "stale composition fingerprint" in decision["reason"]


def test_malformed_expected_hashes_deny() -> None:
    decision = _decide(expected_base_sha="not-a-sha")
    assert decision["allow"] is False
    assert "stale or malformed evidence hash" in decision["reason"]


def test_missing_batch_state_denies() -> None:
    decision = _decide(batch_state=None)
    assert decision["allow"] is False
    assert "batch state" in decision["reason"]


def test_missing_batch_record_denies() -> None:
    decision = _decide(batch_state={"schema_version": 1, "revision": 0, "batches": {}, "artefacts": {}})
    assert decision["allow"] is False
    assert "stale batch state" in decision["reason"]


# --- forbidden-action review and dispatch gate ------------------------------


def _valid_output(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "outputMode": "patch-only",
        "patch": "diff --git a/src/x.py b/src/x.py",
        "files": ["backend/src/farna/example.py"],
        "actions": ["produce_patch", "run_tests"],
        "candidate_sha": CANDIDATE_SHA,
        "composition_fingerprint": COMPOSITION,
    }
    value.update(overrides)
    return value


def test_review_gate_accepts_patch_only_output() -> None:
    result = batch_repair.review_repair_output(
        _valid_output(),
        expected_candidate_sha=CANDIDATE_SHA,
        expected_composition_fingerprint=COMPOSITION,
    )
    assert result["accepted"] is True
    assert result["files"] == ["backend/src/farna/example.py"]


@pytest.mark.parametrize(
    "action",
    [
        "push",
        "git push",
        "commit",
        "git_commit",
        "approve",
        "approve-pr",
        "merge",
        "merge_pr",
        "force-push",
        "disable_tests",
        "skip_test",
        "delete_test",
        "weaken_gates",
        "lower_coverage_thresholds",
        "remove_intended_functionality",
        "change_queue_enforcement",
        "edit-queue-enforcement",
        "bypass_queue",
        "create_pr",
    ],
    ids=lambda action: action,
)
def test_review_gate_refuses_every_forbidden_action(action: str) -> None:
    with pytest.raises(batch_repair.RepairDecisionError, match="forbidden repair action"):
        batch_repair.review_repair_output(_valid_output(actions=[action]))


def test_review_gate_refuses_non_patch_only_output() -> None:
    with pytest.raises(batch_repair.RepairDecisionError, match="not patch-only"):
        batch_repair.review_repair_output(_valid_output(outputMode="push"))


def test_review_gate_refuses_missing_patch() -> None:
    output = _valid_output()
    output.pop("patch")
    with pytest.raises(batch_repair.RepairDecisionError, match="carries no patch"):
        batch_repair.review_repair_output(output)


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/merge-queue.yml",
        ".github/scripts/merge_train_triage.py",
        ".github/scripts/batch_state.py",
        "scripts/run_coverage_gate.py",
        ".semgrep/rule.yml",
        "../escaped.py",
    ],
)
def test_review_gate_refuses_gate_or_queue_enforcement_patch_paths(path: str) -> None:
    with pytest.raises(batch_repair.RepairDecisionError):
        batch_repair.review_repair_output(_valid_output(files=[path]))


def test_review_gate_refuses_stale_repair_output() -> None:
    with pytest.raises(batch_repair.RepairDecisionError, match="stale repair output"):
        batch_repair.review_repair_output(
            _valid_output(candidate_sha="6" * 40),
            expected_candidate_sha=CANDIDATE_SHA,
        )
    with pytest.raises(batch_repair.RepairDecisionError, match="stale repair output"):
        batch_repair.review_repair_output(
            _valid_output(composition_fingerprint="6" * 64),
            expected_composition_fingerprint=COMPOSITION,
        )


def test_dispatch_gate_refuses_denied_or_forbidden_decision() -> None:
    with pytest.raises(batch_repair.RepairDecisionError, match="refused"):
        batch_repair.build_dispatch_payload(decision={"allow": False, "reason": "denied"}, repository="o/r", branch="b", batch_prs="1", run_url="u")
    allowed = _decide()
    allowed["actions"] = ["push"]
    with pytest.raises(batch_repair.RepairDecisionError, match="forbidden repair action"):
        batch_repair.build_dispatch_payload(decision=allowed, repository="o/r", branch="b", batch_prs="1", run_url="u")


def test_dispatch_gate_refuses_wrong_output_mode_or_missing_fields() -> None:
    allowed = _decide()
    wrong_mode = dict(allowed)
    wrong_mode["outputMode"] = "commit"
    with pytest.raises(batch_repair.RepairDecisionError, match="not patch-only"):
        batch_repair.build_dispatch_payload(decision=wrong_mode, repository="o/r", branch="b", batch_prs="1", run_url="u")
    missing = dict(allowed)
    missing.pop("candidate_sha")
    with pytest.raises(batch_repair.RepairDecisionError, match="no candidate_sha"):
        batch_repair.build_dispatch_payload(decision=missing, repository="o/r", branch="b", batch_prs="1", run_url="u")


# --- CLI integration --------------------------------------------------------


def _write_fixture_files(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path / "base.json"
    candidate = tmp_path / "candidate.json"
    state = tmp_path / "state.json"
    comments = tmp_path / "comments.json"
    base_payload = _evidence("base", failed=False)
    candidate_payload = _evidence("candidate", failed=True)
    base.write_text(json.dumps(base_payload), encoding="utf-8")
    candidate.write_text(json.dumps(candidate_payload), encoding="utf-8")
    state.write_text(json.dumps(_batch_state()), encoding="utf-8")
    comments.write_text(json.dumps(_comments()), encoding="utf-8")
    return {"base": base, "candidate": candidate, "state": state, "comments": comments}


def test_cli_decide_writes_allow_decision_and_dispatch_payload(tmp_path: Path) -> None:
    files = _write_fixture_files(tmp_path)
    out = tmp_path / "decision.json"
    output = tmp_path / "github_output.txt"
    rc = batch_repair.main(
        [
            "decide",
            "--base",
            str(files["base"]),
            "--candidate",
            str(files["candidate"]),
            "--batch-state",
            str(files["state"]),
            "--comments",
            str(files["comments"]),
            "--current-main-sha",
            BASE_SHA,
            "--repository",
            "owner/name",
            "--run-url",
            "https://example.test/run/1",
            "--out",
            str(out),
            "--github-output",
            str(output),
        ]
    )
    assert rc == 0
    decision = json.loads(out.read_text(encoding="utf-8"))
    assert decision["allow"] is True
    assert decision["payload"]["taskKind"] == "batch-repair"
    assert decision["payload"]["outputMode"] == "patch-only"
    assert "allow=true" in output.read_text(encoding="utf-8")


def test_cli_decide_denies_when_main_is_stale(tmp_path: Path) -> None:
    files = _write_fixture_files(tmp_path)
    out = tmp_path / "decision.json"
    rc = batch_repair.main(
        [
            "decide",
            "--base",
            str(files["base"]),
            "--candidate",
            str(files["candidate"]),
            "--batch-state",
            str(files["state"]),
            "--comments",
            str(files["comments"]),
            "--current-main-sha",
            "9" * 40,
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    decision = json.loads(out.read_text(encoding="utf-8"))
    assert decision["allow"] is False
    assert "stale base hash" in decision["reason"]
    assert "payload" not in decision


def test_cli_decide_denies_when_diagnostic_files_are_missing(tmp_path: Path) -> None:
    out = tmp_path / "decision.json"
    rc = batch_repair.main(
        [
            "decide",
            "--base",
            str(tmp_path / "missing-base.json"),
            "--candidate",
            str(tmp_path / "missing-candidate.json"),
            "--current-main-sha",
            BASE_SHA,
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    decision = json.loads(out.read_text(encoding="utf-8"))
    assert decision["allow"] is False


def test_cli_review_accepts_valid_and_rejects_forbidden(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(_valid_output()), encoding="utf-8")
    assert batch_repair.main(["review", "--output", str(good), "--candidate-sha", CANDIDATE_SHA, "--composition-fingerprint", COMPOSITION]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_valid_output(actions=["merge"])), encoding="utf-8")
    assert batch_repair.main(["review", "--output", str(bad)]) == 1
