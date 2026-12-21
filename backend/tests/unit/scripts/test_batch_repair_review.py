"""Executable tests for independent repair review and landing evidence gate (FAR-3475).

Covers:

* no self-approval: reviewer must differ from source, repair, batch and
  publication authors;
* reviewer decisions must bind the repaired head, repair commit, pre-repair
  candidate head, composition fingerprint, every original source PR and the
  combined-diff digest;
* full validation must be green and bound to the exact repaired head (never the
  pre-repair candidate);
* missing/unreviewed/stale repair evidence blocks landing; complete evidence
  (proof + approved independent review + green repaired-head validation) passes.
"""

from __future__ import annotations

import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest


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


review = _load("batch_repair_review.py")
batch_state = _load("batch_state.py")

BASE_SHA = "a" * 40
CANDIDATE_SHA = "b" * 40
REPAIRED_HEAD = "c" * 40
COMPOSITION = "d" * 64
DIFF_DIGEST = "e" * 64
PATCH_SHA = "f" * 64
DECIDED_AT = "2026-12-19T12:30:00Z"


def _reserved_state() -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        "batch-1",
        base_sha=BASE_SHA,
        sources=[{"number": 101, "head_sha": "1" * 40}, {"number": 102, "head_sha": "2" * 40}],
    )
    batch_state.record_validation_attempt(state, "batch-1", "run-1", outcome="started", head_sha=CANDIDATE_SHA)
    return state


def _published_state(**overrides: Any) -> dict[str, Any]:
    state = _reserved_state()
    kwargs: dict[str, Any] = {
        "composition_fingerprint": COMPOSITION,
        "base_sha": BASE_SHA,
        "candidate_sha": CANDIDATE_SHA,
        "repair_commit": REPAIRED_HEAD,
        "repaired_head": REPAIRED_HEAD,
        "patch_sha256": PATCH_SHA,
        "files": ["backend/src/farna/example.py"],
        "published_by": "modulo-merge-bot",
        "applied_at": DECIDED_AT,
    }
    kwargs.update(overrides)
    batch_state.record_repair_publication(state, "batch-1", **kwargs)
    return state


def _decision(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "batch_head": REPAIRED_HEAD,
        "repair_commit": REPAIRED_HEAD,
        "composition_fingerprint": COMPOSITION,
        "candidate_sha": CANDIDATE_SHA,
        "reviewer": "farna-reviewbot",
        "decision": "approved",
        "source_prs": [101, 102],
        "combined_diff_sha256": DIFF_DIGEST,
        "decided_at": DECIDED_AT,
    }
    value.update(overrides)
    return value


def _validation(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "batch_head": REPAIRED_HEAD,
        "repair_commit": REPAIRED_HEAD,
        "composition_fingerprint": COMPOSITION,
        "head_sha": REPAIRED_HEAD,
        "run_id": "9001",
        "run_url": "https://example.test/run/9001",
        "outcome": "success",
        "failed_jobs": [],
        "completed_at": "2026-12-19T13:00:00Z",
    }
    value.update(overrides)
    return value


def _evaluate(**overrides: Any) -> dict[str, Any]:
    state = _published_state()
    batch = state["batches"]["batch-1"]
    kwargs: dict[str, Any] = {
        "reviewer_decision": _decision(),
        "batch": batch,
        "repair_proof": batch["repair_proof"],
        "source_authors": ["author-one", "author-two"],
        "repair_authors": ["modulo-merge-bot"],
        "batch_author": "github-actions[bot]",
        "expected_batch_head": REPAIRED_HEAD,
        "expected_repair_commit": REPAIRED_HEAD,
        "expected_composition_fingerprint": COMPOSITION,
        "expected_candidate_sha": CANDIDATE_SHA,
        "combined_diff_sha256": DIFF_DIGEST,
    }
    kwargs.update(overrides)
    return review.evaluate_reviewer_decision(**kwargs)


# --- reviewer independence ----------------------------------------------------


def test_independent_approved_review_passes() -> None:
    result = _evaluate()
    assert result["ok"] is True
    assert result["approved"] is True
    assert result["reviewer"] == "farna-reviewbot"
    assert not result["problems"]


@pytest.mark.parametrize(
    "forbidden_reviewer",
    ["author-one", "author-two", "modulo-merge-bot", "github-actions[bot]", "AUTHOR-ONE"],
    ids=lambda value: value,
)
def test_self_approval_by_any_involved_identity_is_refused(forbidden_reviewer: str) -> None:
    result = _evaluate(reviewer_decision=_decision(reviewer=forbidden_reviewer))
    assert result["ok"] is False
    assert result["approved"] is False
    assert any("self-approval refused" in problem for problem in result["problems"])


def test_missing_reviewer_or_author_evidence_fails_closed() -> None:
    missing_reviewer = _evaluate(reviewer_decision=_decision(reviewer=""))
    assert missing_reviewer["approved"] is False
    assert any("no reviewer identity" in problem for problem in missing_reviewer["problems"])
    missing_decision = _evaluate(reviewer_decision=None)
    assert missing_decision["ok"] is False
    assert "missing independent reviewer decision" in missing_decision["problems"]
    unknown_authors = _evaluate(source_authors=[], repair_authors=[])
    assert unknown_authors["approved"] is False
    assert any("source PR authors are unknown" in problem for problem in unknown_authors["problems"])
    assert any("repair commit authors are unknown" in problem for problem in unknown_authors["problems"])


def test_rejected_reviewer_decision_is_not_approved() -> None:
    result = _evaluate(reviewer_decision=_decision(decision="rejected"))
    assert result["ok"] is False
    assert result["approved"] is False
    assert any("not approved" in problem for problem in result["problems"])
    bad = _evaluate(reviewer_decision=_decision(decision="maybe"))
    assert bad["approved"] is False
    assert any("unrecognised reviewer decision" in problem for problem in bad["problems"])


# --- stale / unbound reviewer decisions --------------------------------------


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"batch_head": CANDIDATE_SHA}, "exact repaired batch head"),
        ({"repair_commit": CANDIDATE_SHA}, "recorded repair commit"),
        ({"composition_fingerprint": "9" * 64}, "composition_fingerprint"),
        ({"candidate_sha": "9" * 40}, "candidate_sha"),
        ({"combined_diff_sha256": "9" * 64}, "combined_diff_sha256"),
        ({"source_prs": [101]}, "original PR requirements"),
        ({"combined_diff_sha256": "not-a-digest"}, "valid combined_diff_sha256"),
    ],
    ids=["head", "repair_commit", "composition", "candidate", "diff", "source_prs", "diff_malformed"],
)
def test_stale_or_incomplete_reviewer_decision_is_refused(overrides: dict[str, Any], needle: str) -> None:
    result = _evaluate(reviewer_decision=_decision(**overrides))
    assert result["ok"] is False
    assert result["approved"] is False
    assert any(needle in problem for problem in result["problems"])


def test_evaluator_accepts_alternate_decision_aliases() -> None:
    alternate = {
        "repaired_head": REPAIRED_HEAD,
        "repair_commit": REPAIRED_HEAD,
        "composition_fingerprint": COMPOSITION,
        "candidate_sha": CANDIDATE_SHA,
        "reviewer_login": "farna-reviewbot",
        "verdict": "APPROVED",
        "requirements": ["#101", "#102"],
        "combined_diff_digest": DIFF_DIGEST,
    }
    result = _evaluate(reviewer_decision=alternate)
    assert result["ok"] is True
    assert result["approved"] is True


# --- proof, decision and validation evidence gate ----------------------------


def _complete_state() -> dict[str, Any]:
    state = _published_state()
    batch_state.record_reviewer_decision(
        state,
        "batch-1",
        batch_head=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        candidate_sha=CANDIDATE_SHA,
        reviewer="farna-reviewbot",
        decision="approved",
        source_prs=[101, 102],
        combined_diff_sha256=DIFF_DIGEST,
        decided_at=DECIDED_AT,
    )
    batch_state.record_repair_validation(
        state,
        "batch-1",
        head_sha=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        run_id="9001",
        run_url="https://example.test/run/9001",
        outcome="success",
        failed_jobs=[],
        completed_at="2026-12-19T13:00:00Z",
    )
    return state


def test_missing_repair_evidence_blocks_landing_and_complete_evidence_proceeds() -> None:
    repaired_only = _published_state()["batches"]["batch-1"]
    problems = review.repair_evidence_problems(repaired_only)
    assert any("missing independent reviewer decision" in problem for problem in problems)
    assert any("missing full validation run" in problem for problem in problems)
    complete = _complete_state()["batches"]["batch-1"]
    complete_batch_problems = review.repair_evidence_problems(
        complete,
        source_authors=["author-one", "author-two"],
        repair_authors=["modulo-merge-bot"],
        batch_author="github-actions[bot]",
        combined_diff_sha256=DIFF_DIGEST,
    )
    assert not complete_batch_problems
    assert not review.repair_landing_problems(complete)
    assert not review.verify_repair_evidence(complete)


def test_missing_repair_proof_blocks_even_with_decision_and_validation() -> None:
    state = _complete_state()
    batch = state["batches"]["batch-1"]
    stripped = dict(batch)
    stripped["repair_proof"] = None
    problems = review.repair_evidence_problems(stripped)
    assert any("missing repair proof" in problem for problem in problems)


def test_no_repair_batch_is_not_gated_but_orphan_evidence_is_refused() -> None:
    state = _reserved_state()
    batch = state["batches"]["batch-1"]
    assert not review.repair_evidence_problems(batch)
    batch["repair_proof"] = {"anything": True}
    problems = review.repair_evidence_problems(batch)
    assert any("no recorded repair commit" in problem for problem in problems)


def test_rejected_reviewer_decision_blocks_landing() -> None:
    state = _complete_state()
    batch = state["batches"]["batch-1"]
    batch["reviewer_decision"]["decision"] = "rejected"
    problems = review.repair_evidence_problems(batch)
    assert any("not approved" in problem for problem in problems)


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"head_sha": CANDIDATE_SHA, "batch_head": CANDIDATE_SHA}, "exact repaired head"),
        ({"repair_commit": CANDIDATE_SHA}, "repair commit"),
        ({"composition_fingerprint": "9" * 64}, "composition_fingerprint"),
        ({"outcome": "failure", "failed_jobs": ["backend-unit"]}, "not successful"),
        ({"outcome": "success", "failed_jobs": ["frontend"]}, "not fully green"),
        ({"run_id": ""}, "run id"),
        ({"run_url": ""}, "run url"),
    ],
    ids=["old_head", "repair_commit", "composition", "failed", "failed_jobs", "run_id", "run_url"],
)
def test_validation_must_be_full_green_on_exact_repaired_head(overrides: dict[str, Any], needle: str) -> None:
    state = _published_state()
    batch = state["batches"]["batch-1"]
    batch["repair_validation"] = _validation(**overrides)
    problems = review.repair_validation_problems(batch)
    assert problems
    assert any(needle in problem for problem in problems)


def test_validation_bound_to_pre_repair_candidate_head_is_refused() -> None:
    state = _published_state()
    batch = state["batches"]["batch-1"]
    batch["repair_validation"] = _validation(head_sha=CANDIDATE_SHA, batch_head=CANDIDATE_SHA)
    problems = review.repair_validation_problems(batch)
    assert any("pre-repair candidate head" in problem or "exact repaired head" in problem for problem in problems)


# --- state transition guards --------------------------------------------------


def test_state_reviewer_decision_rejects_self_approval_and_stale_bindings() -> None:
    state = _published_state()
    with pytest.raises(batch_state.BatchStateError, match="self-approval"):
        batch_state.record_reviewer_decision(
            state,
            "batch-1",
            batch_head=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            candidate_sha=CANDIDATE_SHA,
            reviewer="modulo-merge-bot",
            decision="approved",
            source_prs=[101, 102],
            combined_diff_sha256=DIFF_DIGEST,
            decided_at=DECIDED_AT,
        )
    with pytest.raises(batch_state.BatchStateError, match="repaired batch head"):
        batch_state.record_reviewer_decision(
            state,
            "batch-1",
            batch_head=CANDIDATE_SHA,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            candidate_sha=CANDIDATE_SHA,
            reviewer="farna-reviewbot",
            decision="approved",
            source_prs=[101, 102],
            combined_diff_sha256=DIFF_DIGEST,
            decided_at=DECIDED_AT,
        )
    with pytest.raises(batch_state.BatchStateError, match=r"candidate_sha|composition_fingerprint"):
        batch_state.record_reviewer_decision(
            state,
            "batch-1",
            batch_head=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            candidate_sha="9" * 40,
            reviewer="farna-reviewbot",
            decision="approved",
            source_prs=[101, 102],
            combined_diff_sha256=DIFF_DIGEST,
            decided_at=DECIDED_AT,
        )
    with pytest.raises(batch_state.BatchStateError, match="every original source PR"):
        batch_state.record_reviewer_decision(
            state,
            "batch-1",
            batch_head=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            candidate_sha=CANDIDATE_SHA,
            reviewer="farna-reviewbot",
            decision="approved",
            source_prs=[101],
            combined_diff_sha256=DIFF_DIGEST,
            decided_at=DECIDED_AT,
        )


def test_state_review_and_validation_transitions_are_idempotent_and_refuse_rewrites() -> None:
    state = _complete_state()
    batch = state["batches"]["batch-1"]
    repeat_review = batch_state.record_reviewer_decision(
        state,
        "batch-1",
        batch_head=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        candidate_sha=CANDIDATE_SHA,
        reviewer="farna-reviewbot",
        decision="approved",
        source_prs=[101, 102],
        combined_diff_sha256=DIFF_DIGEST,
        decided_at=DECIDED_AT,
    )
    assert repeat_review["changed"] is False
    with pytest.raises(batch_state.BatchStateError, match="different reviewer decision"):
        batch_state.record_reviewer_decision(
            state,
            "batch-1",
            batch_head=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            candidate_sha=CANDIDATE_SHA,
            reviewer="other-reviewer",
            decision="approved",
            source_prs=[101, 102],
            combined_diff_sha256=DIFF_DIGEST,
            decided_at=DECIDED_AT,
        )
    repeat_validation = batch_state.record_repair_validation(
        state,
        "batch-1",
        head_sha=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        run_id="9001",
        run_url="https://example.test/run/9001",
        outcome="success",
        failed_jobs=[],
        completed_at="2026-12-19T13:00:00Z",
    )
    assert repeat_validation["changed"] is False
    with pytest.raises(batch_state.BatchStateError, match=r"wrong head|exact repaired head|different repair validation"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=CANDIDATE_SHA,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9002",
            run_url="https://example.test/run/9002",
            outcome="success",
            failed_jobs=[],
            completed_at="2026-12-19T13:05:00Z",
        )
    with pytest.raises(batch_state.BatchStateError, match="different repair validation"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9003",
            run_url="https://example.test/run/9003",
            outcome="success",
            failed_jobs=[],
            completed_at="2026-12-19T13:10:00Z",
        )
    assert batch["repair_commit"] == REPAIRED_HEAD


def test_state_validation_success_cannot_carry_failed_jobs() -> None:
    state = _published_state()
    with pytest.raises(batch_state.BatchStateError, match="cannot record failed jobs"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9001",
            run_url="https://example.test/run/9001",
            outcome="success",
            failed_jobs=["backend-unit"],
            completed_at="2026-12-19T13:00:00Z",
        )


def test_failed_repair_validation_is_replaced_by_green_revalidation_of_the_same_head() -> None:
    state = _published_state()
    failure = batch_state.record_repair_validation(
        state,
        "batch-1",
        head_sha=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        run_id="9001",
        run_url="https://example.test/run/9001",
        outcome="failure",
        failed_jobs=["backend-unit"],
        completed_at="2026-12-19T13:00:00Z",
    )
    assert failure["changed"] is True
    failed_batch = state["batches"]["batch-1"]
    assert failed_batch["repair_validation"]["outcome"] == "failure"
    assert review.repair_validation_problems(failed_batch)
    with pytest.raises(batch_state.BatchStateError, match="exact repaired head"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=CANDIDATE_SHA,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9002",
            run_url="https://example.test/run/9002",
            outcome="success",
            failed_jobs=[],
            completed_at="2026-12-19T13:05:00Z",
        )
    with pytest.raises(batch_state.BatchStateError, match="composition_fingerprint"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint="9" * 64,
            run_id="9003",
            run_url="https://example.test/run/9003",
            outcome="success",
            failed_jobs=[],
            completed_at="2026-12-19T13:10:00Z",
        )
    with pytest.raises(batch_state.BatchStateError, match="different repair validation"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9004",
            run_url="https://example.test/run/9004",
            outcome="failure",
            failed_jobs=["frontend"],
            completed_at="2026-12-19T13:15:00Z",
        )
    green = batch_state.record_repair_validation(
        state,
        "batch-1",
        head_sha=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        run_id="9005",
        run_url="https://example.test/run/9005",
        outcome="success",
        failed_jobs=[],
        completed_at="2026-12-19T13:20:00Z",
    )
    assert green["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["repair_validation"]["run_id"] == "9005"
    assert batch["repair_validation"]["outcome"] == "success"
    assert not review.repair_validation_problems(batch)
    repeat = batch_state.record_repair_validation(
        state,
        "batch-1",
        head_sha=REPAIRED_HEAD,
        repair_commit=REPAIRED_HEAD,
        composition_fingerprint=COMPOSITION,
        run_id="9005",
        run_url="https://example.test/run/9005",
        outcome="success",
        failed_jobs=[],
        completed_at="2026-12-19T13:20:00Z",
    )
    assert repeat["changed"] is False
    with pytest.raises(batch_state.BatchStateError, match="different repair validation"):
        batch_state.record_repair_validation(
            state,
            "batch-1",
            head_sha=REPAIRED_HEAD,
            repair_commit=REPAIRED_HEAD,
            composition_fingerprint=COMPOSITION,
            run_id="9006",
            run_url="https://example.test/run/9006",
            outcome="failure",
            failed_jobs=["backend-unit"],
            completed_at="2026-12-19T13:25:00Z",
        )


# --- landing gate CLI ---------------------------------------------------------


def _write_local_state(tmp_path: Path, state: dict[str, Any]) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    batch_state.save_manifest(state_path, state)
    batch_state.write_state_ref(ref_path, "0" * 40)
    return state_path, ref_path


def test_landing_gate_exit_codes_and_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    complete_state = _complete_state()
    state_path, ref_path = _write_local_state(tmp_path / "complete", complete_state)
    out = tmp_path / "output.txt"
    rc = review.main(
        [
            "gate",
            "--state",
            str(state_path),
            "--ref-file",
            str(ref_path),
            "--repo-root",
            str(tmp_path),
            "--batch-id",
            "batch-1",
            "--github-output",
            str(out),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["repair_required"] is True
    assert payload["repair_evidence"] == "complete"
    assert not payload["problems"]
    assert "repair_evidence=complete" in out.read_text(encoding="utf-8")

    missing_path, missing_ref = _write_local_state(tmp_path / "missing", _published_state())
    rc_missing = review.main(
        [
            "gate",
            "--state",
            str(missing_path),
            "--ref-file",
            str(missing_ref),
            "--repo-root",
            str(tmp_path),
            "--batch-id",
            "batch-1",
        ]
    )
    assert rc_missing == 1
    err = capsys.readouterr().err
    assert "blocks landing" in err
    assert "missing independent reviewer decision" in err


def test_landing_gate_reports_not_required_for_unrepaired_batch(tmp_path: Path) -> None:
    state = _reserved_state()
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    batch_state.save_manifest(state_path, state)
    batch_state.write_state_ref(ref_path, "0" * 40)
    verdict = review.landing_gate(
        batch_id="batch-1",
        state_path=state_path,
        ref_path=ref_path,
        repo_root=tmp_path,
    )
    assert verdict["repair_required"] is False
    assert verdict["repair_evidence"] == "not_required"
    assert not verdict["problems"]


def test_record_validation_and_review_helpers_validate_inputs(tmp_path: Path) -> None:
    with pytest.raises(review.RepairReviewError, match="invalid repo"):
        review.validate_repo("not a repo")
    with pytest.raises(review.RepairReviewError, match="must be a lowercase commit SHA"):
        review._sha("XYZ", "field")
    with pytest.raises(review.RepairReviewError, match="64-character"):
        review._fingerprint("short", "field")
    with pytest.raises(review.RepairReviewError, match="positive integer"):
        review.pull_author("owner/name", 0)
    state = _reserved_state()
    assert review.batch_artifact_pr_number(state, "batch-1") is None
    batch_state.register_artefact(state, 900, head_sha=CANDIDATE_SHA, batch_id="batch-1")
    assert review.batch_artifact_pr_number(state, "batch-1") == 900
    state_path, ref_path = _write_local_state(tmp_path / "extra", state)
    with pytest.raises(review.RepairReviewError, match="unknown batch"):
        review.landing_gate(
            batch_id="missing-batch",
            state_path=state_path,
            ref_path=ref_path,
            repo_root=tmp_path,
        )
