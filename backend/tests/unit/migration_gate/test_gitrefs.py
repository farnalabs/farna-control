"""Unit coverage for the git release/ref resolution (FAR-3138).

A throwaway real git repository proves the happy paths; monkeypatched failures
pin each GateError/SystemExit branch.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from farna.migration_gate import gitrefs
from farna.migration_gate.model import GateError


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=30)  # noqa: S603, S607


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    migrations = tmp_path / gitrefs.MIGRATIONS_DIR
    migrations.mkdir(parents=True)
    _run_git(tmp_path, "init")
    _run_git(tmp_path, "config", "user.email", "test@example.com")
    _run_git(tmp_path, "config", "user.name", "Test")
    _run_git(tmp_path, "config", "commit.gpgsign", "false")
    (migrations / "0001_base.py").write_text("revision = '0001_base'\n", encoding="utf-8")
    _run_git(tmp_path, "add", ".")
    _run_git(tmp_path, "commit", "-m", "base")
    _run_git(tmp_path, "tag", "bundle-v0.1.0")
    (migrations / "0002_new.py").write_text("revision = '0002_new'\n", encoding="utf-8")
    _run_git(tmp_path, "add", ".")
    _run_git(tmp_path, "commit", "-m", "new")
    _run_git(tmp_path, "tag", "bundle-v0.1.1")
    monkeypatch.setattr(gitrefs, "REPO_ROOT", tmp_path)
    return tmp_path


def _failed() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["git"], returncode=1, stdout="", stderr="boom")


def test_release_tags_and_versions(repo: Path) -> None:
    assert gitrefs.release_tags() == ["bundle-v0.1.0", "bundle-v0.1.1"]
    assert gitrefs.release_versions() == ("0.1.0", "0.1.1")


def test_resolve_base_ref_returns_the_newest_ancestor(repo: Path) -> None:
    assert gitrefs.resolve_base_ref("HEAD") == "bundle-v0.1.1"


def test_added_migration_files_returns_only_added_paths(repo: Path) -> None:
    added = gitrefs.added_migration_files("bundle-v0.1.0", "bundle-v0.1.1")
    assert added == [f"{gitrefs.MIGRATIONS_DIR}/0002_new.py"]


def test_materialise_from_ref_writes_the_head_blob(repo: Path, tmp_path: Path) -> None:
    destination = tmp_path / "staged.py"
    gitrefs.materialise_from_ref("bundle-v0.1.1", f"{gitrefs.MIGRATIONS_DIR}/0002_new.py", destination)
    assert "0002_new" in destination.read_text(encoding="utf-8")


def test_verify_ref_returns_a_sha_and_rejects_an_unknown_ref(repo: Path) -> None:
    sha = gitrefs.verify_ref("HEAD")
    assert len(sha) == 40
    with pytest.raises(GateError):
        gitrefs.verify_ref("does-not-exist")


def test_tag_version_rejects_a_non_tag() -> None:
    with pytest.raises(GateError):
        gitrefs._tag_version("not-a-tag")
    with pytest.raises(SystemExit):
        gitrefs._tag_key("not-a-tag")


def test_resolve_base_ref_reports_git_and_ancestry_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitrefs, "_git", lambda *args: _failed())
    with pytest.raises(GateError):
        gitrefs.resolve_base_ref("HEAD")

    def _only_tags_fail_merge_base(*args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == "tag":
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="bundle-v0.1.0\n", stderr="")
        return _failed()

    monkeypatch.setattr(gitrefs, "_git", _only_tags_fail_merge_base)
    with pytest.raises(GateError, match="ancestor"):
        gitrefs.resolve_base_ref("HEAD")


def test_resolve_base_ref_reports_no_published_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="not-a-release\n", stderr="")
    monkeypatch.setattr(gitrefs, "_git", lambda *args: empty)
    with pytest.raises(GateError, match="no published release tag"):
        gitrefs.resolve_base_ref("HEAD")


def test_added_migration_files_skips_non_added_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = ["D\told.py", "A\tnew.py", "A\t"]
    result = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="\n".join(payload), stderr="")
    monkeypatch.setattr(gitrefs, "_git", lambda *args: result)
    assert gitrefs.added_migration_files("a", "b") == ["new.py"]


def test_git_failures_raise_gate_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(gitrefs, "_git", lambda *args: _failed())
    with pytest.raises(GateError):
        gitrefs.added_migration_files("a", "b")
    with pytest.raises(GateError):
        gitrefs.materialise_from_ref("head", "path.py", tmp_path / "x.py")


def test_release_tags_reports_a_git_failure_and_missing_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitrefs.subprocess, "run", lambda *a, **k: _failed())
    with pytest.raises(SystemExit):
        gitrefs.release_tags()

    empty = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
    monkeypatch.setattr(gitrefs.subprocess, "run", lambda *a, **k: empty)
    with pytest.raises(SystemExit):
        gitrefs.release_tags()
