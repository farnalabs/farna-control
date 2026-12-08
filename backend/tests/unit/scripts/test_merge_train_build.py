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
        # ``merge_squash`` / ``commit_squash`` prefix the invocation with
        # ``-c key=value`` identity overrides (FAR-3064); match on the git
        # subcommand that follows them so the doubles stay keyed on the logical
        # command.
        body = tuple(args)
        while len(body) >= 2 and body[0] == "-c":
            body = body[2:]
        for prefix, (returncode, stdout) in responses.items():
            if body[: len(prefix)] == prefix:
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


def test_verify_composed_tree_tree_mismatch_is_fail_closed(monkeypatch) -> None:
    """FAR-3048: a composed-vs-validated tree mismatch blocks the merge."""
    responses = _verify_responses()
    responses[("rev-parse", "HEAD^{tree}")] = (0, "treeother\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is False
    assert "differs from the validated train tree" in message


def test_verify_composed_tree_recompose_failure_is_fail_closed(monkeypatch) -> None:
    """FAR-3048: a PR that no longer composes blocks the merge."""
    responses = _verify_responses()
    responses[("merge", "--squash", "pr-10")] = (1, "")
    monkeypatch.setattr(build, "git", _git_double(responses))
    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is False
    assert "no longer composes onto the train base" in message


def test_verify_composed_tree_cleans_the_workspace_before_recomposing(monkeypatch) -> None:
    """FAR-3048: the recompose resets and cleans the workspace first.

    A leftover/untracked/modified file in the merge job's checkout makes
    ``git merge --squash`` refuse; the reset + clean must run before the scratch
    checkout so the recompose starts from the built tree.
    """
    calls: list[tuple[str, ...]] = []

    base_double = _git_double(_verify_responses())

    def _recording_git(*args: str, **kwargs):
        calls.append(args)
        return base_double(*args, **kwargs)

    monkeypatch.setattr(build, "git", _recording_git)
    ok, _message = build.verify_composed_tree("/repo", _verified_state(), "train-1")
    assert ok is True
    reset_at = calls.index(("reset", "--hard", "HEAD"))
    clean_at = calls.index(("clean", "-fdx"))
    checkout_at = calls.index(("checkout", "-B", build.COMPOSE_CHECK_BRANCH, "base1"))
    # Reset, then clean, then the scratch checkout: the clean must precede the
    # checkout or the checkout itself can be blocked by an untracked collision.
    assert reset_at < checkout_at
    assert clean_at < checkout_at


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


def test_verify_composed_tree_mode_exits_non_zero_on_a_tree_mismatch(monkeypatch, tmp_path: Path) -> None:
    """FAR-3048: the CLI returns 1 (merge refused) on a tree mismatch."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    state_path = tmp_path / "train_state.json"
    state_path.write_text(json.dumps(_verified_state()), encoding="utf-8")
    responses = _verify_responses()
    responses[("rev-parse", "HEAD^{tree}")] = (0, "treeother\n")
    monkeypatch.setattr(build, "git", _git_double(responses))
    assert _run_verify_mode(repo, state_path) == 1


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


# --- FAR-3048: the recompose reproduces a real multi-PR build composition ----


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """Run git in ``repo`` (raising on failure) and return the completed process.

    Delegates to the module's own ``git`` wrapper so the test introduces no
    second subprocess entry point (and no ``git``-path lint noise).
    """
    proc = build.git(*args, cwd=str(repo))
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}")
    return proc


@pytest.fixture
def merge_repo(tmp_path: Path):
    """A self-contained ``origin`` + working clone with 3 PR heads on main.

    Mirrors the real train: one base commit on ``main`` plus N independent PR
    branches published as ``refs/pull/<n>/head``. No network, no real SHAs - the
    test drives the actual git composition the build and recompose perform.
    """
    origin = tmp_path / "origin.git"
    _run_git(tmp_path, "init", "-q", "--bare", str(origin))
    work = tmp_path / "work"
    _run_git(tmp_path, "init", "-q", str(work))
    for key, value in (
        ("user.email", "merge-train-test@example.invalid"),
        ("user.name", "merge-train-test"),
        ("commit.gpgsign", "false"),
    ):
        _run_git(work, "config", key, value)
    _run_git(work, "remote", "add", "origin", str(origin))
    _run_git(work, "symbolic-ref", "HEAD", "refs/heads/main")

    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _run_git(work, "add", "base.txt")
    _run_git(work, "commit", "-q", "-m", "base")
    base_sha = _run_git(work, "rev-parse", "HEAD").stdout.strip()
    _run_git(work, "push", "-q", "origin", "HEAD:refs/heads/main")

    for num in (1, 2, 3):
        _run_git(work, "checkout", "-q", "-B", f"prbranch{num}", base_sha)
        (work / f"pr{num}.txt").write_text(f"pr{num}\n", encoding="utf-8")
        _run_git(work, "add", f"pr{num}.txt")
        _run_git(work, "commit", "-q", "-m", f"PR #{num}")
        _run_git(work, "push", "-q", "origin", f"HEAD:refs/pull/{num}/head")

    _run_git(work, "checkout", "-q", "--detach", base_sha)
    return work, origin, base_sha


def _compose_build_style(work: Path, nums: list[int], train_branch: str) -> tuple[dict, str]:
    """Compose base + the PR heads exactly as the BUILD job does, then publish it.

    Returns (train_state, composed_tree). Uses the production helpers
    (``_fetch_pr_head`` / ``commit_squash``) so the composition is the real one.
    """
    build.git("fetch", "origin", "main", cwd=str(work))
    base = build.git("rev-parse", build.ORIGIN_MAIN, cwd=str(work)).stdout.strip()
    build.git("checkout", "-B", "train-build", build.ORIGIN_MAIN, cwd=str(work), check=True)
    heads: dict[str, str] = {}
    for num in nums:
        sha = build._fetch_pr_head(str(work), num)
        build.git("reset", "--hard", "HEAD", cwd=str(work))
        merged = build.merge_squash(f"pr-{num}", str(work))
        assert merged.returncode == 0, merged.stderr
        if build.git("diff", "--cached", "--quiet", cwd=str(work)).returncode != 0:
            build.commit_squash(f"squash! Merge PR #{num}", str(work))
        heads[str(num)] = sha
    composed_tree = build.git("rev-parse", "HEAD^{tree}", cwd=str(work)).stdout.strip()
    build.git("push", "-q", "origin", f"HEAD:refs/heads/{train_branch}", cwd=str(work), check=True)
    state = {"merged_prs": nums, "validated_heads": heads, "base_sha": base}
    return state, composed_tree


def test_recompose_reproduces_a_multi_pr_build_composition(merge_repo) -> None:
    """A 3-PR build composition is reproduced byte-for-byte by the recompose."""
    work, _origin, _base_sha = merge_repo
    state, build_tree = _compose_build_style(work, [1, 2, 3], "train-1")

    ok, message = build.verify_composed_tree(str(work), state, "train-1")

    assert ok is True
    assert "equals the validated train tree" in message
    assert build_tree in message


def test_recompose_is_robust_to_a_dirty_workspace(merge_repo) -> None:
    """FAR-3048: a leftover untracked file must not break the recompose.

    Before the fix the dirty file made ``git merge --squash`` refuse, so the
    recompose reported "no longer composes" and either blocked the merge
    (deadlock) or, under FAR-3041, silently skipped the gate. The reset + clean
    makes the recompose reproduce the build tree from a dirty start.
    """
    work, _origin, base_sha = merge_repo
    state, build_tree = _compose_build_style(work, [1, 2, 3], "train-1")

    # Reproduce the merge job's dirty workspace: an untracked file at a path a
    # PR adds. Check out the base first so a bare squash really would collide.
    build.git("checkout", "--detach", base_sha, cwd=str(work), check=True)
    (work / "pr1.txt").write_text("leftover junk\n", encoding="utf-8")
    naive = build.git("merge", "--squash", "pr-1", cwd=str(work))
    assert naive.returncode != 0  # the dirt is real: a bare squash refuses
    build.git("merge", "--abort", cwd=str(work))

    ok, message = build.verify_composed_tree(str(work), state, "train-1")

    assert ok is True
    assert "equals the validated train tree" in message
    assert build_tree in message


def test_pre_merge_gate_blocks_a_genuine_tree_mismatch(merge_repo) -> None:
    """FAR-3048: a train branch that differs from the recomposition blocks."""
    work, _origin, _base_sha = merge_repo
    state, _build_tree = _compose_build_style(work, [1, 2], "train-1")

    # Tamper the validated train branch so the recomposition cannot match it.
    build.git("checkout", "-q", "train-1", cwd=str(work), check=True)
    (work / "tamper.txt").write_text("tampered\n", encoding="utf-8")
    build.git("add", "tamper.txt", cwd=str(work), check=True)
    build.commit_squash("tamper the validated train", str(work))
    build.git("push", "-q", "origin", "HEAD:refs/heads/train-1", cwd=str(work), check=True)

    ok, message = build.verify_composed_tree(str(work), state, "train-1")

    assert ok is False
    assert "differs from the validated train tree" in message


# --- FAR-3068: compose under the merge-bot identity, and never swallow git ---


def _commit_with_identity(repo: Path, message: str) -> None:
    """Commit with an explicit identity, leaving NO identity configured in ``repo``.

    The fixture needs commits but must not leave ``user.name``/``user.email``
    behind: the regression under test is a checkout with no identity at all.
    """
    _run_git(
        repo,
        "-c",
        "user.name=merge-train-test",
        "-c",
        "user.email=merge-train-test@example.invalid",
        "commit",
        "-q",
        "-m",
        message,
    )


@pytest.fixture
def identityless_diverged_repo(tmp_path: Path, monkeypatch):
    """A clone with NO git identity anywhere and a PR that diverged from main.

    This is the FAR-3068 shape: the merge job runs no ``Configure git`` step, and
    every admitted PR had branched before main's latest commits, so the
    recompose's ``git merge --squash`` needed a committer identity it did not
    have. The ambient global/system config is neutralised so the test cannot
    borrow an identity from the machine running it.
    """
    empty_config = tmp_path / "empty.gitconfig"
    empty_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(key, raising=False)

    origin = tmp_path / "origin.git"
    _run_git(tmp_path, "init", "-q", "--bare", str(origin))
    work = tmp_path / "work"
    _run_git(tmp_path, "init", "-q", str(work))
    _run_git(work, "remote", "add", "origin", str(origin))
    _run_git(work, "symbolic-ref", "HEAD", "refs/heads/main")

    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _run_git(work, "add", "base.txt")
    _commit_with_identity(work, "base")
    base_sha = _run_git(work, "rev-parse", "HEAD").stdout.strip()
    _run_git(work, "push", "-q", "origin", "HEAD:refs/heads/main")

    # The PR branches from the base ...
    _run_git(work, "checkout", "-q", "-B", "prbranch", base_sha)
    (work / "pr1.txt").write_text("pr1\n", encoding="utf-8")
    _run_git(work, "add", "pr1.txt")
    _commit_with_identity(work, "PR #1")
    _run_git(work, "push", "-q", "origin", "HEAD:refs/pull/1/head")

    # ... and main moves on without it, so the squash merge is NOT a fast-forward.
    _run_git(work, "checkout", "-q", "-B", "main", base_sha)
    (work / "main-moved.txt").write_text("main moved\n", encoding="utf-8")
    _run_git(work, "add", "main-moved.txt")
    _commit_with_identity(work, "main moves on")
    _run_git(work, "push", "-q", "origin", "HEAD:refs/heads/main")

    _run_git(work, "checkout", "-q", "--detach", base_sha)
    return work, origin


def test_merge_squash_carries_the_bot_identity(monkeypatch) -> None:
    """Every squash merge runs under the merge-bot identity.

    ``git merge --squash`` needs a committer identity for a NON-fast-forward
    merge, so a composition path without one refuses a diverged PR while
    accepting a fast-forwardable one. ``merge_squash`` is the single seam both
    the build and the recompose compose through.
    """
    seen: dict = {}

    def _fake(*args: str, **kwargs):
        seen["args"] = args
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="")

    monkeypatch.setattr(build, "git", _fake)
    monkeypatch.setenv("MERGE_BOT_GIT_NAME", "bot-name")
    monkeypatch.setenv("MERGE_BOT_GIT_EMAIL", "bot@example.invalid")

    build.merge_squash("pr-7", "/repo")

    assert seen["args"] == (  # nosec B101 - pytest assertion, not a runtime check
        "-c",
        "user.name=bot-name",
        "-c",
        "user.email=bot@example.invalid",
        "merge",
        "--squash",
        "pr-7",
    )
    assert seen["env"]["GIT_COMMITTER_NAME"] == "bot-name"
    assert seen["env"]["GIT_COMMITTER_EMAIL"] == "bot@example.invalid"


def test_verify_composed_tree_surfaces_the_git_error_on_a_recompose_failure(monkeypatch) -> None:
    """FAR-3068: a failed merge carries git's own stderr into the refusal message."""
    base_double = _git_double({**_verify_responses(), ("merge", "--squash", "pr-10"): (128, "")})

    def _fake(*args: str, **kwargs):
        proc = base_double(*args, **kwargs)
        body = tuple(args)
        while len(body) >= 2 and body[0] == "-c":
            body = body[2:]
        if body[:3] == ("merge", "--squash", "pr-10"):
            proc.stderr = "fatal: unable to auto-detect email address (got 'runner@host.(none)')"
        return proc

    monkeypatch.setattr(build, "git", _fake)

    ok, message = build.verify_composed_tree("/repo", _verified_state(), "train-1")

    assert ok is False
    assert "no longer composes onto the train base" in message
    assert "unable to auto-detect email address" in message


def test_report_git_failure_echoes_the_command_and_its_captured_output(capsys) -> None:
    """FAR-3068: the real git error is echoed into the job log, not swallowed."""
    proc = subprocess.CompletedProcess(
        args=["git", "merge", "--squash", "pr-10"],
        returncode=128,
        stdout="",
        stderr="fatal: unable to auto-detect email address (got 'runner@host.(none)')",
    )

    build._report_git_failure(("merge", "--squash", "pr-10"), proc, as_error=False)

    out = capsys.readouterr().out
    assert "git merge --squash pr-10 failed with exit code 128" in out
    assert "fatal: unable to auto-detect email address" in out


def test_recompose_reproduces_a_diverged_pr_without_any_configured_identity(identityless_diverged_repo) -> None:
    """FAR-3068: the gate composes a diverged PR in a checkout with no identity.

    The merge job has no ``Configure git`` step, so the pre-merge gate ran
    without a committer identity. ``git merge --squash`` needs one only for a
    non-fast-forward merge, so the gate refused every PR that had diverged from
    main - reporting it as "no longer composes" - while accepting a
    fast-forwardable one. The gate must reproduce the build for this shape.
    """
    work, _origin = identityless_diverged_repo

    # Mirror the two jobs: the build runs a `Configure git` step, the merge job
    # does not. Compose with a local identity, then remove it so only the gate is
    # exercised without one.
    build.git("config", "user.name", "build-bot", cwd=str(work))
    build.git("config", "user.email", "build-bot@example.invalid", cwd=str(work))
    state, build_tree = _compose_build_style(work, [1], "train-1")
    build.git("config", "--unset", "user.name", cwd=str(work))
    build.git("config", "--unset", "user.email", cwd=str(work))

    # Precondition: this checkout really has no committer identity to fall back
    # on, so the test cannot pass by borrowing the machine's git config.
    assert build.git("var", "GIT_COMMITTER_IDENT", cwd=str(work)).returncode != 0

    # And the composition really is a non-fast-forward merge.
    merge_base = build.git("merge-base", "pr-1", build.ORIGIN_MAIN, cwd=str(work)).stdout.strip()
    assert merge_base != state["base_sha"]

    ok, message = build.verify_composed_tree(str(work), state, "train-1")

    assert ok is True
    assert "equals the validated train tree" in message
    assert build_tree in message
