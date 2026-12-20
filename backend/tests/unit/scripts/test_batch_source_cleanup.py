"""Executable tests for .github/scripts/batch_source_cleanup.py (FAR-3472).

Covers closing landed source PRs after the single batch PR merges and cleaning
up their branches without ever deleting a branch another open PR depends on.
"""

from __future__ import annotations

import json
import re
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


cleanup = _load("batch_source_cleanup.py")

REPO = "farnalabs/farna-control"
LANDING = "e" * 40


def _pull(*, ref: str = "feature/one", state: str = "open", repo: str = REPO) -> dict[str, Any]:
    return {"state": state, "head": {"ref": ref, "repo": {"full_name": repo}}, "base": {"ref": "main"}}


class FakeGh:
    def __init__(self, *, pulls: dict[int, dict[str, Any]], open_pulls: list[dict[str, Any]], branches: list[str]) -> None:
        self.pulls = pulls
        self.open_pulls = open_pulls
        self.branches = branches
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if "--paginate" in args:
            endpoint = next(token for token in args if token.startswith("repos/"))
            if "/pulls?" in endpoint:
                return json.dumps(self.open_pulls)
            if "/branches?" in endpoint:
                return json.dumps([{"name": name} for name in self.branches])
            raise AssertionError(f"unexpected paginated endpoint {endpoint}")
        if "--method" in args and ("POST" in args or "PATCH" in args or "DELETE" in args):
            return "{}"
        endpoint = next(token for token in args if token.startswith("repos/"))
        prefix = f"repos/{REPO}/pulls/"
        if endpoint.startswith(prefix):
            number = int(endpoint.removeprefix(prefix))
            return json.dumps(self.pulls[number])
        raise AssertionError(f"unexpected gh call {args}")

    def calls_matching(self, *needles: str) -> list[tuple[str, ...]]:
        return [call for call in self.calls if all(needle in call for needle in needles)]


def test_closes_open_landed_source_prs_and_deletes_their_safe_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh(
        pulls={
            101: _pull(ref="feature/one", state="open"),
            102: _pull(ref="feature/two", state="closed"),
        },
        open_pulls=[],
        branches=["main", "feature/one", "feature/two", "unrelated"],
    )
    monkeypatch.setattr(cleanup, "_gh", fake)
    result = cleanup.cleanup_landed_sources(repo=REPO, source_prs="101 102", batch_pr=900, landing_commit=LANDING)
    assert result["closed"] == [101]
    assert result["already_closed"] == [102]
    assert result["branches_deleted"] == ["feature/one", "feature/two"]
    assert result["branches_skipped"] == []
    comments = fake.calls_matching("--method", "POST", f"repos/{REPO}/issues/101/comments")
    assert len(comments) == 1
    body = next(token for token in comments[0] if token.startswith("body=")).removeprefix("body=")
    assert "#900" in body
    assert LANDING in body
    assert re.search(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#\d+", body, re.IGNORECASE) is None
    assert len(fake.calls_matching("--method", "PATCH", f"repos/{REPO}/pulls/101", "state=closed")) == 1
    assert not fake.calls_matching("--method", "PATCH", f"repos/{REPO}/pulls/102")
    assert len(fake.calls_matching("--method", "DELETE", f"repos/{REPO}/git/refs/heads/feature/one")) == 1
    assert len(fake.calls_matching("--method", "DELETE", f"repos/{REPO}/git/refs/heads/feature/two")) == 1
    assert not fake.calls_matching("--method", "DELETE", f"repos/{REPO}/git/refs/heads/unrelated")


def test_closes_sources_but_never_deletes_branch_used_by_an_open_stacked_or_sibling_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh(
        pulls={
            101: _pull(ref="feature/one", state="open"),
            102: _pull(ref="feature/two", state="open"),
        },
        open_pulls=[
            {"head": {"ref": "stacked-child"}, "base": {"ref": "feature/one", "repo": {"full_name": REPO}}},
            {"head": {"ref": "feature/two"}, "base": {"ref": "main", "repo": {"full_name": REPO}}},
        ],
        branches=["feature/one", "feature/two"],
    )
    monkeypatch.setattr(cleanup, "_gh", fake)
    result = cleanup.cleanup_landed_sources(repo=REPO, source_prs=[101, 102], batch_pr=900, landing_commit=LANDING)
    assert result["closed"] == [101, 102]
    assert result["branches_deleted"] == []
    skipped = "\n".join(result["branches_skipped"])
    assert "feature/one (base of an open stacked PR)" in skipped
    assert "feature/two (head of another open PR)" in skipped
    assert not fake.calls_matching("--method", "DELETE")


def test_skips_fork_branches_default_branch_reserved_branch_and_absent_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh(
        pulls={
            101: _pull(ref="fork-branch", state="open", repo="someone/fork"),
            102: _pull(ref="main", state="open"),
            103: _pull(ref="merge-train-abc", state="open"),
            104: _pull(ref="feature/gone", state="open"),
        },
        open_pulls=[],
        branches=["main"],
    )
    monkeypatch.setattr(cleanup, "_gh", fake)
    result = cleanup.cleanup_landed_sources(repo=REPO, source_prs="101,102,103,104", batch_pr=900, landing_commit=LANDING)
    assert result["closed"] == [101, 102, 103, 104]
    assert result["branches_deleted"] == []
    skipped = "\n".join(result["branches_skipped"])
    assert "main (default branch)" in skipped
    assert "merge-train-abc (reserved merge-train branch)" in skipped
    assert "feature/gone (already absent)" in skipped
    assert "fork-branch" not in skipped
    assert not fake.calls_matching("--method", "DELETE")


def test_invalid_inputs_and_failures_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.parse_source_prs("101 nope")
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.parse_source_prs("")
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.parse_source_prs(" ".join(str(n) for n in range(1, cleanup.MAX_SOURCE_PRS + 2)))
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.validate_repo("not a repo")
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.cleanup_landed_sources(repo=REPO, source_prs=[], batch_pr=900, landing_commit=LANDING)
    with pytest.raises(cleanup.BatchSourceCleanupError):
        cleanup.landing_comment(batch_pr=0, landing_commit=LANDING)

    fake = FakeGh(
        pulls={101: _pull(ref="feature/one", state="mystery")},
        open_pulls=[],
        branches=[],
    )
    monkeypatch.setattr(cleanup, "_gh", fake)
    assert cleanup.main(["--repo", REPO, "--batch-pr", "900", "--landing-commit", LANDING, "--source-prs", "101"]) == 1
    assert "batch_source_cleanup:" in capsys.readouterr().err


def test_cli_writes_github_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh(
        pulls={101: _pull(ref="feature/one", state="open")},
        open_pulls=[],
        branches=["feature/one"],
    )
    monkeypatch.setattr(cleanup, "_gh", fake)
    output = tmp_path / "out.txt"
    assert (
        cleanup.main(
            [
                "--repo",
                REPO,
                "--batch-pr",
                "900",
                "--landing-commit",
                LANDING,
                "--source-prs",
                "101",
                "--github-output",
                str(output),
            ]
        )
        == 0
    )
    text = output.read_text(encoding="utf-8")
    assert "closed_count=1" in text
    assert "branches_deleted_count=1" in text
    assert "branches_skipped_count=0" in text
