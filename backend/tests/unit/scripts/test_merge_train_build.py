"""Unit tests for .github/scripts/merge_train_build.py.

Focus: the path-confinement validator (the manifest/output paths the Sonar
pythonsecurity S8707 rule flagged), and the pre-merge migration logic that was
split out of `premerge_collision` / `main` (prefix collisions, the multi-head
chain checks, and the state writer) so the refactor's behaviour stays pinned. No
network, no git is needed: the tested helpers are pure or take their data as
arguments.
"""

from __future__ import annotations

import json
import subprocess
import sys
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


build = _load("merge_train_build.py")


def test_resolve_within_accepts_path_inside_base(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    accepted = base / "state.json"
    resolved = build.resolve_within(str(accepted), (base,))
    assert resolved == accepted
    assert resolved.is_relative_to(base)


def test_resolve_within_rejects_parent_escape(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    escape = base / ".." / "escape.json"
    with pytest.raises(SystemExit):
        build.resolve_within(str(escape), (base,))


def test_chain_collision_accepts_single_chain_rooted_on_main_head() -> None:
    added_rev = {"r2": "backend/x/db/migrations/versions/2_r2.py"}
    added_down = {"r2": "r1"}
    collides, detail = build._chain_collision(7, added_rev, added_down, ["r2"], "r1")
    assert collides is False
    assert not detail


def test_chain_collision_rejects_two_independent_roots() -> None:
    added_rev = {"r2": "2_r2.py", "r3": "3_r3.py"}
    added_down = {"r2": "r1", "r3": "r1"}
    collides, detail = build._chain_collision(8, added_rev, added_down, ["r2", "r3"], "r1")
    assert collides is True
    assert detail


def test_chain_collision_rejects_wrong_down_revision() -> None:
    added_rev = {"r2": "2_r2.py"}
    added_down = {"r2": "not-main-head"}
    collides, detail = build._chain_collision(9, added_rev, added_down, ["r2"], "r1")
    assert collides is True
    assert "a second Alembic head" in detail[0]


def test_chain_collision_rejects_a_down_revision_cycle() -> None:
    added_rev = {"r2": "2_r2.py", "r3": "3_r3.py"}
    added_down = {"r2": "r3", "r3": "r2"}
    collides, detail = build._chain_collision(10, added_rev, added_down, ["r2", "r3"], "r1")
    assert collides is True
    assert "cycle" in detail[0]


def test_chain_collision_no_added_migrations_is_clean() -> None:
    collides, detail = build._chain_collision(11, {}, {}, [], "r1")
    assert collides is False
    assert not detail


def test_prefix_collision_flags_a_second_add_of_the_same_prefix() -> None:
    diff = [
        ("A", f"{build.MIG_DIR}/0100_first.py", ""),
        ("A", f"{build.MIG_DIR}/0100_second.py", ""),
    ]
    collides, detail, claim, _release = build._prefix_collisions(3, diff, {})
    assert collides is True
    assert detail
    assert claim.get("0100") == "0100_first.py"


def test_prefix_collision_distinct_prefixes_are_clean() -> None:
    diff = [
        ("A", f"{build.MIG_DIR}/0100_first.py", ""),
        ("A", f"{build.MIG_DIR}/0101_second.py", ""),
    ]
    collides, detail, claim, _release = build._prefix_collisions(4, diff, {})
    assert collides is False
    assert not detail
    assert claim == {"0100": "0100_first.py", "0101": "0101_second.py"}


def test_prefix_collision_flags_add_against_a_held_prefix() -> None:
    diff = [("A", f"{build.MIG_DIR}/0100_new.py", "")]
    collides, detail, _claim, _release = build._prefix_collisions(5, diff, {"0100": "0100_old.py"})
    assert collides is True
    assert "0100_new.py" in detail[0]


def test_prefix_collision_flags_a_rename_onto_a_held_prefix() -> None:
    diff = [("R100", f"{build.MIG_DIR}/0100_old.py", f"{build.MIG_DIR}/0100_new.py")]
    collides, detail, claim, release = build._prefix_collisions(6, diff, {"0100": "0100_other.py"})
    assert collides is True
    assert "renames onto 0100_new.py" in detail[0]
    assert not claim
    assert release.get("0100") == "0100_old.py"


def test_prefix_collision_rename_to_a_free_prefix_claims_it() -> None:
    diff = [("R100", f"{build.MIG_DIR}/0100_old.py", f"{build.MIG_DIR}/0101_new.py")]
    collides, detail, claim, release = build._prefix_collisions(7, diff, {})
    assert collides is False
    assert not detail
    assert claim == {"0101": "0101_new.py"}
    assert release == {"0100": "0100_old.py"}


def test_prefix_collision_delete_frees_its_prefix_for_a_later_add() -> None:
    # A delete stages a release of 0100, so the subsequent add of the same prefix
    # is judged against the RELEASED state and does not collide.
    diff = [
        ("D", f"{build.MIG_DIR}/0100_old.py", ""),
        ("A", f"{build.MIG_DIR}/0100_new.py", ""),
    ]
    collides, detail, claim, _release = build._prefix_collisions(8, diff, {"0100": "0100_old.py"})
    assert collides is False
    assert not detail
    assert claim == {"0100": "0100_new.py"}


def test_prefix_collision_add_before_delete_at_the_same_prefix_is_clean() -> None:
    # git diff --name-status orders by path, so a same-prefix replace emits the
    # add (0100_new.py) BEFORE the delete (0100_old.py). The PR frees 0100 with
    # its own delete, so the add must be judged against the released state even
    # though git lists it first - not reported as a collision.
    diff = [
        ("A", f"{build.MIG_DIR}/0100_new.py", ""),
        ("D", f"{build.MIG_DIR}/0100_old.py", ""),
    ]
    collides, detail, claim, _release = build._prefix_collisions(9, diff, {"0100": "0100_old.py"})
    assert collides is False
    assert not detail
    assert claim == {"0100": "0100_new.py"}


def test_finish_writes_state_and_returns_success(tmp_path: Path) -> None:
    out = tmp_path / "state.json"
    rc = build._finish({"success": True, "excluded_prs": [], "base_sha": "abc123"}, out, ["a detail"], [1, 2])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["merged_prs"] == [1, 2]
    assert data["migration_collision_details"] == "a detail"
    assert data["base_sha"] == "abc123"


def test_finish_writes_state_and_returns_failure(tmp_path: Path) -> None:
    out = tmp_path / "state.json"
    rc = build._finish({"success": False, "excluded_prs": [{"number": 3}], "base_sha": "def456"}, out, [], [])
    assert rc == 1
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["excluded_prs"] == [{"number": 3}]
    # The base SHA is written on the FAILURE path too, so the merge job can tell
    # whether a failed train's base moved before it triages.
    assert data["base_sha"] == "def456"


def test_admit_prs_records_a_no_diff_squash_as_no_changes(monkeypatch) -> None:
    """A squash that produces no diff is a NO-CHANGE PR, not an exclusion.

    The PR's content is already on main, so the merge job must close it as
    landed (PR #3851 livelocked because the build silently skipped it and left
    it open with no label). It must land in ``no_changes_prs`` - a list of ints
    - and never in ``excluded_prs`` (nothing is wrong with it).
    """

    def _fake_git(*args: str, **_kwargs):
        # Default: success with empty output. `git diff --cached --quiet`
        # returning 0 is the "no diff" signal; `git diff --name-status` (the
        # migration pre-merge check) returns nothing, so there is no collision.
        # `rev-parse pr-42` resolves the pinned head (FAR-3032): a real ref that
        # passed `rev-parse --verify` always has a SHA, so the double must too.
        if args[:2] == ("rev-parse", "pr-42"):
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="head42\n")
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="")

    monkeypatch.setattr(build, "git", _fake_git)
    state: dict = {
        "merged_prs": [],
        "excluded_prs": [],
        "no_changes_prs": [],
        "migration_collision_details": "",
    }

    accepted = build._admit_prs("/repo", [{"number": 42}], None, {}, state, [])

    assert not accepted
    assert state["no_changes_prs"] == [42]
    assert not state["excluded_prs"]


def test_record_base_sha_records_the_fetched_origin_main(monkeypatch) -> None:
    """``base_sha`` is origin/main's SHA at the moment the branch is cut."""
    calls: list[tuple[str, ...]] = []

    def _fake_git(*args: str, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="0123456789abcdef\n")

    monkeypatch.setattr(build, "git", _fake_git)
    state: dict = {"base_sha": ""}
    recorded = build._record_base_sha(state, "/repo")
    assert recorded == "0123456789abcdef"
    assert state["base_sha"] == "0123456789abcdef"
    assert calls == [("rev-parse", build.ORIGIN_MAIN)]


def _escape_bases(monkeypatch, tmp_path: Path) -> Path:
    """Point the process temp dir at a dir under tmp_path; return the repo dir."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    isolated_tmp = (tmp_path / "isolated_tmp").resolve()
    isolated_tmp.mkdir()
    monkeypatch.setattr(build.tempfile, "gettempdir", lambda: str(isolated_tmp))
    return repo


def test_main_rejects_a_manifest_outside_the_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    repo = _escape_bases(monkeypatch, tmp_path)
    escape_manifest = tmp_path / "escape_manifest.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge_train_build.py",
            "--manifest",
            str(escape_manifest),
            "--out",
            str(repo / "state.json"),
            "--branch",
            "b",
            "--repo-root",
            str(repo),
        ],
    )
    with pytest.raises(SystemExit):
        build.main()


def test_main_rejects_an_out_path_outside_the_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    repo = _escape_bases(monkeypatch, tmp_path)
    manifest = repo / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    escape_out = tmp_path / "escape_state.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge_train_build.py",
            "--manifest",
            str(manifest),
            "--out",
            str(escape_out),
            "--branch",
            "b",
            "--repo-root",
            str(repo),
        ],
    )
    with pytest.raises(SystemExit):
        build.main()


# --- FAR-3032: head pinning and the pre-merge tree-equality gate -------------


def _git_double(responses: dict[tuple[str, ...], tuple[int, str]]):
    """A ``git`` double answering the plumbing commands the verifier runs.

    Keys are command prefixes (matched longest-first by insertion order); any
    command not listed succeeds with empty output, which is right for the
    mutating calls (fetch/checkout/commit) whose result the verifier only checks
    via a later read.
    """

    def _fake(*args: str, **_kwargs):
        for prefix, (returncode, stdout) in responses.items():
            if args[: len(prefix)] == prefix:
                return subprocess.CompletedProcess(args=list(args), returncode=returncode, stdout=stdout)
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="")

    return _fake


def _verified_state() -> dict:
    return {
        "merged_prs": [10],
        "validated_heads": {"10": "head10"},
        "base_sha": "base1",
    }


def _verify_responses() -> dict[tuple[str, ...], tuple[int, str]]:
    return {
        ("rev-parse", "origin/main"): (0, "base1\n"),
        ("rev-parse", "origin/train-1^{tree}"): (0, "treetrain\n"),
        ("rev-parse", "--verify", "-q", "pr-10"): (0, ""),
        ("rev-parse", "pr-10"): (0, "head10\n"),
        ("rev-parse", "HEAD^{tree}"): (0, "treetrain\n"),
        ("diff", "--cached", "--quiet"): (1, ""),
    }


def test_verify_composed_tree_passes_when_the_composition_reproduces_the_train(monkeypatch) -> None:
    monkeypatch.setattr(build, "git", _git_double(_verify_responses()))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is True
    assert "equals the validated train tree" in message


def test_verify_composed_tree_refuses_a_head_that_moved_after_validation(monkeypatch) -> None:
    """The synthesised head change between build and merge is a hard refusal."""
    responses = _verify_responses()
    responses[("rev-parse", "pr-10")] = (0, "head10-moved\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is False
    assert "head moved since the train validated it" in message
    assert "head10" in message


def test_verify_composed_tree_tree_mismatch_is_advisory(monkeypatch) -> None:
    """FAR-3041: a composed-vs-validated tree mismatch is advisory - it proceeds."""
    responses = _verify_responses()
    responses[("rev-parse", "HEAD^{tree}")] = (0, "treeother\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is True
    assert "differs from the validated train tree" in message
    assert "advisory; FAR-3041" in message


def test_verify_composed_tree_recompose_failure_is_advisory(monkeypatch) -> None:
    """FAR-3041: a PR that no longer composes is advisory - the merge proceeds."""
    responses = _verify_responses()
    responses[("merge", "--squash", "pr-10")] = (1, "")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is True
    assert "no longer composes onto the train base" in message
    assert "advisory; FAR-3041" in message


def test_is_advisory_gate_failure_is_pinned_to_the_two_advisory_classes() -> None:
    """FAR-3041: only the recompose/tree-mismatch classes are advisory."""
    assert build._is_advisory_gate_failure("PR #4034 no longer composes onto the train base - the validated composition is not reproducible")
    assert build._is_advisory_gate_failure("composed tree aaaa differs from the validated train tree bbbb")
    # The pin/head/base refusals must NOT be treated as advisory.
    assert not build._is_advisory_gate_failure("PR #10 head moved since the train validated it (validated a, now b)")
    assert not build._is_advisory_gate_failure("PR #10 head is unavailable - cannot reproduce the validated composition")
    assert not build._is_advisory_gate_failure("origin/main moved since the train was built (recorded base a, now b)")
    assert not build._is_advisory_gate_failure("train-state records no validated head for PR(s) [10] - cannot pin the composition")


def test_verify_composed_tree_refuses_a_missing_validated_head(monkeypatch) -> None:
    monkeypatch.setattr(build, "git", _git_double({}))
    state = {"merged_prs": [10], "validated_heads": {}, "base_sha": "base1"}
    ok, message = build.verify_composed_tree("/repo", state, "train-1")
    assert ok is False
    assert "no validated head" in message


def test_verify_composed_tree_refuses_a_moved_base(monkeypatch) -> None:
    responses = _verify_responses()
    responses[("rev-parse", "origin/main")] = (0, "base2\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is False
    assert "origin/main moved" in message


def test_verify_composed_tree_refuses_when_nothing_was_merged(monkeypatch) -> None:
    monkeypatch.setattr(build, "git", _git_double({}))
    ok, message = build.verify_composed_tree("/repo", {"merged_prs": []}, "train-1")
    assert ok is False
    assert "no merged PRs" in message


def test_verify_composed_tree_mode_exits_non_zero_when_the_state_is_missing(monkeypatch, tmp_path: Path) -> None:
    """The gate is fail-closed: an unreadable state aborts instead of passing."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge_train_build.py",
            "--verify-composed-tree",
            "--state",
            str(tmp_path / "missing_state.json"),
            "--branch",
            "train-1",
            "--repo-root",
            str(repo),
        ],
    )
    assert build.main() == 1


def _run_verify_mode(repo: Path, state_path: Path) -> int:
    sys.argv = [
        "merge_train_build.py",
        "--verify-composed-tree",
        "--state",
        str(state_path),
        "--branch",
        "train-1",
        "--repo-root",
        str(repo),
    ]
    return build.main()


def test_verify_composed_tree_mode_exits_zero_when_the_tree_mismatch_is_advisory(monkeypatch, tmp_path: Path) -> None:
    """FAR-3041: the CLI returns 0 (merge proceeds) on the advisory tree mismatch."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    state_path = tmp_path / "train_state.json"
    state_path.write_text(json.dumps(_verified_state()), encoding="utf-8")
    responses = _verify_responses()
    responses[("rev-parse", "HEAD^{tree}")] = (0, "treeother\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    assert _run_verify_mode(repo, state_path) == 0


def test_verify_composed_tree_mode_still_blocks_a_moved_base(monkeypatch, tmp_path: Path) -> None:
    """FAR-3041: a moved origin/main stays fail-closed - the CLI returns 1."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    state_path = tmp_path / "train_state.json"
    state_path.write_text(json.dumps(_verified_state()), encoding="utf-8")
    responses = _verify_responses()
    responses[("rev-parse", "origin/main")] = (0, "base2\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    assert _run_verify_mode(repo, state_path) == 1


def test_finish_emits_only_the_heads_of_the_merged_prs(tmp_path: Path) -> None:
    """A PR dropped after composition must not leave a validated-head pin behind."""
    out = tmp_path / "state.json"
    state = {"success": True, "excluded_prs": [], "_fetched_heads": {1: "sha1", 2: "sha2"}}
    rc = build._finish(state, out, [], [2])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["validated_heads"] == {"2": "sha2"}
    assert "_fetched_heads" not in data


def test_admit_prs_refuses_a_head_that_moved_between_admission_and_build(monkeypatch) -> None:
    """The manifest's admission head is the pin the build cross-checks."""
    responses = {
        ("rev-parse", "--verify", "-q", "pr-5"): (0, ""),
        ("rev-parse", "pr-5"): (0, "newhead\n"),
    }
    monkeypatch.setattr(build, "git", _git_double(responses))
    state: dict = {"merged_prs": [], "excluded_prs": [], "no_changes_prs": []}

    accepted = build._admit_prs("/repo", [{"number": 5, "head_sha": "oldhead"}], None, {}, state, [])

    assert not accepted
    assert state["excluded_prs"][0]["number"] == 5
    assert "head moved between admission and build" in state["excluded_prs"][0]["reason"]


def test_admit_prs_records_the_validated_head_for_an_accepted_pr(monkeypatch) -> None:
    responses = {
        ("rev-parse", "--verify", "-q", "pr-7"): (0, ""),
        ("rev-parse", "pr-7"): (0, "sha7\n"),
        ("diff", "--cached", "--quiet"): (1, ""),
    }
    monkeypatch.setattr(build, "git", _git_double(responses))
    state: dict = {"merged_prs": [], "excluded_prs": [], "no_changes_prs": []}

    accepted = build._admit_prs("/repo", [{"number": 7, "head_sha": "sha7"}], None, {}, state, [])

    assert accepted == [7]
    assert state["_fetched_heads"] == {7: "sha7"}


def test_record_validated_heads_rereads_the_composed_refs(monkeypatch) -> None:
    """The pin follows what the finished branch was composed from (FAR-3032).

    A multi-head rebuild re-fetches the PR refs, so the recorded head must be
    re-read rather than taken from admission - otherwise the pin could name a
    commit the train branch does not contain.
    """
    responses = {
        ("rev-parse", "pr-4"): (0, "sha4-final\n"),
        ("rev-parse", "pr-6"): (0, "sha6\n"),
    }
    monkeypatch.setattr(build, "git", _git_double(responses))
    state: dict = {"_fetched_heads": {4: "sha4-stale"}}

    build._record_validated_heads("/repo", state, [4, 6])

    assert state["_fetched_heads"] == {4: "sha4-final", 6: "sha6"}
