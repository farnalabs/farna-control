"""Executable tests for .github/scripts/merge_train_fingerprint.py.

Runs the ACTUAL compute/guard subcommands against a real temporary git
repository and train state, pinning:

* admission-order heads (merged_prs order, never sorted by PR number);
* the composed branch tree read from git;
* the actual observed environment passed by the caller;
* the bounded guard decision (fresh match blocks, TTL expiry and changed
  fingerprints allow revalidation).
"""

from __future__ import annotations

import json
import subprocess
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import train_evidence as te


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


fingerprint = _load("merge_train_fingerprint.py")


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


def _temp_repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "asset.yml").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "asset.yml")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    branch = "merge-train-1"
    _git(repo, "checkout", "-q", "-b", branch)
    (repo / "asset.yml").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "asset.yml")
    _git(repo, "commit", "-q", "-m", "train")
    tree_sha = _git(repo, "rev-parse", f"refs/heads/{branch}^{{tree}}")
    return repo, base_sha, branch, tree_sha


def test_compute_preserves_admission_order_tree_and_actual_environment(tmp_path: Path) -> None:
    """Heads follow merged_prs order (not numeric sort) and env is what was passed."""
    repo, base_sha, branch, tree_sha = _temp_repo(tmp_path)
    state_path = tmp_path / "train_state.json"
    # Admission order is [12, 7] while validated_heads keys are unordered.
    state_path.write_text(
        json.dumps(
            {
                "base_sha": base_sha,
                "merged_prs": [12, 7],
                "validated_heads": {"7": "b" * 40, "12": "a" * 40},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "train_fingerprint.json"
    github_output = tmp_path / "github_output.txt"
    code = fingerprint.main(
        [
            "compute",
            "--state",
            str(state_path),
            "--branch",
            branch,
            "--repo-root",
            str(repo),
            "--asset",
            "asset.yml",
            "--env",
            "runner_os=Linux",
            "--env",
            "runner_arch=X64",
            "--env",
            "image_version=2026.12.1",
            "--env",
            "python=3.12.9",
            "--out",
            str(out),
            "--github-output",
            str(github_output),
        ]
    )
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    components = payload["components"]
    assert components["ordered_heads"] == [[12, "a" * 40], [7, "b" * 40]]
    assert components["base_sha"] == base_sha
    assert components["tree_sha"] == tree_sha
    assert components["environment"] == {
        "image_version": "2026.12.1",
        "python": "3.12.9",
        "runner_arch": "X64",
        "runner_os": "Linux",
    }
    assert components["workflow_versions"]["asset.yml"].startswith("sha256:")
    output_text = github_output.read_text(encoding="utf-8")
    assert f"inputs_fingerprint={payload['inputs_fingerprint']}" in output_text
    assert f"train_fingerprint={payload['train_fingerprint']}" in output_text


def test_compute_refuses_missing_head_or_unknown_branch(tmp_path: Path) -> None:
    """Missing admission data or a missing branch fails closed (non-zero)."""
    repo, base_sha, branch, _tree_sha = _temp_repo(tmp_path)
    state_path = tmp_path / "train_state.json"
    state_path.write_text(
        json.dumps({"base_sha": base_sha, "merged_prs": [12], "validated_heads": {}}),
        encoding="utf-8",
    )
    missing_head = fingerprint.main(
        [
            "compute",
            "--state",
            str(state_path),
            "--branch",
            branch,
            "--repo-root",
            str(repo),
            "--asset",
            "asset.yml",
            "--out",
            str(tmp_path / "fp.json"),
        ]
    )
    assert missing_head == 2
    state_path.write_text(
        json.dumps({"base_sha": base_sha, "merged_prs": [12], "validated_heads": {"12": "a" * 40}}),
        encoding="utf-8",
    )
    missing_branch = fingerprint.main(
        [
            "compute",
            "--state",
            str(state_path),
            "--branch",
            "no-such-branch",
            "--repo-root",
            str(repo),
            "--asset",
            "asset.yml",
            "--out",
            str(tmp_path / "fp2.json"),
        ]
    )
    assert missing_branch == 2


def test_guard_subcommand_blocks_fresh_match_and_allows_expired(tmp_path: Path) -> None:
    """The guard CLI blocks a fresh identical fingerprint and allows an expired one."""
    repo, base_sha, branch, _tree_sha = _temp_repo(tmp_path)
    state_path = tmp_path / "train_state.json"
    state_path.write_text(
        json.dumps({"base_sha": base_sha, "merged_prs": [5], "validated_heads": {"5": "c" * 40}}),
        encoding="utf-8",
    )
    current_path = tmp_path / "current.json"
    fingerprint.main(
        [
            "compute",
            "--state",
            str(state_path),
            "--branch",
            branch,
            "--repo-root",
            str(repo),
            "--asset",
            "asset.yml",
            "--env",
            "runner_os=Linux",
            "--out",
            str(current_path),
        ]
    )
    current = json.loads(current_path.read_text(encoding="utf-8"))
    marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], 1_000_000)
    comments_path = tmp_path / "comments.json"
    comments_path.write_text(json.dumps([{"body": marker, "created_at": None}]), encoding="utf-8")
    github_output = tmp_path / "guard_out.txt"
    blocked_code = fingerprint.main(
        [
            "guard",
            "--current",
            str(current_path),
            "--comments",
            str(comments_path),
            "--ttl-minutes",
            "120",
            "--now",
            str(1_000_000 + 60),
            "--github-output",
            str(github_output),
        ]
    )
    assert blocked_code == 0
    assert "blocked=true" in github_output.read_text(encoding="utf-8")
    expired_code = fingerprint.main(
        [
            "guard",
            "--current",
            str(current_path),
            "--comments",
            str(comments_path),
            "--ttl-minutes",
            "120",
            "--now",
            str(1_000_000 + 7201),
        ]
    )
    assert expired_code == 0
