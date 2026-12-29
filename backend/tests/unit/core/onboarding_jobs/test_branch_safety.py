"""Branch safety and preservation tests."""

from __future__ import annotations

import pytest

from farna.core.onboarding_jobs import (
    BranchSafetyError,
    assert_changed_paths_in_scope,
    assert_changed_paths_not_forbidden,
    assert_clean_start,
    assert_no_merge_capability,
    assert_not_default_branch,
    assert_preserve_on_failure,
    assert_valid_ref_name,
    generate_branch_name,
)


def test_generated_branch_is_deterministic_and_collision_resistant() -> None:
    first = generate_branch_name(job="find-and-fix", run_id="run-1", target="repo/main")
    same = generate_branch_name(job="find-and-fix", run_id="run-1", target="repo/main")
    other_run = generate_branch_name(job="find-and-fix", run_id="run-2", target="repo/main")
    other_target = generate_branch_name(job="find-and-fix", run_id="run-1", target="repo/other")
    assert first == same
    assert first != other_run
    assert first != other_target
    assert first.startswith("onboarding/find-and-fix/")
    assert_not_default_branch(first)


def test_generated_branch_never_uses_untrusted_target_text() -> None:
    branch = generate_branch_name(job="!!!", run_id="r", target="../../main; rm -rf /")
    assert branch.startswith("onboarding/job/")
    assert ".." not in branch
    assert ";" not in branch
    assert_not_default_branch(branch)


@pytest.mark.parametrize("default", ["main", "master", "trunk", "develop", "MAIN"])
def test_default_branches_are_rejected(default: str) -> None:
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch(default)
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch(default, defaults=["main", "master", "trunk", "develop", "release"])


def test_custom_default_branch_is_rejected() -> None:
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch("release", defaults=["release"])
    assert_not_default_branch("release", defaults=["main"])
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch("release", defaults="release")
    assert_not_default_branch("feature", defaults="main")


@pytest.mark.parametrize(
    "ref",
    ["", " ", "bad..ref", "-leading", "with space", "x" * 200, "foo/", "foo//bar", "branch.lock", "foo.", "foo/.hidden", "foo./bar"],
    ids=["empty", "space", "dotdot", "leading-dash", "space-char", "too-long", "trailing-slash", "double-slash", "lock-suffix", "trailing-dot", "dot-component", "interior-dot-component"],
)
def test_unsafe_ref_names_are_rejected(ref: str) -> None:
    with pytest.raises(BranchSafetyError):
        assert_valid_ref_name(ref)


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/heads/feature", "refs/remotes/origin/main", "HEAD", "head"])
def test_full_ref_and_head_forms_are_rejected(ref: str) -> None:
    with pytest.raises(BranchSafetyError):
        assert_valid_ref_name(ref)
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch(ref)


def test_full_ref_forms_of_default_branches_cannot_bypass_default_check() -> None:
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch("refs/heads/main")
    with pytest.raises(BranchSafetyError):
        assert_not_default_branch("refs/heads/develop", defaults=["develop"])
    assert_not_default_branch("feature/safe")


def test_clean_start_and_changed_path_scope() -> None:
    assert_clean_start(is_clean=True)
    with pytest.raises(BranchSafetyError):
        assert_clean_start(is_clean=False)
    assert_changed_paths_in_scope(["src/app.py", "src/nested/x.py"], ["src"])
    assert_changed_paths_in_scope(["src\\app.py"], ["src"])
    for bad in ("docs/readme.md", "../src/app.py", "/src/app.py", "C:src/app.py", ""):
        with pytest.raises(BranchSafetyError):
            assert_changed_paths_in_scope([bad], ["src"])


@pytest.mark.parametrize(
    "bad_path",
    [
        ".github/workflows/ci.yml",
        "./.github/workflows/ci.yml",
        ".github/./workflows/ci.yml",
        ".github//workflows/ci.yml",
        ".git/config",
        ".git/./config",
        "Jenkinsfile",
        "sub/.gitlab-ci.yaml",
        "renovate.json",
        ".woodpecker.yml",
        ".github/dependabot.yaml",
        "docs/CODEOWNERS",
        ".gitattributes",
    ],
    ids=["workflow", "leading-dot-slash", "inner-dot-segment", "double-slash", "git-config", "git-dot-segment", "jenkinsfile", "nested-gitlab", "renovate", "woodpecker", "dependabot", "nested-codeowners", "gitattributes"],
)
def test_forbidden_workflow_and_git_paths_guard_normalises_inner_segments(bad_path: str) -> None:
    with pytest.raises(BranchSafetyError, match="protected"):
        assert_changed_paths_not_forbidden([bad_path])
    assert_changed_paths_not_forbidden(["src/app.py"])
    assert_changed_paths_not_forbidden(["src/example.github/workflows.txt"])


def test_no_merge_and_preserve_on_failure() -> None:
    assert_no_merge_capability(["push", "pr.create"])
    for merge_like in ("merge", "pr.merge", "MERGE"):
        with pytest.raises(BranchSafetyError):
            assert_no_merge_capability([merge_like])
    assert_preserve_on_failure()
    with pytest.raises(BranchSafetyError):
        assert_preserve_on_failure(delete_branch=True)
