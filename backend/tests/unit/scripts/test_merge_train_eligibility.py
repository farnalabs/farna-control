"""Unit tests for .github/scripts/merge_train_eligibility.py.

The gate is the cheap first decision in the merge queue, so its predicates must
be exact: a false negative strands approved work forever, and the 'is anything
eligible?' verdict must never be read from an API error. These are pure-function
tests (no network) plus the fail-loud main() path with ``_gh_json`` patched.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest


def _load(script_name: str):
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


eligibility = _load("merge_train_eligibility.py")


def _check(name: str, *, workflow: str = eligibility.FAST_TIER_WORKFLOW, conclusion: str = "SUCCESS", status: str = "COMPLETED") -> dict:
    return {"__typename": "CheckRun", "name": name, "workflowName": workflow, "status": status, "conclusion": conclusion}


def _status(context: str, state: str) -> dict:
    return {"__typename": "StatusContext", "context": context, "state": state}


def _pr(number: int, *, review: str = "APPROVED", labels: list[str] | None = None, rollup: list | None = None, draft: bool = False) -> dict:
    return {
        "number": number,
        "isDraft": draft,
        "reviewDecision": review,
        "labels": [{"name": name} for name in (labels or [])],
        "statusCheckRollup": rollup if rollup is not None else [_check("Lint (Backend)")],
    }


# --- checks_all_passing: aligned with the fast tier, not the whole rollup ------


def test_checks_all_passing_true_when_fast_tier_is_green() -> None:
    assert eligibility.checks_all_passing([_check("Current PR head gate"), _check("Lint (Backend)")]) is True


def test_checks_all_passing_ignores_a_failing_non_fast_tier_check() -> None:
    """A pending/failing NON-required check must not strand an admittable PR."""
    rollup = [_check("Lint (Backend)"), _check("Some optional scan", workflow="Optional / Scan", conclusion="FAILURE")]
    assert eligibility.checks_all_passing(rollup) is True


def test_checks_all_passing_false_when_a_fast_tier_check_is_pending() -> None:
    assert eligibility.checks_all_passing([_check("Lint (Backend)", conclusion="", status="IN_PROGRESS")]) is False


def test_checks_all_passing_false_when_a_fast_tier_check_failed() -> None:
    assert eligibility.checks_all_passing([_check("Lint (Backend)", conclusion="FAILURE")]) is False


def test_checks_all_passing_false_when_no_fast_tier_entry() -> None:
    assert eligibility.checks_all_passing([_check("Some other", workflow="Other / Workflow")]) is False


@pytest.mark.parametrize("rollup", [None, [], "nope", [None]])
def test_checks_all_passing_false_for_empty_or_malformed(rollup) -> None:
    assert eligibility.checks_all_passing(rollup) is False


def test_checks_all_passing_ignores_the_merge_queue_own_statuses() -> None:
    rollup = [_check("Lint (Backend)"), _status("merge-gate/verified", "PENDING")]
    assert eligibility.checks_all_passing(rollup) is True


def test_status_context_entries_still_count_as_passing_states() -> None:
    assert eligibility.checks_all_passing([_check("Lint (Backend)")]) is True
    assert eligibility._status_context_passing(_status("x", "SUCCESS")) is True
    assert eligibility._status_context_passing(_status("x", "FAILURE")) is False


# --- is_held ------------------------------------------------------------------


def test_is_held_true_for_manual_delivery() -> None:
    assert eligibility.is_held([{"name": "manual-delivery"}]) is True


def test_is_held_true_for_branch_fixer_escalation() -> None:
    assert eligibility.is_held([{"name": "cant-autofix"}]) is True


@pytest.mark.parametrize("labels", [None, [], [{"name": "risk: high"}], [{"noname": 1}]])
def test_is_held_false_for_other_labels(labels) -> None:
    assert eligibility.is_held(labels) is False


# --- eligible_pr_numbers ------------------------------------------------------


def test_eligible_pr_numbers_includes_an_approved_green_unheld_pr() -> None:
    assert eligibility.eligible_pr_numbers([_pr(1)]) == [1]


def test_eligible_pr_numbers_excludes_a_held_pr() -> None:
    assert not eligibility.eligible_pr_numbers([_pr(1, labels=["manual-delivery"])])


def test_eligible_pr_numbers_excludes_a_hotfix_pr() -> None:
    """A hotfix is not a train candidate (admission skips it); the gate must too,
    or a hotfix-only PR launches a train that admits nothing."""
    assert not eligibility.eligible_pr_numbers([_pr(1, labels=[eligibility.HOTFIX_LABEL])])


def test_eligible_pr_numbers_excludes_a_draft() -> None:
    assert not eligibility.eligible_pr_numbers([_pr(1, draft=True)])


def test_eligible_pr_numbers_excludes_a_non_approved_pr() -> None:
    assert not eligibility.eligible_pr_numbers([_pr(1, review="CHANGES_REQUESTED")])


def test_eligible_pr_numbers_excludes_a_pr_with_a_red_fast_tier() -> None:
    assert not eligibility.eligible_pr_numbers([_pr(1, rollup=[_check("Lint (Backend)", conclusion="FAILURE")])])


def test_eligible_pr_numbers_skips_malformed_entries() -> None:
    assert eligibility.eligible_pr_numbers([None, "x", _pr(2)]) == [2]


def test_eligible_pr_numbers_returns_empty_for_non_list() -> None:
    assert not eligibility.eligible_pr_numbers(None)
    assert not eligibility.eligible_pr_numbers({"number": 1})


# --- main(): fail loud + output -----------------------------------------------


def test_main_fails_loud_when_the_pr_list_cannot_be_read(monkeypatch, capsys) -> None:
    def boom():
        raise RuntimeError("gh pr list exited 1: HTTP 502")

    monkeypatch.setattr(eligibility, "_gh_json", boom)
    assert eligibility.main() == 1
    assert "::error::" in capsys.readouterr().err


def test_main_writes_outputs_and_passes_repo(monkeypatch, tmp_path: Path) -> None:
    seen: list[tuple] = []

    def fake_gh_json(*args):
        seen.append(args)
        return [_pr(7)]

    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(eligibility, "_gh_json", fake_gh_json)

    assert eligibility.main() == 0
    assert "--repo" in seen[0]
    assert "farnalabs/farna-control" in seen[0]
    written = out.read_text(encoding="utf-8")
    assert "eligible=true" in written
    assert "eligible_count=1" in written


def test_main_reports_not_eligible(monkeypatch, tmp_path: Path) -> None:
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=false" in written
    assert "eligible_count=0" in written


# --- the OPT-IN nominated PR set (FAR-3024) -----------------------------------


def test_main_forces_eligible_when_a_nomination_is_present(monkeypatch, tmp_path: Path) -> None:
    """A nomination makes the train run even when the auto-check finds nothing."""
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("NOMINATED_PRS", "42")
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=true" in written
    assert "nominated=true" in written


def test_main_stays_not_eligible_without_a_nomination(monkeypatch, tmp_path: Path) -> None:
    """Empty nomination is today's behaviour: nothing eligible means the gate skips."""
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("NOMINATED_PRS", raising=False)
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=false" in written
    assert "nominated=false" in written
    assert "unresolved_batches=false" in written


# --- unresolved durable batch forces reconciliation --------------------------


def _batch_state_module():
    return eligibility._load_batch_state()


def _write_manifest(tmp_path: Path, state) -> Path:
    path = tmp_path / "batch_state.json"
    _batch_state_module().save_manifest(path, state)
    return path


def test_has_unresolved_batches_handles_none_and_batches() -> None:
    batch_state = _batch_state_module()
    assert eligibility.has_unresolved_batches(None) is False
    assert eligibility.has_unresolved_batches(batch_state.initial_manifest()) is False
    reserved = batch_state.initial_manifest()
    batch_state.reserve_sources(
        reserved,
        "batch-1",
        base_sha="b" * 40,
        sources=[{"number": 5, "head_sha": "1" * 40}],
    )
    assert eligibility.has_unresolved_batches(reserved) is True


def test_main_forces_eligible_when_an_unresolved_batch_is_present(monkeypatch, tmp_path: Path) -> None:
    """A crashed/uncertain batch holds its sources, so its reconcile job must run."""
    batch_state = _batch_state_module()
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        "batch-1",
        base_sha="b" * 40,
        sources=[{"number": 5, "head_sha": "1" * 40}],
    )
    state_path = _write_manifest(tmp_path, state)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("BATCH_STATE_PATH", str(state_path))
    monkeypatch.delenv("NOMINATED_PRS", raising=False)
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [_pr(5)])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=true" in written
    assert "eligible_count=0" in written
    assert "nominated=false" in written
    assert "unresolved_batches=true" in written


def test_main_stays_not_eligible_when_only_terminal_batches_exist(monkeypatch, tmp_path: Path) -> None:
    batch_state = _batch_state_module()
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        "batch-1",
        base_sha="b" * 40,
        sources=[{"number": 5, "head_sha": "1" * 40}],
    )
    batch_state.abort_batch(state, "batch-1", confirmed=True, reason="validation failed")
    state_path = _write_manifest(tmp_path, state)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("BATCH_STATE_PATH", str(state_path))
    monkeypatch.delenv("NOMINATED_PRS", raising=False)
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=false" in written
    assert "eligible_count=0" in written
    assert "unresolved_batches=false" in written


@pytest.mark.parametrize("raw", [",", " , ", ",,"], ids=["comma", "spaced-comma", "commas"])
def test_main_treats_a_commas_only_nomination_as_absent(monkeypatch, tmp_path: Path, raw: str) -> None:
    """A commas-only value parses to no PRs, so it must NOT force the train to run."""
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("NOMINATED_PRS", raw)
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_a: [])

    assert eligibility.main() == 0
    written = out.read_text(encoding="utf-8")
    assert "eligible=false" in written
    assert "nominated=false" in written


def test_parse_nominated_prs_de_duplicates_preserving_first_order() -> None:
    """The single parser drops repeats so a PR cannot be admitted twice."""
    assert eligibility.parse_nominated_prs("10,11,10,12,11") == [10, 11, 12]
