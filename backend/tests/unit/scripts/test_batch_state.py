"""Executable tests for .github/scripts/batch_state.py (FAR-3470).

Covers the durable single-writer batch manifest, source reservations, crash
recovery and the admission/eligibility exclusion integration:

* atomic reservation, idempotent re-reservation and double-admission refusal;
* reservation / landed-revision / batch-artefact exclusion predicates;
* validation attempts, per-source squash commits and landing;
* restart mid-validation (uncertain, reservations still held);
* restart after merge (reconciled landed without a second landing);
* confirmed-abort release (the only path that releases a reservation);
* landed-revision non-readmission while newer head work stays eligible;
* terminal-batch retention so MAX_BATCHES can never wedge admission;
* malformed/partial/unknown manifests and failure rollback;
* the git-backed state branch fetch/commit/lease helpers;
* admission and eligibility exclusion integration.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from collections.abc import Callable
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


batch_state = _load("batch_state.py")
admit = _load("merge_train_admit.py")
eligibility = _load("merge_train_eligibility.py")


def _sha(char: str) -> str:
    return char * 40


BASE = _sha("b")
S1 = _sha("1")
S2 = _sha("2")
S3 = _sha("3")
BATCH_HEAD = _sha("9")
REPAIR_COMMIT = _sha("8")
REPAIR_HEAD = _sha("7")
SQUASH1 = _sha("c")
SQUASH2 = _sha("d")
LANDING = _sha("e")


def _sources(*entries: tuple[int, str]) -> list[dict[str, object]]:
    return [{"number": number, "head_sha": head} for number, head in entries]


def _reserved_state(batch_id: str = "batch-1", *, entries: tuple[tuple[int, str], ...] = ((101, S1), (102, S2))) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(state, batch_id, base_sha=BASE, sources=_sources(*entries))
    return state


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.strip()


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote


def _ready_to_land() -> tuple[dict[str, Any], str]:
    state = _reserved_state()
    batch_state.record_squash_commits(state, "batch-1", {101: SQUASH1, 102: SQUASH2})
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    return state, BATCH_HEAD


# --- reservation and idempotency --------------------------------------------


def test_reserve_records_base_and_pinned_reviewed_revisions() -> None:
    state = _reserved_state()
    batch = state["batches"]["batch-1"]
    assert state["revision"] == 1
    assert batch["status"] == batch_state.BATCH_ACTIVE
    assert batch["base_sha"] == BASE
    assert [source["number"] for source in batch["sources"]] == [101, 102]
    assert [source["head_sha"] for source in batch["sources"]] == [S1, S2]
    assert all(source["state"] == batch_state.SOURCE_RESERVED for source in batch["sources"])
    assert batch["landing_commit"] is None


def test_reserve_accepts_eight_sources_and_rejects_nine_at_the_limit() -> None:
    state = batch_state.initial_manifest()
    eight = [(200 + index, _sha("a")) for index in range(8)]
    # Give every source a distinct valid SHA.
    sources = [{"number": 200 + index, "head_sha": f"{index:040x}"} for index in range(8)]
    result = batch_state.reserve_sources(state, "batch-8", base_sha=BASE, sources=sources)
    assert result["reserved_count"] == 8
    nine = [{"number": 300 + index, "head_sha": f"{index + 16:040x}"} for index in range(9)]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.reserve_sources(state, "batch-9", base_sha=BASE, sources=nine)
    assert "batch-9" not in state["batches"]
    assert len(eight) == 8


def test_repeating_reservation_for_same_batch_is_idempotent() -> None:
    state = _reserved_state()
    revision = state["revision"]
    result = batch_state.reserve_sources(state, "batch-1", base_sha=BASE, sources=_sources((101, S1), (102, S2)))
    assert result["changed"] is False
    assert state["revision"] == revision


def test_reservation_for_same_batch_with_different_composition_refused() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-1", base_sha=BASE, sources=_sources((101, S3)))
    assert state["batches"]["batch-1"]["sources"][0]["head_sha"] == S1


def test_double_admission_of_reserved_pr_is_refused_across_batches() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((101, S1)))
    assert "batch-2" not in state["batches"]

    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-3", base_sha=BASE, sources=_sources((999, S1)))
    assert "batch-3" not in state["batches"]


def test_released_revision_can_be_rereserved_after_confirmed_abort() -> None:
    state = _reserved_state()
    batch_state.abort_batch(state, "batch-1", confirmed=True, reason="validation failed")
    assert batch_state.exclusion_reason(state, number=101, head_sha=S1) is None
    assert batch_state.exclusion_reason(state, number=102, head_sha=S2) is None
    result = batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((101, S1), (102, S2)))
    assert result["changed"] is True
    assert state["batches"]["batch-2"]["status"] == batch_state.BATCH_ACTIVE
    assert "reserved" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))


def test_terminal_batch_retention_crosses_max_batches_without_wedging() -> None:
    state = batch_state.initial_manifest()
    total = batch_state.MAX_BATCHES + 8
    for index in range(total):
        batch_id = f"merge-train-{index}"
        head = f"{index + 1:040x}"
        batch_state.reserve_sources(state, batch_id, base_sha=BASE, sources=[{"number": 1000 + index, "head_sha": head}])
        batch_state.abort_batch(state, batch_id, confirmed=True, reason="validation failed")
    assert len(state["batches"]) == batch_state.MAX_RETAINED_TERMINAL_BATCHES
    assert len(state["batches"]) <= batch_state.MAX_BATCHES
    assert f"merge-train-{total - 1}" in state["batches"]
    assert "merge-train-0" not in state["batches"]
    batch_state.validate_manifest(state)


def test_terminal_pruning_drops_aborted_before_landed_and_keeps_newest(monkeypatch) -> None:
    monkeypatch.setattr(batch_state, "MAX_RETAINED_TERMINAL_BATCHES", 2)
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(state, "batch-a", base_sha=BASE, sources=_sources((101, S1)))
    batch_state.record_validation_attempt(state, "batch-a", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_landing(state, "batch-a", landing_commit=LANDING, approver="merge-queue")
    batch_state.reserve_sources(state, "batch-b", base_sha=BASE, sources=_sources((102, S2)))
    batch_state.abort_batch(state, "batch-b", confirmed=True, reason="validation failed")
    batch_state.reserve_sources(state, "batch-c", base_sha=BASE, sources=_sources((103, S3), (104, _sha("4"))))
    batch_state.record_validation_attempt(state, "batch-c", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=REPAIR_HEAD)
    batch_state.record_partial_landing(state, "batch-c", landing_commit=REPAIR_HEAD, merged_prs=[103], approver="merge-queue")
    assert set(state["batches"]) == {"batch-a", "batch-c"}
    assert "already landed" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert "already landed" in str(batch_state.exclusion_reason(state, number=103, head_sha=S3))
    assert batch_state.exclusion_reason(state, number=104, head_sha=_sha("4")) is None


def test_transition_failure_leaves_state_unchanged() -> None:
    state = _reserved_state()
    before = json.dumps(state, sort_keys=True)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((101, S1)))
    assert json.dumps(state, sort_keys=True) == before


# --- exclusion predicates ----------------------------------------------------


def test_reserved_pr_and_revision_are_excluded() -> None:
    state = _reserved_state()
    assert "reserved" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert "reserved" in str(batch_state.exclusion_reason(state, number=999, head_sha=S1))
    assert batch_state.exclusion_reason(state, number=555, head_sha=_sha("5")) is None


def test_batch_artefact_branch_and_label_are_excluded() -> None:
    state = _reserved_state()
    assert "batch-artefact" in str(batch_state.exclusion_reason(state, number=777, head_sha=_sha("6"), head_ref="merge-train-999"))
    assert "batch-artefact" in str(batch_state.exclusion_reason(state, number=778, head_sha=_sha("6"), labels={batch_state.BATCH_ARTEFACT_LABEL}))
    assert batch_state.exclusion_reason(state, number=779, head_sha=_sha("7"), head_ref="feature", labels=set()) is None
    batch_state.register_artefact(state, 4242, head_sha=_sha("4"), batch_id="batch-1")
    assert "batch-artefact" in str(batch_state.exclusion_reason(state, number=4242))
    assert "batch-artefact" in str(batch_state.exclusion_reason(state, number=777, head_sha=_sha("4")))
    batch_state.abandon_artefact(state, 4242, reason="batch abandoned its artefact")
    assert "abandoned" in str(batch_state.exclusion_reason(state, number=4242))


def test_landed_revision_is_never_readmitted_but_newer_head_is_new_work() -> None:
    state, _ = _ready_to_land()
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    assert "already landed" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    # A different revision on the same closure/source branch is NOT excluded as landed.
    newer = _sha("f")
    assert batch_state.exclusion_reason(state, number=101, head_sha=newer) is None
    # Re-reserving the landed revision is refused even under a fresh PR number.
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((555, S1)))
    # Newer work on the same source PR may be reserved as a fresh batch with its own pin.
    result = batch_state.reserve_sources(state, "batch-3", base_sha=BASE, sources=_sources((101, newer)))
    assert result["changed"] is True
    assert state["batches"]["batch-3"]["sources"][0]["head_sha"] == newer


# --- validation attempts, repair, approval, landing -------------------------


def test_validation_attempt_is_idempotent_and_transitions_sources_validating() -> None:
    state = _reserved_state()
    first = batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    assert first["changed"] is True
    assert state["batches"]["batch-1"]["batch_head"] == BATCH_HEAD
    assert all(source["state"] == batch_state.SOURCE_VALIDATING for source in state["batches"]["batch-1"]["sources"])
    revision = state["revision"]
    repeat = batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    assert repeat["changed"] is False
    assert state["revision"] == revision
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=_sha("6"))


def test_validation_attempt_head_mismatch_refused() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_validation_attempt(state, "batch-1", "attempt-2", outcome=batch_state.ATTEMPT_STARTED, head_sha=_sha("6"))


def test_squash_commits_are_recorded_per_source_and_idempotent() -> None:
    state = _reserved_state()
    result = batch_state.record_squash_commits(state, "batch-1", {101: SQUASH1, 102: SQUASH2})
    assert result["recorded"] == 2
    sources = {source["number"]: source for source in state["batches"]["batch-1"]["sources"]}
    assert sources[101]["squash_commit"] == SQUASH1
    assert sources[102]["squash_commit"] == SQUASH2
    assert batch_state.record_squash_commits(state, "batch-1", {101: SQUASH1})["changed"] is False
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_squash_commits(state, "batch-1", {101: _sha("7")})
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_squash_commits(state, "batch-1", {999: SQUASH1})


def test_repair_is_single_cycle_and_clears_stale_approval() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    repair = batch_state.record_repair(state, "batch-1", repair_commit=REPAIR_COMMIT, batch_head=REPAIR_HEAD)
    assert repair["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["repair_commit"] == REPAIR_COMMIT
    assert batch["batch_head"] == REPAIR_HEAD
    assert batch["approval"] is None
    assert all(source["state"] == batch_state.SOURCE_REPAIRED for source in batch["sources"])
    repeat = batch_state.record_repair(state, "batch-1", repair_commit=REPAIR_COMMIT, batch_head=REPAIR_HEAD)
    assert repeat["changed"] is False
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_repair(state, "batch-1", repair_commit=_sha("6"), batch_head=_sha("5"))


def test_repair_rejects_unchanged_head_and_requires_prior_head() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_repair(state, "batch-1", repair_commit=REPAIR_COMMIT, batch_head=REPAIR_HEAD)
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_repair(state, "batch-1", repair_commit=REPAIR_COMMIT, batch_head=BATCH_HEAD)


def test_approval_must_bind_exact_batch_head_and_is_idempotent() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    first = batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    assert first["changed"] is True
    repeat = batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    assert repeat["changed"] is False
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="other")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_approval(state, "batch-1", batch_head=_sha("6"), approver="farna-reviewbot")


def test_landing_records_commit_and_idempotently_marks_sources_landed() -> None:
    state, _ = _ready_to_land()
    result = batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="farna-reviewbot")
    assert result["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_LANDED
    assert batch["landing_commit"] == LANDING
    assert batch["approval"] == {"batch_head": BATCH_HEAD, "approver": "farna-reviewbot"}
    assert all(source["state"] == batch_state.SOURCE_LANDED for source in batch["sources"])
    revision = state["revision"]
    repeat = batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="farna-reviewbot")
    assert repeat["changed"] is False
    assert state["revision"] == revision
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING + "0", approver="farna-reviewbot")


def test_landing_requires_approval_or_approver() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="")
    result = batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    assert result["changed"] is True
    assert state["batches"]["batch-1"]["approval"]["approver"] == "merge-queue"


# --- durable delivery manifest (FAR-3473) -----------------------------------


def _landed_for_delivery() -> tuple[dict[str, Any], dict[str, Any]]:
    state = _reserved_state()
    batch_state.record_squash_commits(state, "batch-1", {101: SQUASH1, 102: SQUASH2})
    batch_state.record_validation_attempt(state, "batch-1", "run-7-attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING)
    delivery = {
        "batch_pr_number": 900,
        "source_prs": [
            {
                "number": 101,
                "reviewed_commit": S1,
                "squash_commit": SQUASH1,
                "delivered_revision": S1,
                "status": batch_state.DELIVERY_DELIVERED,
            },
            {
                "number": 102,
                "reviewed_commit": S2,
                "squash_commit": SQUASH2,
                "delivered_revision": S2,
                "status": batch_state.DELIVERY_NEWER_WORK_PRESERVED,
            },
        ],
        "reviewed_commits": [S1, S2],
        "squash_commits": [SQUASH1, SQUASH2],
        "validation_run": "run-7-attempt-1",
        "landing_commit": LANDING,
        "reconciled_at": "2026-12-19T12:30:00Z",
        "changelog_labels": ["changelog: feature", "changelog: fix"],
        "github_issue_references": [55, 56],
        "linear_ticket_ids": ["FAR-123", "FAR-456"],
    }
    return state, delivery


def test_record_delivery_requires_a_landed_batch_and_matching_pins() -> None:
    state = _reserved_state()
    _landed_state, delivery = _landed_for_delivery()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_delivery(state, "batch-1", delivery)
    state, _delivery = _landed_for_delivery()
    wrong = json.loads(json.dumps(delivery))
    wrong["landing_commit"] = REPAIR_HEAD
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, "batch-1", wrong)
    wrong_reviewed = json.loads(json.dumps(delivery))
    wrong_reviewed["reviewed_commits"] = [S2, S1]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, "batch-1", wrong_reviewed)
    wrong_source = json.loads(json.dumps(delivery))
    wrong_source["source_prs"][0]["delivered_revision"] = S3
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, "batch-1", wrong_source)


def test_record_delivery_is_idempotent_and_roundtrips_durably() -> None:
    state, delivery = _landed_for_delivery()
    result = batch_state.record_delivery(state, "batch-1", delivery)
    assert result["changed"] is True
    assert result["recorded"] is True
    stored = state["batches"]["batch-1"]["delivery"]
    assert stored["source_prs"][0]["status"] == batch_state.DELIVERY_DELIVERED
    assert stored["source_prs"][1]["status"] == batch_state.DELIVERY_NEWER_WORK_PRESERVED
    assert stored["landing_commit"] == LANDING
    revision = state["revision"]
    repeat = batch_state.record_delivery(state, "batch-1", {**delivery, "reconciled_at": "2026-12-19T13:00:00Z"})
    assert repeat["changed"] is False
    assert state["revision"] == revision
    assert state["batches"]["batch-1"]["delivery"]["reconciled_at"] == "2026-12-19T12:30:00Z"
    serialized = batch_state.serialize_manifest(state)
    roundtripped = batch_state.parse_manifest_text(serialized.decode("utf-8"))
    assert roundtripped["batches"]["batch-1"]["delivery"] == stored


def test_record_delivery_deferral_is_idempotent_and_roundtrips() -> None:
    state, _delivery = _landed_for_delivery()
    reason = "legacy_unreconcilable: no batch PR metadata"
    result = batch_state.record_delivery_deferral(
        state,
        "batch-1",
        status=batch_state.LEGACY_UNRECONCILABLE,
        reason=reason,
        recorded_at="2026-12-20T00:00:00Z",
    )
    assert result["changed"] is True
    assert result["recorded"] is True
    stored = state["batches"]["batch-1"]["delivery_deferral"]
    assert stored["status"] == batch_state.LEGACY_UNRECONCILABLE
    assert stored["reason"] == reason
    roundtripped = batch_state.parse_manifest_text(batch_state.serialize_manifest(state).decode("utf-8"))
    assert roundtripped["batches"]["batch-1"]["delivery_deferral"] == stored
    revision = state["revision"]
    repeat = batch_state.record_delivery_deferral(
        state,
        "batch-1",
        status=batch_state.LEGACY_UNRECONCILABLE,
        reason=reason,
        recorded_at="2026-12-20T01:00:00Z",
    )
    assert repeat["changed"] is False
    assert state["revision"] == revision
    assert state["batches"]["batch-1"]["delivery_deferral"]["recorded_at"] == "2026-12-20T00:00:00Z"
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_delivery_deferral(
            state,
            "batch-1",
            status=batch_state.LEGACY_UNRECONCILABLE,
            reason="a different reason",
            recorded_at="2026-12-20T00:00:00Z",
        )


def test_record_delivery_deferral_requires_landed_batch_and_rejects_conflicts() -> None:
    unlanded = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_delivery_deferral(
            unlanded,
            "batch-1",
            status=batch_state.LEGACY_UNRECONCILABLE,
            reason="legacy",
            recorded_at="2026-12-20T00:00:00Z",
        )
    landed, delivery = _landed_for_delivery()
    batch_state.record_delivery(landed, "batch-1", delivery)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_delivery_deferral(
            landed,
            "batch-1",
            status=batch_state.LEGACY_UNRECONCILABLE,
            reason="legacy",
            recorded_at="2026-12-20T00:00:00Z",
        )
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery_deferral(
            _landed_for_delivery()[0],
            "batch-1",
            status="other",
            reason="legacy",
            recorded_at="2026-12-20T00:00:00Z",
        )


def test_malformed_delivery_deferral_and_delivery_conflicts_fail_closed() -> None:
    state, delivery = _landed_for_delivery()
    state["batches"]["batch-1"]["delivery"] = delivery
    state["batches"]["batch-1"]["delivery_deferral"] = {
        "status": batch_state.LEGACY_UNRECONCILABLE,
        "reason": "legacy",
        "recorded_at": "2026-12-20T00:00:00Z",
    }
    with pytest.raises(batch_state.ManifestInvalidError, match="both a delivery manifest and a delivery deferral"):
        batch_state.validate_manifest(state)

    invalid_status = _landed_for_delivery()[0]
    invalid_status["batches"]["batch-1"]["delivery_deferral"] = {
        "status": "bad",
        "reason": "legacy",
        "recorded_at": "2026-12-20T00:00:00Z",
    }
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(invalid_status)

    missing_key = _landed_for_delivery()[0]
    missing_key["batches"]["batch-1"]["delivery_deferral"] = {
        "status": batch_state.LEGACY_UNRECONCILABLE,
        "reason": "legacy",
    }
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(missing_key)

    bad_time = _landed_for_delivery()[0]
    bad_time["batches"]["batch-1"]["delivery_deferral"] = {
        "status": batch_state.LEGACY_UNRECONCILABLE,
        "reason": "legacy",
        "recorded_at": "not-a-time",
    }
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(bad_time)

    unlanded = _reserved_state()
    unlanded["batches"]["batch-1"]["delivery_deferral"] = {
        "status": batch_state.LEGACY_UNRECONCILABLE,
        "reason": "legacy",
        "recorded_at": "2026-12-20T00:00:00Z",
    }
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(unlanded)


def test_record_delivery_refuses_to_rewrite_a_different_manifest() -> None:
    state, delivery = _landed_for_delivery()
    batch_state.record_delivery(state, "batch-1", delivery)
    changed = json.loads(json.dumps(delivery))
    changed["changelog_labels"] = ["changelog: breaking"]
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_delivery(state, "batch-1", changed)
    assert state["batches"]["batch-1"]["delivery"]["changelog_labels"] == ["changelog: feature", "changelog: fix"]


def _partially_landed_for_delivery() -> tuple[dict[str, Any], dict[str, Any]]:
    state = _reserved_state()
    batch_state.record_squash_commits(state, "batch-1", {101: SQUASH1, 102: SQUASH2})
    batch_state.record_validation_attempt(state, "batch-1", "run-7-attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_approval(state, "batch-1", batch_head=BATCH_HEAD, approver="farna-reviewbot")
    batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[101])
    delivery = {
        "batch_pr_number": 900,
        "source_prs": [
            {
                "number": 101,
                "reviewed_commit": S1,
                "squash_commit": SQUASH1,
                "delivered_revision": S1,
                "status": batch_state.DELIVERY_DELIVERED,
            }
        ],
        "reviewed_commits": [S1],
        "squash_commits": [SQUASH1],
        "validation_run": "run-7-attempt-1",
        "landing_commit": LANDING,
        "reconciled_at": "2026-12-19T12:30:00Z",
        "changelog_labels": ["changelog: feature"],
        "github_issue_references": [55],
        "linear_ticket_ids": ["FAR-123"],
    }
    return state, delivery


def test_record_delivery_for_partial_landing_records_only_landed_sources() -> None:
    state, delivery = _partially_landed_for_delivery()
    result = batch_state.record_delivery(state, "batch-1", delivery)
    assert result["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_PARTIALLY_LANDED
    stored = batch["delivery"]
    assert [entry["number"] for entry in stored["source_prs"]] == [101]
    assert stored["reviewed_commits"] == [S1]
    assert stored["squash_commits"] == [SQUASH1]
    roundtripped = batch_state.parse_manifest_text(batch_state.serialize_manifest(state).decode("utf-8"))
    assert roundtripped["batches"]["batch-1"]["delivery"] == stored
    revision = state["revision"]
    repeat = batch_state.record_delivery(state, "batch-1", {**delivery, "reconciled_at": "2026-12-19T13:00:00Z"})
    assert repeat["changed"] is False
    assert state["revision"] == revision


def test_record_delivery_for_partial_landing_rejects_released_or_empty_sources() -> None:
    state, delivery = _partially_landed_for_delivery()
    with_released = json.loads(json.dumps(delivery))
    with_released["source_prs"].append(
        {
            "number": 102,
            "reviewed_commit": S2,
            "squash_commit": SQUASH2,
            "delivered_revision": S2,
            "status": batch_state.DELIVERY_DELIVERED,
        }
    )
    with_released["reviewed_commits"] = [S1, S2]
    with_released["squash_commits"] = [SQUASH1, SQUASH2]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, "batch-1", with_released)
    only_released = json.loads(json.dumps(delivery))
    only_released["source_prs"] = [with_released["source_prs"][1]]
    only_released["reviewed_commits"] = [S2]
    only_released["squash_commits"] = [SQUASH2]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, "batch-1", only_released)
    assert state["batches"]["batch-1"].get("delivery") is None

    valid_state, valid_delivery = _partially_landed_for_delivery()
    batch_state.record_delivery(valid_state, "batch-1", valid_delivery)
    malformed = json.loads(json.dumps(valid_state))
    malformed["batches"]["batch-1"]["sources"][0]["state"] = batch_state.SOURCE_RELEASED
    malformed["batches"]["batch-1"]["delivery"]["source_prs"] = []
    malformed["batches"]["batch-1"]["delivery"]["reviewed_commits"] = []
    malformed["batches"]["batch-1"]["delivery"]["squash_commits"] = []
    with pytest.raises(batch_state.ManifestInvalidError, match="no landed sources"):
        batch_state.validate_manifest(malformed)


def _delivery_mutations() -> list[tuple[str, Callable[[dict[str, Any]], None]]]:
    def set_field(field: str, value: object) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            manifest["batches"]["batch-1"]["delivery"][field] = value

        return apply

    def source_field(field: str, value: object) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            manifest["batches"]["batch-1"]["delivery"]["source_prs"][0][field] = value

        return apply

    def drop_field(field: str) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            del manifest["batches"]["batch-1"]["delivery"][field]

        return apply

    def duplicate_linear(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["delivery"]["linear_ticket_ids"] = ["FAR-1", "FAR-1"]

    def invalid_label(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["delivery"]["changelog_labels"] = ["feature"]

    return [
        ("missing_landing", drop_field("landing_commit")),
        ("wrong_landing", set_field("landing_commit", REPAIR_HEAD)),
        ("wrong_validation_run", set_field("validation_run", "")),
        ("bad_source_status", source_field("status", "unknown")),
        ("duplicate_linear", duplicate_linear),
        ("invalid_label", invalid_label),
        ("wrong_batch_pr", set_field("batch_pr_number", 0)),
    ]


@pytest.mark.parametrize(("case", "mutate"), _delivery_mutations(), ids=[case for case, _ in _delivery_mutations()])
def test_malformed_delivery_manifests_fail_closed(
    case: str,
    mutate: Callable[[dict[str, Any]], None],
    tmp_path: Path,
) -> None:
    state, delivery = _landed_for_delivery()
    state["batches"]["batch-1"]["delivery"] = delivery
    mutate(state)
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(state)
    path = tmp_path / f"{case}.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.load_manifest(path)


# --- authority transfer and late events (FAR-3472) --------------------------


def test_authority_transfer_records_pinned_snapshot_and_is_idempotent() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    transferred_at = "2026-12-19T12:00:00Z"
    result = batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at=transferred_at)
    assert result["changed"] is True
    transfer = state["batches"]["batch-1"]["authority_transfer"]
    assert transfer == {
        "batch_head": BATCH_HEAD,
        "transferred_at": transferred_at,
        "sources": [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    }
    revision = state["revision"]
    repeat = batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T13:00:00Z")
    assert repeat["changed"] is False
    assert state["revision"] == revision
    assert state["batches"]["batch-1"]["authority_transfer"]["transferred_at"] == transferred_at
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_authority_transfer(state, "batch-1", batch_head=REPAIR_HEAD, transferred_at=transferred_at)


def test_authority_transfer_requires_an_active_batch_and_recorded_batch_head() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="not-a-timestamp")
    batch_state.reconcile_state(state, landed_commits={}, live_batch_ids=())
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")


def test_batch_head_change_after_authority_transfer_is_refused() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_validation_attempt(state, "batch-1", "attempt-2", outcome=batch_state.ATTEMPT_STARTED, head_sha=REPAIR_HEAD)
    assert state["batches"]["batch-1"]["batch_head"] == BATCH_HEAD
    assert state["batches"]["batch-1"]["authority_transfer"]["batch_head"] == BATCH_HEAD


def test_late_events_do_not_alter_landed_batch_and_are_recorded_idempotently() -> None:
    state, _ = _ready_to_land()
    batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="farna-reviewbot")
    event = {
        "kind": "source_change",
        "source": "PR #101",
        "detail": "source head changed after authority transfer",
        "observed_at": "2026-12-19T12:05:00Z",
    }
    result = batch_state.record_late_events(state, "batch-1", [event])
    assert result["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_LANDED
    assert batch["landing_commit"] == LANDING
    assert batch["batch_head"] == BATCH_HEAD
    assert batch["authority_transfer"]["batch_head"] == BATCH_HEAD
    assert batch["late_events"] == [event]
    revision = state["revision"]
    repeat = batch_state.record_late_events(state, "batch-1", [event])
    assert repeat["changed"] is False
    assert state["revision"] == revision


def test_late_events_require_authority_transfer_and_reject_malformed_events() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_late_events(
            state,
            "batch-1",
            [{"kind": "review", "source": "PR #101", "detail": "late review", "observed_at": "2026-12-19T12:05:00Z"}],
        )
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_late_events(
            state,
            "batch-1",
            [{"kind": "unknown", "source": "PR #101", "detail": "x", "observed_at": "2026-12-19T12:05:00Z"}],
        )
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_late_events(
            state,
            "batch-1",
            [{"kind": "review", "source": "PR #101", "detail": "x", "observed_at": "not-a-time"}],
        )


def test_malformed_authority_transfer_and_late_events_fail_closed() -> None:
    state, _ = _ready_to_land()
    state["batches"]["batch-1"]["authority_transfer"] = {
        "batch_head": BATCH_HEAD,
        "transferred_at": "2026-12-19T12:00:00Z",
        "sources": [{"number": 101, "head_sha": S2}, {"number": 102, "head_sha": S1}],
    }
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(state)
    state["batches"]["batch-1"]["authority_transfer"] = {
        "batch_head": BATCH_HEAD,
        "transferred_at": "2026-12-19T12:00:00Z",
        "sources": [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    }
    state["batches"]["batch-1"]["late_events"] = [{"kind": "review", "source": "PR #101", "detail": "x", "observed_at": "2026-12-19T12:05:00Z"}]
    batch_state.validate_manifest(state)
    state["batches"]["batch-1"]["late_events"] = [{"kind": "review", "source": "PR #101", "detail": "x", "observed_at": "not-a-time"}]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(state)


def test_partial_landing_records_merged_sources_and_releases_the_rest() -> None:
    state, _ = _ready_to_land()
    result = batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[101], approver="merge-queue")
    assert result["changed"] is True
    assert result["landed_prs"] == [101]
    assert result["released_prs"] == [102]
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert batch["landing_commit"] == LANDING
    sources = {source["number"]: source for source in batch["sources"]}
    assert sources[101]["state"] == batch_state.SOURCE_LANDED
    assert sources[102]["state"] == batch_state.SOURCE_RELEASED
    assert "already landed" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert batch_state.exclusion_reason(state, number=102, head_sha=S2) is None
    assert batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((102, S2)))["changed"] is True
    repeat = batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[101])
    assert repeat["changed"] is False
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[102])
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.abort_batch(state, "batch-1", confirmed=True, reason="too late")


def test_partial_landing_rejects_empty_or_unknown_merged_prs() -> None:
    state, _ = _ready_to_land()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[], approver="merge-queue")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_partial_landing(state, "batch-1", landing_commit=LANDING, merged_prs=[999], approver="merge-queue")
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_ACTIVE
    unapproved = _reserved_state()
    batch_state.record_validation_attempt(unapproved, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_partial_landing(unapproved, "batch-1", landing_commit=LANDING, merged_prs=[101])
    assert unapproved["batches"]["batch-1"]["status"] == batch_state.BATCH_ACTIVE


# --- crash recovery / restart ----------------------------------------------


def test_restart_mid_validation_becomes_uncertain_and_keeps_reservation(tmp_path: Path) -> None:
    state_path = tmp_path / "batch_state.json"
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.save_manifest(state_path, state)
    reloaded = batch_state.load_manifest(state_path)
    result = batch_state.reconcile_state(reloaded, landed_commits={}, live_batch_ids=[])
    assert result["changed"] is True
    assert reloaded["batches"]["batch-1"]["status"] == batch_state.BATCH_UNCERTAIN
    assert "reserved" in str(batch_state.exclusion_reason(reloaded, number=101, head_sha=S1))
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(reloaded, "batch-2", base_sha=BASE, sources=_sources((101, S1)))
    revision = reloaded["revision"]
    repeat = batch_state.reconcile_state(reloaded, landed_commits={}, live_batch_ids=[])
    assert repeat["changed"] is False
    assert reloaded["revision"] == revision


def test_restart_after_merge_reconciles_landed_without_second_landing(tmp_path: Path) -> None:
    state_path = tmp_path / "batch_state.json"
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.save_manifest(state_path, state)
    reloaded = batch_state.load_manifest(state_path)
    result = batch_state.reconcile_state(reloaded, landed_commits={BATCH_HEAD: LANDING})
    assert result["changed"] is True
    assert result["landed"] == ["batch-1"]
    batch = reloaded["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_LANDED
    assert batch["landing_commit"] == LANDING
    assert all(source["state"] == batch_state.SOURCE_LANDED for source in batch["sources"])
    assert "already landed" in str(batch_state.exclusion_reason(reloaded, number=102, head_sha=S2))
    repeat = batch_state.reconcile_state(reloaded, landed_commits={BATCH_HEAD: LANDING})
    assert repeat["changed"] is False
    assert repeat["landed"] == ["batch-1"]
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(reloaded, "batch-1", landing_commit=S3)


def test_reconcile_keeps_active_batch_that_is_live() -> None:
    state = _reserved_state()
    result = batch_state.reconcile_state(state, landed_commits={}, live_batch_ids=["batch-1"])
    assert result["active"] == ["batch-1"]
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_ACTIVE


def test_has_unresolved_batches_tracks_active_uncertain_and_terminal_states() -> None:
    empty = batch_state.initial_manifest()
    assert batch_state.has_unresolved_batches(empty) is False

    active = _reserved_state()
    assert batch_state.has_unresolved_batches(active) is True

    uncertain = _reserved_state()
    batch_state.reconcile_state(uncertain, landed_commits={}, live_batch_ids=[])
    assert uncertain["batches"]["batch-1"]["status"] == batch_state.BATCH_UNCERTAIN
    assert batch_state.has_unresolved_batches(uncertain) is True

    aborted = _reserved_state()
    batch_state.abort_batch(aborted, "batch-1", confirmed=True, reason="validation failed")
    assert batch_state.has_unresolved_batches(aborted) is False

    landed, _ = _ready_to_land()
    batch_state.record_landing(landed, "batch-1", landing_commit=LANDING, approver="merge-queue")
    assert batch_state.has_unresolved_batches(landed) is False

    partial, _ = _ready_to_land()
    batch_state.record_partial_landing(partial, "batch-1", landing_commit=LANDING, merged_prs=[101], approver="merge-queue")
    assert batch_state.has_unresolved_batches(partial) is False


def test_confirmed_abort_releases_reservation() -> None:
    state = _reserved_state()
    with pytest.raises(batch_state.BatchStateError):
        batch_state.abort_batch(state, "batch-1", confirmed=False, reason="not confirmed")
    assert batch_state.exclusion_reason(state, number=101, head_sha=S1) is not None
    result = batch_state.abort_batch(state, "batch-1", confirmed=True, reason="operator confirmed abort")
    assert result["changed"] is True
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_ABORTED
    assert all(source["state"] == batch_state.SOURCE_RELEASED for source in state["batches"]["batch-1"]["sources"])
    assert batch_state.exclusion_reason(state, number=101, head_sha=S1) is None
    revision = state["revision"]
    repeat = batch_state.abort_batch(state, "batch-1", confirmed=True, reason="operator confirmed abort")
    assert repeat["changed"] is False
    assert state["revision"] == revision
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")


def test_confirmed_abort_refused_after_landing() -> None:
    state, _ = _ready_to_land()
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.abort_batch(state, "batch-1", confirmed=True, reason="too late")


def test_uncertain_batch_holds_reservations_until_confirmed_abort() -> None:
    state = _reserved_state()
    batch_state.reconcile_state(state, landed_commits={}, live_batch_ids=[])
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_UNCERTAIN
    assert "reserved" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    assert batch_state.abort_batch(state, "batch-1", confirmed=True, reason="operator confirmed abort")["changed"] is True
    assert batch_state.exclusion_reason(state, number=101, head_sha=S1) is None


def test_parked_batch_holds_reservations_and_contradictory_landing_fails_closed() -> None:
    state = _reserved_state()
    batch_state.mark_parked(state, "batch-1", reason="inconclusive failure")
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_PARKED
    assert "reserved" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert batch_state.has_unresolved_batches(state) is True
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reconcile_state(state, landed_commits={S1: LANDING})
    with pytest.raises(batch_state.BatchStateError):
        batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    assert batch_state.mark_parked(state, "batch-1", reason="again")["changed"] is False


def _all_parked_isolation() -> dict[str, Any]:
    return {
        "session_id": "iso-1",
        "base_sha": BASE,
        "batch_head": BATCH_HEAD,
        "composition_fingerprint": "f" * 64,
        "failing_files": ["backend/tests/unit/test_example.py"],
        "attempts": [
            {
                "attempt_key": "split-1",
                "subset": [101],
                "outcome": "failed",
                "tests": ["backend/tests/unit/test_example.py"],
                "detail": "",
            }
        ],
        "classification": "isolated_broken",
        "member_outcomes": {"101": "broken", "102": "interaction"},
        "reason": "isolated broken and interacting source revisions",
    }


def test_isolation_parked_batch_is_resolved_without_readmitting_parked_revisions() -> None:
    state = _reserved_state()
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    transition = batch_state.record_batch_isolation(state, "batch-1", isolation=_all_parked_isolation())
    assert transition["changed"] is True
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_PARKED
    assert batch["isolation"] is not None
    assert batch_state.has_unresolved_batches(state) is False
    reconcile = batch_state.reconcile_state(state, landed_commits={}, live_batch_ids=[])
    assert reconcile["parked"] == ["batch-1"]
    assert reconcile["changed"] is False
    assert batch_state.has_unresolved_batches(state) is False
    assert "parked" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert batch_state.exclusion_reason(state, number=101) is not None
    with pytest.raises(batch_state.BatchStateError, match="parked"):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=[{"number": 101, "head_sha": S1}])
    batch_state.reserve_sources(state, "batch-3", base_sha=BASE, sources=[{"number": 101, "head_sha": _sha("a")}])
    assert state["batches"]["batch-3"]["status"] == batch_state.BATCH_ACTIVE


# --- malformed / partial state fails closed ---------------------------------

_VALID_BATCH = {
    "batch_id": "batch-1",
    "status": "active",
    "base_sha": BASE,
    "sources": [{"number": 101, "head_sha": S1, "squash_commit": None, "state": "reserved"}],
    "batch_head": None,
    "validation_attempts": [],
    "approval": None,
    "landing_commit": None,
    "reason": "",
    "created_revision": 1,
}


def _valid_manifest() -> dict[str, Any]:
    return {"schema_version": 1, "revision": 0, "batches": {"batch-1": dict(_VALID_BATCH)}, "artefacts": {}}


def _mutations() -> list[tuple[str, Callable[[dict[str, Any]], None]]]:
    def set_field(field: str, value: object) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            manifest[field] = value

        return apply

    def batch_field(field: str, value: object) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            manifest["batches"]["batch-1"][field] = value

        return apply

    def source_field(field: str, value: object) -> Callable[[dict[str, Any]], None]:
        def apply(manifest: dict[str, Any]) -> None:
            manifest["batches"]["batch-1"]["sources"][0][field] = value

        return apply

    def no_batches(manifest: dict[str, Any]) -> None:
        del manifest["batches"]

    def nine_sources(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["sources"] = [{"number": 500 + i, "head_sha": f"{i:040x}", "squash_commit": None, "state": "reserved"} for i in range(9)]

    def empty_sources(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["sources"] = []

    def duplicate_source_numbers(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["sources"] = [
            {"number": 101, "head_sha": S1, "squash_commit": None, "state": "reserved"},
            {"number": 101, "head_sha": S2, "squash_commit": None, "state": "reserved"},
        ]

    def duplicate_source_revisions(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["sources"] = [
            {"number": 101, "head_sha": S1, "squash_commit": None, "state": "reserved"},
            {"number": 102, "head_sha": S1, "squash_commit": None, "state": "reserved"},
        ]

    def source_state_from_status(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["status"] = "active"
        batch["sources"][0]["state"] = "landed"

    def landed_without_commit(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["status"] = "landed"
        batch["sources"][0]["state"] = "landed"
        batch["landing_commit"] = None

    def aborted_with_commit(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["status"] = "aborted"
        batch["sources"][0]["state"] = "released"
        batch["landing_commit"] = LANDING

    def partial_without_release(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["status"] = "partially_landed"
        batch["sources"][0]["state"] = "landed"
        batch["landing_commit"] = LANDING

    def partial_without_commit(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["status"] = "partially_landed"
        batch["sources"][0]["state"] = "released"
        batch["landing_commit"] = None

    def stale_approval(manifest: dict[str, Any]) -> None:
        batch = manifest["batches"]["batch-1"]
        batch["approval"] = {"batch_head": BATCH_HEAD, "approver": "farna-reviewbot"}

    def duplicate_across_batches(manifest: dict[str, Any]) -> None:
        second = json.loads(json.dumps(manifest["batches"]["batch-1"]))
        second["batch_id"] = "batch-2"
        second["sources"][0]["number"] = 999
        manifest["batches"]["batch-2"] = second

    def bad_attempt_outcome(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["validation_attempts"] = [{"attempt_key": "k", "head_sha": BATCH_HEAD, "outcome": "maybe"}]

    def too_many_attempts(manifest: dict[str, Any]) -> None:
        manifest["batches"]["batch-1"]["validation_attempts"] = [{"attempt_key": f"k{i}", "head_sha": BATCH_HEAD, "outcome": "started"} for i in range(batch_state.MAX_VALIDATION_ATTEMPTS + 1)]

    return [
        ("schema_version", set_field("schema_version", 2)),
        ("missing_batches", no_batches),
        ("extra_key", set_field("unexpected", True)),
        ("artefacts_not_object", set_field("artefacts", [])),
        ("negative_revision", set_field("revision", -1)),
        ("bool_revision", set_field("revision", True)),
        ("unknown_status", batch_field("status", "merging")),
        ("empty_sources", empty_sources),
        ("nine_sources", nine_sources),
        ("bad_base_sha", batch_field("base_sha", "abc123")),
        ("bad_created_revision", batch_field("created_revision", -1)),
        ("uppercase_sha", source_field("head_sha", _sha("a").upper())),
        ("bad_source_state", source_field("state", "unknown")),
        ("duplicate_numbers", duplicate_source_numbers),
        ("duplicate_revisions", duplicate_source_revisions),
        ("unresolved_landed_source", source_state_from_status),
        ("landed_without_commit", landed_without_commit),
        ("aborted_with_commit", aborted_with_commit),
        ("partial_without_release", partial_without_release),
        ("partial_without_commit", partial_without_commit),
        ("stale_approval", stale_approval),
        ("duplicate_across_batches", duplicate_across_batches),
        ("bad_attempt_outcome", bad_attempt_outcome),
        ("too_many_attempts", too_many_attempts),
    ]


@pytest.mark.parametrize(("case", "mutate"), _mutations(), ids=[case for case, _ in _mutations()])
def test_malformed_manifest_variants_fail_closed(case: str, mutate: Callable[[dict[str, Any]], None], tmp_path: Path) -> None:
    manifest = _valid_manifest()
    mutate(manifest)
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(manifest)
    path = tmp_path / f"{case}.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.load_manifest(path)
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.exclusion_reason(manifest, number=101, head_sha=S1)


def test_malformed_text_variants_fail_closed(tmp_path: Path) -> None:
    valid = json.dumps(_valid_manifest())
    variants = {
        "invalid_json": "{not json",
        "duplicate_key": valid.replace('"revision": 0', '"revision": 0, "revision": 1'),
        "nan": valid.replace('"revision": 0', '"revision": NaN'),
        "bom": "\ufeff" + valid,
        "not_object": "[]",
    }
    for name, text in variants.items():
        path = tmp_path / f"{name}.json"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(batch_state.ManifestInvalidError):
            batch_state.load_manifest(path)


def test_oversized_manifest_and_missing_state_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "huge.json"
    path.write_text("x" * (batch_state.MAX_MANIFEST_BYTES + 1), encoding="utf-8")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.load_manifest(path)
    missing = tmp_path / "missing.json"
    with pytest.raises(batch_state.BatchStateError):
        batch_state.load_manifest(missing)
    assert batch_state.load_manifest(missing, missing_ok=True) == batch_state.initial_manifest()


def test_legacy_manifest_without_artefacts_loads_and_transitions(tmp_path: Path) -> None:
    """The live merge-train-state manifest predates the artefact field.

    It carries schema_version 1, revision 4 and only batches/revision/
    schema_version. It must load, participate in eligibility exclusion, and be
    migrated with an empty artefact map on the next transition rather than
    wedging the train with "manifest has invalid keys (missing ['artefacts'])".
    """
    legacy = {
        "schema_version": 1,
        "revision": 4,
        "batches": {
            "batch-1": {
                "batch_id": "batch-1",
                "status": "active",
                "base_sha": BASE,
                "sources": [{"number": 101, "head_sha": S1, "squash_commit": None, "state": "reserved"}],
                "batch_head": None,
                "validation_attempts": [],
                "approval": None,
                "landing_commit": None,
                "reason": "",
                "created_revision": 1,
            }
        },
    }
    assert set(legacy) == {"schema_version", "revision", "batches"}
    state_path = tmp_path / "batch_state.json"
    state_path.write_text(json.dumps(legacy), encoding="utf-8")
    loaded = batch_state.load_manifest(state_path)
    assert not loaded["artefacts"]
    assert loaded["revision"] == 4
    assert "reserved" in str(batch_state.exclusion_reason(loaded, number=101, head_sha=S1))
    result = batch_state.register_artefact(loaded, 900, head_sha=BATCH_HEAD, batch_id="batch-1")
    assert result["changed"] is True
    assert loaded["artefacts"]["900"]["batch_id"] == "batch-1"
    persisted = batch_state.serialize_manifest(loaded).decode(encoding="utf-8")
    assert '"artefacts"' in persisted
    parsed = batch_state.parse_manifest_text(persisted)
    assert parsed["artefacts"]["900"]["number"] == 900
    # A legacy manifest with a present-but-malformed artefact map still fails closed.
    broken = dict(legacy)
    broken["artefacts"] = []
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(broken)


def test_manifest_store_persists_atomically_and_only_writes_on_change(tmp_path: Path) -> None:
    store = batch_state.ManifestStore(tmp_path / "state.json")
    _state, result = store.update(
        lambda current: batch_state.reserve_sources(current, "batch-1", base_sha=BASE, sources=_sources((101, S1))),
        missing_ok=True,
    )
    assert result["changed"] is True
    loaded = store.read()
    assert loaded["revision"] == 1
    assert loaded["batches"]["batch-1"]["sources"][0]["head_sha"] == S1
    # Idempotent repeat does not rewrite the file (same mtime/contents + revision).
    before = (tmp_path / "state.json").read_bytes()
    _, second = store.update(lambda current: batch_state.reserve_sources(current, "batch-1", base_sha=BASE, sources=_sources((101, S1))))
    assert second["changed"] is False
    assert (tmp_path / "state.json").read_bytes() == before


# --- git-backed state branch helpers ---------------------------------------


def test_git_state_branch_roundtrip_fetch_and_single_writer_lease(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    fetched, ref = batch_state.fetch_state_from_git(repo)
    assert ref == ""
    assert fetched == batch_state.initial_manifest()

    state = _reserved_state()
    first_ref = batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref="", message="reserve batch-1")
    fetched, fetched_ref = batch_state.fetch_state_from_git(repo)
    assert fetched_ref == first_ref
    assert fetched["batches"]["batch-1"]["sources"][0]["head_sha"] == S1

    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    second_ref = batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref=first_ref, message="record build")
    assert second_ref != first_ref
    # A writer holding the stale ref (lost race) is rejected by --force-with-lease.
    with pytest.raises(batch_state.BatchStateError):
        batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref=first_ref, message="stale writer")


def test_git_state_branch_missing_file_fails_closed(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    # Create the state branch with a different file only (partial state).
    _git(repo, "checkout", "-q", "-b", "merge-train-state")
    (repo / "other.txt").write_text("partial\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-q", "-m", "partial state branch")
    _git(repo, "push", "-q", "origin", "merge-train-state")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.fetch_state_from_git(repo)


def test_observe_landed_commits_finds_ancestor_and_rejects_shallow_repo(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    base_sha = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", "-b", "batch-train")
    (repo / "train.txt").write_text("batch\n", encoding="utf-8")
    _git(repo, "add", "train.txt")
    _git(repo, "commit", "-q", "-m", "batch train head")
    batch_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "-m", "land batch", "batch-train")
    landing = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    state = _reserved_state()
    batch = state["batches"]["batch-1"]
    batch["base_sha"] = base_sha
    batch["batch_head"] = batch_head
    observed = batch_state.observe_landed_commits(repo, state, main_ref="origin/main")
    assert observed[batch_head] == landing

    shallow = tmp_path / "shallow"
    subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "clone", "--depth", "1", f"file://{tmp_path / 'remote.git'}", str(shallow)],  # noqa: S607
        check=True,
        capture_output=True,
        timeout=30,
    )
    with pytest.raises(batch_state.BatchStateError):
        batch_state.observe_landed_commits(shallow, state, main_ref="origin/main")


def _commit_file(repo: Path, filename: str, message: str, content: str | None = None) -> str:
    (repo / filename).write_text(content if content is not None else f"{filename}\n", encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_observe_landed_commits_matches_recorded_squash_commits_by_patch_on_main(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    base_sha = _git(repo, "rev-parse", "main")
    # The train branch records per-source squash commits (their SHAs are pinned).
    _git(repo, "checkout", "-q", "-b", "merge-train-1")
    squash_101 = _commit_file(repo, "first.txt", "squash! Merge PR #101")
    squash_102 = _commit_file(repo, "second.txt", "squash! Merge PR #102")
    _git(repo, "checkout", "-q", "main")
    # gh pr merge --squash creates fresh commits on main for the same diffs.
    landed_101 = _commit_file(repo, "first.txt", "feat: first source (#101)")
    landed_102 = _commit_file(repo, "second.txt", "fix: second source (#102)")
    _git(repo, "push", "-q", "origin", "main")
    state = _reserved_state()
    state["batches"]["batch-1"]["base_sha"] = base_sha
    batch_state.record_squash_commits(state, "batch-1", {101: squash_101, 102: squash_102})
    observed = batch_state.observe_landed_commits(repo, state, main_ref="origin/main")
    assert observed == {squash_101: landed_101, squash_102: landed_102}
    assert S1 not in observed
    assert S2 not in observed
    result = batch_state.reconcile_state(state, landed_commits=observed)
    assert result["landed"] == ["batch-1"]
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_LANDED
    assert batch["landing_commit"] == landed_102
    assert all(source["state"] == batch_state.SOURCE_LANDED for source in batch["sources"])


def test_observe_landed_commits_partial_squash_landing_releases_unmerged_source(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    base_sha = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", "-b", "merge-train-1")
    squash_101 = _commit_file(repo, "first.txt", "squash! Merge PR #101")
    _git(repo, "checkout", "-q", "main")
    landed_101 = _commit_file(repo, "first.txt", "feat: first source (#101)")
    _git(repo, "push", "-q", "origin", "main")
    state = _reserved_state()
    state["batches"]["batch-1"]["base_sha"] = base_sha
    batch_state.record_squash_commits(state, "batch-1", {101: squash_101})
    observed = batch_state.observe_landed_commits(repo, state, main_ref="origin/main")
    assert observed == {squash_101: landed_101}
    result = batch_state.reconcile_state(state, landed_commits=observed)
    assert result["landed"] == ["batch-1"]
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert batch["landing_commit"] == landed_101
    sources = {source["number"]: source for source in batch["sources"]}
    assert sources[101]["state"] == batch_state.SOURCE_LANDED
    assert sources[102]["state"] == batch_state.SOURCE_RELEASED
    assert "already landed" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert batch_state.exclusion_reason(state, number=102, head_sha=S2) is None
    repeat = batch_state.reconcile_state(state, landed_commits=observed)
    assert repeat["changed"] is False
    assert batch_state.reserve_sources(state, "batch-2", base_sha=base_sha, sources=_sources((102, S2)))["changed"] is True


def test_observe_landed_commits_ignores_subject_only_match_for_a_moved_head(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    base_sha = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", "-b", "merge-train-1")
    recorded_squash = _commit_file(repo, "first.txt", "squash! Merge PR #101", content="old revision\n")
    _git(repo, "checkout", "-q", "main")
    # A newer revision of the same PR landed on main under a matching (#101) subject.
    _commit_file(repo, "renamed.txt", "feat: moved head (#101)", content="new revision\n")
    _git(repo, "push", "-q", "origin", "main")
    state = _reserved_state()
    state["batches"]["batch-1"]["base_sha"] = base_sha
    batch_state.record_squash_commits(state, "batch-1", {101: recorded_squash, 102: SQUASH2})
    observed = batch_state.observe_landed_commits(repo, state, main_ref="origin/main")
    assert observed == {}
    result = batch_state.reconcile_state(state, landed_commits=observed)
    assert result["uncertain"] == ["batch-1"]
    assert state["batches"]["batch-1"]["sources"][0]["state"] != batch_state.SOURCE_LANDED


def test_cli_fetch_reconcile_and_abort_roundtrip(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    state_path = tmp_path / "cli_state.json"
    ref_path = tmp_path / "cli_state.ref"
    # Seed a reserved active batch in the state branch.
    state = _reserved_state()
    state["batches"]["batch-1"]["base_sha"] = _git(repo, "rev-parse", "main")
    batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref="", message="seed")
    code = batch_state.main(
        [
            "fetch",
            "--state",
            str(state_path),
            "--ref-file",
            str(ref_path),
            "--repo-root",
            str(repo),
            "--remote",
            "origin",
            "--branch",
            "merge-train-state",
        ]
    )
    assert code == 0
    assert batch_state.load_manifest(state_path)["batches"]["batch-1"]["status"] == batch_state.BATCH_ACTIVE
    code = batch_state.main(
        [
            "reconcile",
            "--state",
            str(state_path),
            "--ref-file",
            str(ref_path),
            "--repo-root",
            str(repo),
            "--remote",
            "origin",
            "--branch",
            "merge-train-state",
            "--main-ref",
            "origin/main",
        ]
    )
    assert code == 0
    assert batch_state.load_manifest(state_path)["batches"]["batch-1"]["status"] == batch_state.BATCH_UNCERTAIN
    # Abort without --confirmed is refused and the reservation stays held.
    refused = batch_state.main(
        [
            "abort",
            "--state",
            str(state_path),
            "--ref-file",
            str(ref_path),
            "--repo-root",
            str(repo),
            "--remote",
            "origin",
            "--branch",
            "merge-train-state",
            "--batch-id",
            "batch-1",
            "--reason",
            "test abort",
        ]
    )
    assert refused == 1
    aborted = batch_state.main(
        [
            "abort",
            "--state",
            str(state_path),
            "--ref-file",
            str(ref_path),
            "--repo-root",
            str(repo),
            "--remote",
            "origin",
            "--branch",
            "merge-train-state",
            "--batch-id",
            "batch-1",
            "--reason",
            "test confirmed abort",
            "--confirmed",
        ]
    )
    assert aborted == 0
    fetched, _ = batch_state.fetch_state_from_git(repo)
    assert fetched["batches"]["batch-1"]["status"] == batch_state.BATCH_ABORTED


def test_cli_reserve_record_build_and_landing_end_to_end(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    # Build a local train branch holding one per-source squash commit.
    _git(repo, "checkout", "-q", "-b", "merge-train-1")
    (repo / "train.txt").write_text("squashed source\n", encoding="utf-8")
    _git(repo, "add", "train.txt")
    _git(repo, "commit", "-q", "-m", "squash! Merge PR #101")
    batch_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    state_path = tmp_path / "lifecycle_state.json"
    ref_path = tmp_path / "lifecycle_state.ref"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"admitted": [{"number": 101, "head_sha": S1, "title": "PR 101"}]}), encoding="utf-8")
    common = [
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-train-state",
    ]
    assert batch_state.main(["fetch", *common]) == 0
    assert batch_state.main(["reconcile", *common, "--main-ref", "origin/main"]) == 0
    assert batch_state.main(["reserve", *common, "--manifest", str(manifest_path), "--batch-id", "batch-cli", "--base-sha", base_sha]) == 0
    assert (
        batch_state.main(
            [
                "record-build",
                *common,
                "--batch-id",
                "batch-cli",
                "--branch-ref",
                "merge-train-1",
                "--attempt-key",
                "run-1-attempt-1",
            ]
        )
        == 0
    )
    built = batch_state.load_manifest(state_path)["batches"]["batch-cli"]
    assert built["batch_head"] == batch_head
    assert built["sources"][0]["squash_commit"] == batch_head
    assert built["sources"][0]["state"] == batch_state.SOURCE_VALIDATING
    assert built["validation_attempts"] == [{"attempt_key": "run-1-attempt-1", "head_sha": batch_head, "outcome": "started"}]

    landing_commit = _git(repo, "rev-parse", "HEAD")
    assert (
        batch_state.main(
            [
                "record-landing",
                *common,
                "--batch-id",
                "batch-cli",
                "--landing-commit",
                landing_commit,
                "--approver",
                "merge-queue",
                "--merged-prs",
                "101",
            ]
        )
        == 0
    )
    landed = batch_state.load_manifest(state_path)["batches"]["batch-cli"]
    assert landed["status"] == batch_state.BATCH_LANDED
    assert landed["landing_commit"] == landing_commit
    assert landed["approval"] == {"batch_head": batch_head, "approver": "merge-queue"}
    assert landed["sources"][0]["state"] == batch_state.SOURCE_LANDED
    fetched, _ = batch_state.fetch_state_from_git(repo)
    assert fetched["batches"]["batch-cli"]["status"] == batch_state.BATCH_LANDED
    assert "already landed" in str(batch_state.exclusion_reason(fetched, number=101, head_sha=S1))


def test_cli_record_landing_with_missing_merged_pr_records_partial_landing(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    state_path = tmp_path / "partial_state.json"
    ref_path = tmp_path / "partial_state.ref"
    # Seed an active batch whose two sources are pinned.
    state = _reserved_state(entries=((101, S1), (102, S2)))
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref="", message="seed")
    common = [
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-train-state",
    ]
    assert batch_state.main(["fetch", *common]) == 0
    landing_commit = _git(repo, "rev-parse", "HEAD")
    assert (
        batch_state.main(
            [
                "record-landing",
                *common,
                "--batch-id",
                "batch-1",
                "--landing-commit",
                landing_commit,
                "--approver",
                "merge-queue",
                "--merged-prs",
                "101",
            ]
        )
        == 0
    )
    after = batch_state.load_manifest(state_path)["batches"]["batch-1"]
    assert after["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert after["landing_commit"] == landing_commit
    sources = {source["number"]: source for source in after["sources"]}
    assert sources[101]["state"] == batch_state.SOURCE_LANDED
    assert sources[102]["state"] == batch_state.SOURCE_RELEASED
    fetched, _ = batch_state.fetch_state_from_git(repo)
    assert batch_state.exclusion_reason(fetched, number=102, head_sha=S2) is None
    assert "already landed" in str(batch_state.exclusion_reason(fetched, number=101, head_sha=S1))


def test_cli_record_landing_with_no_batch_pr_merged_aborts_confirmed(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    state_path = tmp_path / "no_landing_state.json"
    ref_path = tmp_path / "no_landing_state.ref"
    state = _reserved_state(entries=((101, S1), (102, S2)))
    batch_state.write_state_to_git(repo, remote="origin", branch="merge-train-state", path_in_branch="batch_state.json", manifest=state, expected_ref="", message="seed")
    common = [
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-train-state",
    ]
    assert batch_state.main(["fetch", *common]) == 0
    assert (
        batch_state.main(
            [
                "record-landing",
                *common,
                "--batch-id",
                "batch-1",
                "--landing-commit",
                _git(repo, "rev-parse", "HEAD"),
                "--approver",
                "merge-queue",
                "--merged-prs",
                "999",
            ]
        )
        == 0
    )
    after = batch_state.load_manifest(state_path)["batches"]["batch-1"]
    assert after["status"] == batch_state.BATCH_ABORTED
    assert all(source["state"] == batch_state.SOURCE_RELEASED for source in after["sources"])


# --- admission / eligibility exclusion integration -------------------------


def _pr(number: int, *, head_sha: str, head_ref: str = "feature", labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "number": number,
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "labels": [{"name": name} for name in (labels or [])],
        "statusCheckRollup": [{"__typename": "CheckRun", "name": "Lint (Backend)", "workflowName": eligibility.FAST_TIER_WORKFLOW, "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": head_ref,
        "headRefOid": head_sha,
    }


def test_eligibility_excludes_reserved_landed_and_batch_artefact_prs() -> None:
    state, _ = _ready_to_land()
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=_sources((300, S3)))
    prs = [
        _pr(101, head_sha=S1),  # landed revision
        _pr(300, head_sha=S3),  # reserved by active batch
        _pr(400, head_sha=_sha("4"), head_ref="merge-train-999"),
        _pr(401, head_sha=_sha("5"), labels=[batch_state.BATCH_ARTEFACT_LABEL]),
        _pr(500, head_sha=_sha("6")),
    ]
    assert eligibility.eligible_pr_numbers(prs, state=state) == [500]


def test_eligibility_main_fails_closed_on_malformed_batch_state(monkeypatch, tmp_path: Path, capsys) -> None:
    state_path = tmp_path / "bad_state.json"
    state_path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("BATCH_STATE_PATH", str(state_path))
    assert eligibility.main() == 1
    assert "::error::" in capsys.readouterr().err


def test_admission_evaluate_excludes_batch_state_before_any_network_read(monkeypatch) -> None:
    state = _reserved_state()

    def _explode(*_args, **_kwargs):
        raise AssertionError("an excluded PR must not reach admission's network reads")

    monkeypatch.setattr(admit, "same_repo_ok", _explode)
    monkeypatch.setattr(admit, "_gh_json", _explode)
    for pr in (
        {"number": 101, "headRefName": "feature", "headRefOid": S1, "baseRefName": "main", "labels": []},
        {"number": 555, "headRefName": "feature", "headRefOid": S1, "baseRefName": "main", "labels": []},
        {"number": 777, "headRefName": "merge-train-123", "headRefOid": _sha("6"), "baseRefName": "main", "labels": []},
        {"number": 4242, "headRefName": "feature", "headRefOid": _sha("4"), "baseRefName": "main", "labels": [{"name": batch_state.BATCH_ARTEFACT_LABEL}]},
    ):
        verdict, detail = admit.evaluate("owner/name", pr, dt.datetime.now(dt.UTC), state=state)
        assert verdict == "skip"
        assert "durable batch state" in detail


def test_admission_allows_newer_head_on_a_landed_pr_to_pass_to_normal_gates(monkeypatch) -> None:
    state, _ = _ready_to_land()
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    newer = _sha("f")
    monkeypatch.setattr(admit, "same_repo_ok", lambda _repo, _num: (True, ""))
    monkeypatch.setattr(admit, "_gh_json", lambda _args: {"reviewDecision": "APPROVED", "headRefOid": newer, "reviews": [{"state": "APPROVED", "author": {"login": "farna-reviewbot"}}]})
    monkeypatch.setattr(admit, "approval_covers_head", lambda _repo, _num: (True, "ok"))
    monkeypatch.setattr(admit, "dropped_within_hour", lambda _repo, _num, _now: (False, ""))
    monkeypatch.setattr(admit, "deferred_by_halve", lambda _repo, _num, _now: (False, ""))
    monkeypatch.setattr(admit, "fast_tier_state", lambda _branch, _sha: ("green", "ok"))
    pr = {"number": 101, "headRefName": "feature", "headRefOid": newer, "baseRefName": "main", "labels": []}
    verdict, _detail = admit.evaluate("owner/name", pr, dt.datetime.now(dt.UTC), state=state)
    assert verdict == "admit"


def test_admission_main_fails_closed_on_malformed_batch_state(monkeypatch, tmp_path: Path, capsys) -> None:
    state_path = tmp_path / "bad_state.json"
    state_path.write_text('{"schema_version": 999}', encoding="utf-8")
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(admit.sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner/name", "--state", str(state_path)])
    assert admit.main() == 1
    assert "could not read durable batch state" in capsys.readouterr().err
