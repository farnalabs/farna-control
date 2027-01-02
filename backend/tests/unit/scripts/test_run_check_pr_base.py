"""Unit tests for the PR base-branch guard (``scripts/run_check_pr_base.py``).

A PR may target ``main`` or the head branch of an open pull request. Synthetic
integration bases (``dist/...``), stale branches of merged PRs and any branch
with no open PR behind it are rejected, and an open-PR lookup failure fails
closed instead of passing silently.
"""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "run_check_pr_base.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_check_pr_base.py)")

_loader = SourceFileLoader("run_check_pr_base", str(_script_path))
mod = module_from_spec(spec_from_loader(_loader.name, _loader))
sys.modules[_loader.name] = mod
_loader.exec_module(mod)


def _fail_lister(repo: str, base: str) -> list:
    raise AssertionError("the open-PR lookup must not run for an allowed shortcut")


def _completed(stdout: str, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_main_base_is_allowed_without_querying_github() -> None:
    verdict = mod.check_pr_base("main", repo="farnalabs/farna-control", head="deliver/far-1", lister=_fail_lister)

    assert verdict.allowed
    assert verdict.stacked_on is None


def test_stacked_pr_on_an_open_pr_head_is_allowed() -> None:
    base_pr = mod.OpenPullRequest(number=5000, head_ref="deliver/far-1-base", base_ref="main")

    verdict = mod.evaluate_base("deliver/far-1-base", [base_pr], head="deliver/far-2-child", pr_number=5040, repo="farnalabs/farna-control")

    assert verdict.allowed
    assert verdict.stacked_on == 5000
    assert "#5000" in verdict.message


def test_synthetic_integration_base_with_no_open_pr_is_rejected() -> None:
    unrelated = mod.OpenPullRequest(number=4604, head_ref="feat/unrelated", base_ref="main")

    verdict = mod.evaluate_base("dist/far-3529-base", [unrelated], head="deliver/far-2-child", pr_number=4724, repo="farnalabs/farna-control")

    assert not verdict.allowed
    assert "dist/far-3529-base" in verdict.message
    assert "main" in verdict.message
    assert "repos/farnalabs/farna-control/pulls/4724" in verdict.message
    assert "stack" in verdict.message


def test_rejection_without_a_pr_number_has_no_placeholder_command() -> None:
    """A pre-PR check has no PR number yet, so it must not print a fake one."""
    verdict = mod.evaluate_base("dist/far-3529-base", [], head="deliver/far-2-child", repo="farnalabs/farna-control")

    assert not verdict.allowed
    assert "<number>" not in verdict.message
    assert "target 'main'" in verdict.message
    assert "stack" in verdict.message


def test_stale_branch_of_a_merged_pr_with_no_open_pr_is_rejected() -> None:
    verdict = mod.evaluate_base("deliver/far-3764-trace-harness", [], head="deliver/far-2-child", pr_number=5038, repo="farnalabs/farna-control")

    assert not verdict.allowed
    assert "deliver/far-3764-trace-harness" in verdict.message


def test_base_equal_to_the_pr_head_branch_is_rejected() -> None:
    verdict = mod.evaluate_base("feat/same-branch", [mod.OpenPullRequest(number=10, head_ref="feat/same-branch")], head="feat/same-branch", pr_number=10)

    assert not verdict.allowed
    assert "own head branch" in verdict.message


def test_subject_pr_does_not_count_as_its_own_stacked_base() -> None:
    subject = mod.OpenPullRequest(number=5000, head_ref="deliver/far-1-base", base_ref="main")

    verdict = mod.evaluate_base("deliver/far-1-base", [subject], head="deliver/far-2-child", pr_number=5000, repo="farnalabs/farna-control")

    assert not verdict.allowed


def test_check_pr_base_queries_open_pr_head_for_a_non_main_base() -> None:
    calls: list[tuple[str, str]] = []
    base_pr = mod.OpenPullRequest(number=5000, head_ref="deliver/far-1-base", base_ref="main")

    def fake_lister(repo: str, base: str) -> list:
        calls.append((repo, base))
        return [base_pr]

    verdict = mod.check_pr_base("deliver/far-1-base", repo="farnalabs/farna-control", head="deliver/far-2-child", lister=fake_lister)

    assert verdict.allowed
    assert calls == [("farnalabs/farna-control", "deliver/far-1-base")]


def test_check_pr_base_requires_a_repository_for_a_non_main_base() -> None:
    with pytest.raises(mod.PrBaseGuardError, match="repository"):
        mod.check_pr_base("dist/far-3529-base", repo=None, lister=_fail_lister)


def test_check_pr_base_rejects_unsafe_branch_and_pr_inputs() -> None:
    with pytest.raises(mod.PrBaseGuardError, match="invalid base branch"):
        mod.check_pr_base("-x", repo="farnalabs/farna-control", lister=_fail_lister)
    with pytest.raises(mod.PrBaseGuardError, match="invalid head branch"):
        mod.check_pr_base("dist/x", repo="farnalabs/farna-control", head="-x", lister=_fail_lister)
    with pytest.raises(mod.PrBaseGuardError, match="invalid PR number"):
        mod.check_pr_base("dist/x", repo="farnalabs/farna-control", pr_number=0, lister=_fail_lister)


def test_list_open_pull_requests_parses_same_repo_open_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [
        {
            "number": 5000,
            "headRefName": "deliver/far-1-base",
            "baseRefName": "main",
            "headRepositoryOwner": {"login": "farnalabs"},
            "headRepository": {"name": "farna-control", "nameWithOwner": "farnalabs/farna-control"},
        },
        {
            "number": 5001,
            "headRefName": "deliver/far-1-base",
            "baseRefName": "main",
            "headRepositoryOwner": {"login": "outsider"},
            "headRepository": {"name": "farna-control", "nameWithOwner": "outsider/farna-control"},
        },
        {
            "number": 5002,
            "headRefName": "deliver/far-other",
            "baseRefName": "main",
            "headRepositoryOwner": {"login": "farnalabs"},
            "headRepository": {"name": "farna-control", "nameWithOwner": "farnalabs/farna-control"},
        },
    ]
    args_seen: list[str] = []

    def fake_run_gh(args):
        args_seen.extend(args)
        return _completed(json.dumps(payload))

    monkeypatch.setattr(mod, "_run_gh", fake_run_gh)

    prs = mod.list_open_pull_requests("farnalabs/farna-control", "deliver/far-1-base")

    assert [pr.number for pr in prs] == [5000]
    assert prs[0].head_ref == "deliver/far-1-base"
    assert prs[0].base_ref == "main"
    assert "--head" in args_seen
    assert "deliver/far-1-base" in args_seen


def test_list_open_pull_requests_rejects_unparseable_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_run_gh", lambda args: _completed("not json"))

    with pytest.raises(mod.PrBaseGuardError, match="could not parse"):
        mod.list_open_pull_requests("farnalabs/farna-control", "deliver/far-1-base")


def test_list_open_pull_requests_rejects_a_non_array_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_run_gh", lambda args: _completed(json.dumps({"message": "unexpected"})))

    with pytest.raises(mod.PrBaseGuardError, match="JSON array"):
        mod.list_open_pull_requests("farnalabs/farna-control", "deliver/far-1-base")


def test_list_open_pull_requests_rejects_an_item_missing_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_run_gh", lambda args: _completed(json.dumps([{"number": 5000}])))

    with pytest.raises(mod.PrBaseGuardError, match="missing number or headRefName"):
        mod.list_open_pull_requests("farnalabs/farna-control", "deliver/far-1-base")


def test_list_open_pull_requests_fails_closed_at_the_search_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [{"number": index + 1, "headRefName": "deliver/far-1-base"} for index in range(mod.OPEN_PR_LIMIT)]
    monkeypatch.setattr(mod, "_run_gh", lambda args: _completed(json.dumps(payload)))

    with pytest.raises(mod.PrBaseGuardError, match="search limit"):
        mod.list_open_pull_requests("farnalabs/farna-control", "deliver/far-1-base")


def test_run_gh_reports_a_non_zero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod.subprocess, "run", lambda *args, **kwargs: _completed("", returncode=1, stderr="HTTP 403: Resource not accessible"))

    with pytest.raises(mod.PrBaseGuardError, match="HTTP 403"):
        mod._run_gh(["pr", "list", "--repo", "farnalabs/farna-control"])


def test_run_gh_reports_a_missing_gh_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args, **kwargs):
        raise OSError("No such file or directory: 'gh'")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    with pytest.raises(mod.PrBaseGuardError, match="could not run"):
        mod._run_gh(["pr", "list"])


def test_main_allows_main_without_querying_github(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "list_open_pull_requests", _fail_lister)

    code = mod.main(["--repo", "farnalabs/farna-control", "--base", "main", "--head", "deliver/far-1"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_OK
    assert "main" in output


def test_main_allows_a_stacked_pr_on_an_open_pr_head(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    base_pr = mod.OpenPullRequest(number=5000, head_ref="deliver/far-1-base", base_ref="main")
    monkeypatch.setattr(mod, "list_open_pull_requests", lambda repo, base: [base_pr])

    code = mod.main(["--repo", "farnalabs/farna-control", "--base", "deliver/far-1-base", "--head", "deliver/far-2-child", "--number", "5040"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_OK
    assert "#5000" in output


def test_main_rejects_a_synthetic_base_and_names_the_fix(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "list_open_pull_requests", lambda repo, base: [])

    code = mod.main(["--repo", "farnalabs/farna-control", "--base", "dist/far-3529-base", "--head", "deliver/far-2-child", "--number", "4724"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_BLOCKED
    assert "::error::pr-base-guard:" in output
    assert "dist/far-3529-base" in output
    assert "main" in output


def test_main_fails_closed_when_the_open_pr_lookup_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(repo: str, base: str) -> list:
        raise mod.PrBaseGuardError("`gh pr list` failed (exit 1): HTTP 502")

    monkeypatch.setattr(mod, "list_open_pull_requests", broken)

    code = mod.main(["--repo", "farnalabs/farna-control", "--base", "dist/far-3529-base"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_ERROR
    assert "::error::pr-base-guard:" in output
    assert "HTTP 502" in output
    assert "refusing to pass" in output


def test_main_reads_the_repository_from_github_repository_env(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []

    def fake_lister(repo: str, base: str) -> list:
        seen.append(repo)
        return []

    monkeypatch.setenv("GITHUB_REPOSITORY", "farnalabs/farna-control")
    monkeypatch.setattr(mod, "list_open_pull_requests", fake_lister)

    code = mod.main(["--base", "dist/far-3529-base"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_BLOCKED
    assert seen == ["farnalabs/farna-control"]
    assert "dist/far-3529-base" in output


def test_main_prefers_the_explicit_repository_over_the_env(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []

    def fake_lister(repo: str, base: str) -> list:
        seen.append(repo)
        return []

    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/else")
    monkeypatch.setattr(mod, "list_open_pull_requests", fake_lister)

    code = mod.main(["--repo", "farnalabs/farna-control", "--base", "dist/far-3529-base"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_BLOCKED
    assert seen == ["farnalabs/farna-control"]
    assert "dist/far-3529-base" in output


def test_main_fails_closed_without_a_repository_for_a_non_main_base(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.setattr(mod, "list_open_pull_requests", _fail_lister)

    code = mod.main(["--base", "dist/far-3529-base"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_ERROR
    assert "repository" in output


def test_main_rejects_an_unsafe_repository_slug(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "list_open_pull_requests", _fail_lister)

    code = mod.main(["--repo", "farnalabs/farna-control --x", "--base", "dist/far-3529-base"])
    output = capsys.readouterr().out

    assert code == mod.EXIT_ERROR
    assert "invalid repository slug" in output


class TestArgTaintBarriers:
    @pytest.mark.parametrize("repo", ["farnalabs/farna-control", "a/b", "owner.x/repo_name"])
    def test_safe_repo_accepts_valid(self, repo: str) -> None:
        assert mod._safe_repo(repo) == repo

    @pytest.mark.parametrize("repo", ["", "no-slash", "--upload-pack=evil", "owner/repo; rm -rf /"])
    def test_safe_repo_rejects_injection(self, repo: str) -> None:
        with pytest.raises(mod.PrBaseGuardError, match="invalid repository slug"):
            mod._safe_repo(repo)

    @pytest.mark.parametrize("branch", ["main", "deliver/far-3809-pr-base-guard", "dist/far-3529-base"])
    def test_safe_branch_accepts_valid(self, branch: str) -> None:
        assert mod._safe_branch(branch, "base branch") == branch

    @pytest.mark.parametrize("branch", ["", "-x", "main; rm -rf /", "main --flag"])
    def test_safe_branch_rejects_injection(self, branch: str) -> None:
        with pytest.raises(mod.PrBaseGuardError, match="invalid base branch"):
            mod._safe_branch(branch, "base branch")

    @pytest.mark.parametrize(("raw", "expected"), [(42, 42), ("0042", 42)])
    def test_safe_pr_normalises_digits(self, raw: int | str, expected: int) -> None:
        assert mod._safe_pr(raw) == expected

    @pytest.mark.parametrize("raw", [0, -1, "abc", "12 --flag"])
    def test_safe_pr_rejects_invalid(self, raw: int | str) -> None:
        with pytest.raises(mod.PrBaseGuardError, match="invalid PR number"):
            mod._safe_pr(raw)
