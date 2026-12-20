"""Executable tests for restricted batch repair patch publication (FAR-3475).

Covers the trusted-workflow publication contract:

* only a patch-only, explicitly bound, non-stale repair result may apply to the
  exact reserved batch branch and exact candidate head;
* forbidden agent actions/authority fields and gate/queue-enforcement or test
  deletion patches are refused (the repair agent cannot push, commit, approve
  or merge);
* the trusted module applies ONE fix commit (parent == candidate, authored by
  the merge bot) and pushes with a lease; stale results leave branch/state
  untouched;
* the durable manifest records the repair proof and new batch head.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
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


publication = _load("batch_repair_publication.py")
batch_state = _load("batch_state.py")
batch_repair = _load("batch_repair.py")

BASE_SHA = "a" * 40
CANDIDATE_SHA = "b" * 40
REPAIRED_HEAD = "c" * 40
COMPOSITION = "d" * 64
TARGET_PATH = "backend/src/farna/example.py"
PATCH_TEXT = f"diff --git a/{TARGET_PATH} b/{TARGET_PATH}\n--- a/{TARGET_PATH}\n+++ b/{TARGET_PATH}\n@@ -1,2 +1,3 @@\n value = 1\n value = 0\n+value = 2\n"


def _result(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "outputMode": "patch-only",
        "patch": PATCH_TEXT,
        "files": [TARGET_PATH],
        "actions": ["produce_patch", "run_tests"],
        "candidate_sha": CANDIDATE_SHA,
        "composition_fingerprint": COMPOSITION,
    }
    value.update(overrides)
    return value


def _batch(**overrides: Any) -> dict[str, Any]:
    batch: dict[str, Any] = {
        "batch_id": "batch-1",
        "status": "active",
        "base_sha": BASE_SHA,
        "batch_head": CANDIDATE_SHA,
        "repair_commit": None,
        "sources": [{"number": 101, "head_sha": "e" * 40, "squash_commit": None, "state": "validating"}],
        "validation_attempts": [{"attempt_key": "run-1", "head_sha": CANDIDATE_SHA, "outcome": "started"}],
        "approval": None,
        "landing_commit": None,
        "reason": "",
        "authority_transfer": None,
        "late_events": [],
    }
    batch.update(overrides)
    return batch


def _validate(result: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "batch_id": "batch-1",
        "batch": _batch(),
        "batch_branch_ref": batch_state.batch_branch_name("batch-1"),
        "remote_branch_head": CANDIDATE_SHA,
        "expected_candidate_sha": CANDIDATE_SHA,
        "expected_composition_fingerprint": COMPOSITION,
    }
    kwargs.update(overrides)
    return publication.validate_publication_request(result, **kwargs)


# --- pure validation contract -------------------------------------------------


def test_valid_patch_only_result_plans_exact_restricted_publication() -> None:
    plan = _validate(_result())
    assert plan["batch_id"] == "batch-1"
    assert plan["batch_branch_ref"] == batch_state.batch_branch_name("batch-1")
    assert plan["candidate_sha"] == CANDIDATE_SHA
    assert plan["composition_fingerprint"] == COMPOSITION
    assert plan["files"] == [TARGET_PATH]
    assert plan["patch_sha256"] == hashlib.sha256(PATCH_TEXT.encode("utf-8")).hexdigest()
    assert plan["actions"] == ["produce_patch", "run_tests"]


@pytest.mark.parametrize(
    "action",
    ["push", "git_push", "commit", "git_commit", "approve", "approve_pr", "merge", "merge_pr", "force_push", "create_pr"],
    ids=lambda action: action,
)
def test_publication_refuses_every_forbidden_agent_action(action: str) -> None:
    with pytest.raises(publication.RepairPublicationError, match="forbidden repair action"):
        _validate(_result(actions=[action]))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reviewer", "farna-reviewbot"),
        ("reviewer_decision", "approved"),
        ("approval", {"approver": "farna-reviewbot"}),
        ("commit_sha", REPAIRED_HEAD),
        ("pushed", True),
        ("merged", True),
        ("publisher", "modulo-merge-bot"),
    ],
)
def test_publication_refuses_repair_agent_authority_claims(field: str, value: object) -> None:
    with pytest.raises(publication.RepairPublicationError, match="may not carry publication/review/merge authority"):
        _validate(_result(**{field: value}))


def test_publication_refuses_unbound_or_stale_result() -> None:
    missing_candidate = _result()
    missing_candidate.pop("candidate_sha")
    with pytest.raises(publication.RepairPublicationError, match="stale repair result"):
        _validate(missing_candidate)
    missing_composition = _result()
    missing_composition.pop("composition_fingerprint")
    with pytest.raises(publication.RepairPublicationError, match="stale repair result"):
        _validate(missing_composition)
    with pytest.raises(publication.RepairPublicationError, match="stale repair output"):
        _validate(_result(candidate_sha="9" * 40))
    with pytest.raises(publication.RepairPublicationError, match="stale repair output"):
        _validate(_result(composition_fingerprint="9" * 64))
    with pytest.raises(publication.RepairPublicationError, match="stale repair result"):
        _validate(_result(batch_id="other-batch"))


def test_publication_refuses_stale_composition_head_branch_or_base() -> None:
    with pytest.raises(publication.RepairPublicationError, match="durable batch head"):
        _validate(_result(), batch=_batch(batch_head="8" * 40))
    with pytest.raises(publication.RepairPublicationError, match="remote batch branch"):
        _validate(_result(), remote_branch_head="8" * 40)
    with pytest.raises(publication.RepairPublicationError, match="exact batch branch"):
        _validate(_result(), batch_branch_ref="merge-train-other")
    with pytest.raises(publication.RepairPublicationError, match="stale batch base"):
        _validate(_result(), expected_base_sha="8" * 40)
    with pytest.raises(publication.RepairPublicationError, match="exact batch branch"):
        _validate(_result(), batch_branch_ref="feature/not-a-batch")


@pytest.mark.parametrize("status", ["parked", "landed", "aborted", "uncertain"])
def test_publication_refuses_inactive_batches(status: str) -> None:
    with pytest.raises(publication.RepairPublicationError, match="refusing repair publication"):
        _validate(_result(), batch=_batch(status=status))


def test_publication_refuses_second_repair_cycle_and_transferred_authority() -> None:
    with pytest.raises(publication.RepairPublicationError, match="single repair cycle"):
        _validate(_result(), batch=_batch(repair_commit=REPAIRED_HEAD))
    with pytest.raises(publication.RepairPublicationError, match="already transferred authority"):
        _validate(
            _result(),
            batch=_batch(authority_transfer={"batch_head": CANDIDATE_SHA, "transferred_at": "2026-12-19T12:00:00Z", "sources": []}),
        )


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/merge-queue.yml",
        ".github/scripts/batch_state.py",
        ".github/scripts/merge_train_triage.py",
        "scripts/run_coverage_gate.py",
        ".semgrep/rule.yml",
    ],
)
def test_publication_refuses_gate_or_queue_enforcement_patch_paths(path: str) -> None:
    patch = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
    with pytest.raises(publication.RepairPublicationError):
        _validate(_result(patch=patch, files=[path]))


def test_publication_refuses_undeclared_files_and_test_deletion() -> None:
    with pytest.raises(publication.RepairPublicationError, match="undeclared file"):
        _validate(_result(files=["backend/src/farna/other.py"]))
    declared_missing = _result()
    declared_missing["files"] = [TARGET_PATH, "backend/src/farna/extra.py"]
    with pytest.raises(publication.RepairPublicationError, match="absent from the patch"):
        _validate(declared_missing)
    test_path = "backend/tests/unit/test_example.py"
    deletion = f"diff --git a/{test_path} b/{test_path}\ndeleted file mode 100644\n--- a/{test_path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-def test_example():\n-    assert True\n"
    with pytest.raises(publication.RepairPublicationError, match="may not delete test file"):
        _validate(_result(patch=deletion, files=[test_path]))


def test_publication_refuses_renaming_a_test_file_and_allows_editing_one() -> None:
    test_path = "backend/tests/unit/test_example.py"
    target_path = "backend/src/farna/test_moved.py"
    pure_rename = f"diff --git a/{test_path} b/{target_path}\nsimilarity index 100%\nrename from {test_path}\nrename to {target_path}\n"
    with pytest.raises(publication.RepairPublicationError, match="may not rename test file"):
        _validate(_result(patch=pure_rename, files=[test_path, target_path]))
    modified_rename = f"diff --git a/{test_path} b/{target_path}\nsimilarity index 80%\nrename from {test_path}\nrename to {target_path}\n--- a/{test_path}\n+++ b/{target_path}\n@@ -1,2 +1,2 @@\n-def test_example():\n-    assert True\n+def moved_helper():\n+    return True\n"
    with pytest.raises(publication.RepairPublicationError, match="may not rename test file"):
        _validate(_result(patch=modified_rename, files=[test_path, target_path]))
    handcrafted_delete = f"diff --git a/{test_path} b/{test_path}\n--- a/{test_path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-def test_example():\n-    assert True\n"
    with pytest.raises(publication.RepairPublicationError, match="may not delete test file"):
        _validate(_result(patch=handcrafted_delete, files=[test_path]))
    test_edit = f"diff --git a/{test_path} b/{test_path}\n--- a/{test_path}\n+++ b/{test_path}\n@@ -1 +1 @@\n-assert True\n+assert 1 == 1\n"
    plan = _validate(_result(patch=test_edit, files=[test_path]))
    assert plan["files"] == [test_path]


def test_publication_refuses_empty_or_non_patch_result() -> None:
    with pytest.raises(publication.RepairPublicationError, match="repair output is not patch-only"):
        _validate(_result(outputMode="commit"))
    empty = _result()
    empty.pop("patch")
    with pytest.raises(publication.RepairPublicationError, match="carries no patch"):
        _validate(empty)
    patch_path_only = _result(patch_path="/tmp/result.patch")
    patch_path_only.pop("patch")
    with pytest.raises(publication.RepairPublicationError, match="inline patch"):
        _validate(patch_path_only)


# --- end-to-end git publication ----------------------------------------------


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


def _repo_with_batch_branch(tmp_path: Path) -> tuple[Path, Path, str, str]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "backend" / "src" / "farna").mkdir(parents=True)
    target = repo / TARGET_PATH
    target.write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", TARGET_PATH)
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "push", "-q", "-u", "origin", "main")
    base_sha = _git(repo, "rev-parse", "HEAD")
    branch = batch_state.batch_branch_name("batch-1")
    _git(repo, "checkout", "-q", "-B", branch, base_sha)
    target.write_text("value = 1\nvalue = 0\n", encoding="utf-8")
    _git(repo, "add", TARGET_PATH)
    _git(repo, "commit", "-q", "-m", "squash! Merge PR #101")
    candidate = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    _git(repo, "checkout", "-q", "main")
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(state, "batch-1", base_sha=base_sha, sources=[{"number": 101, "head_sha": "e" * 40}])
    batch_state.record_validation_attempt(state, "batch-1", "run-1", outcome="started", head_sha=candidate)
    batch_state.write_state_to_git(
        repo,
        remote="origin",
        branch="merge-train-state",
        path_in_branch="batch_state.json",
        manifest=state,
        expected_ref="",
        message="seed batch state",
    )
    return repo, remote, base_sha, candidate


def _publication_kwargs(tmp_path: Path, repo: Path, candidate: str, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "batch_id": "batch-1",
        "result": _result(candidate_sha=candidate),
        "composition_fingerprint": COMPOSITION,
        "candidate_sha": candidate,
        "state_path": tmp_path / "state.json",
        "ref_path": tmp_path / "state.ref",
        "repo_root": repo,
        "remote": "origin",
        "state_branch": "merge-train-state",
        "path_in_branch": "batch_state.json",
        "applied_at": "2026-12-19T12:00:00Z",
    }
    kwargs.update(overrides)
    return kwargs


def test_trusted_publication_applies_one_fix_commit_and_records_proof(tmp_path: Path) -> None:
    repo, _remote, base_sha, candidate = _repo_with_batch_branch(tmp_path)
    result = publication.publish_repair(**_publication_kwargs(tmp_path, repo, candidate))
    repaired_head = result["repaired_head"]
    assert repaired_head != candidate
    assert result["repair_commit"] == repaired_head
    assert result["candidate_sha"] == candidate
    assert result["batch_branch_ref"] == batch_state.batch_branch_name("batch-1")
    branch = result["batch_branch_ref"]
    remote_head = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0]
    assert remote_head == repaired_head
    assert _git(repo, "rev-parse", f"{repaired_head}^") == candidate
    assert _git(repo, "rev-list", "--count", f"{candidate}..{repaired_head}") == "1"
    assert _git(repo, "log", "-1", "--format=%an", repaired_head) == "modulo-merge-bot"
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"]["batch-1"]
    assert batch["repair_commit"] == repaired_head
    assert batch["batch_head"] == repaired_head
    assert batch["repair_proof"]["candidate_sha"] == candidate
    assert batch["repair_proof"]["base_sha"] == base_sha
    assert batch["repair_proof"]["composition_fingerprint"] == COMPOSITION
    assert batch["repair_proof"]["files"] == [TARGET_PATH]
    assert batch["repair_proof"]["patch_sha256"] == hashlib.sha256(PATCH_TEXT.encode("utf-8")).hexdigest()
    assert batch["repair_proof"]["published_by"] == "modulo-merge-bot"
    assert batch["reviewer_decision"] is None
    assert batch["repair_validation"] is None


def test_publication_recovers_after_state_write_failure_without_duplicate_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, _base_sha, candidate = _repo_with_batch_branch(tmp_path)
    branch = batch_state.batch_branch_name("batch-1")
    real_write_state = publication.batch_state.write_state_to_git
    attempts = {"count": 0}

    def flaky_write_state(*args: Any, **kwargs: Any) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise publication.batch_state.BatchStateError("simulated state branch lease failure")
        return real_write_state(*args, **kwargs)

    monkeypatch.setattr(publication.batch_state, "write_state_to_git", flaky_write_state)
    kwargs = _publication_kwargs(tmp_path, repo, candidate)
    with pytest.raises(publication.batch_state.BatchStateError, match="simulated state branch lease failure"):
        publication.publish_repair(**kwargs)
    pushed_head = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0]
    assert pushed_head != candidate
    pending_manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    pending_batch = pending_manifest["batches"]["batch-1"]
    assert pending_batch["repair_commit"] is None
    assert pending_batch["batch_head"] == candidate
    # A retry with a different patch cannot adopt the already-pushed repair
    # commit and must not create a duplicate commit.
    other_patch = PATCH_TEXT.replace("value = 2", "value = 3")
    with pytest.raises(publication.RepairPublicationError, match="remote batch branch"):
        publication.publish_repair(**{**kwargs, "result": _result(candidate_sha=candidate, patch=other_patch)})
    assert _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0] == pushed_head
    # Retrying the same plan adopts the already-pushed repair commit.
    result = publication.publish_repair(**kwargs)
    assert result["repaired_head"] == pushed_head
    assert result["repair_commit"] == pushed_head
    assert _git(repo, "rev-list", "--count", f"{candidate}..{pushed_head}") == "1"
    assert _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0] == pushed_head
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    proof = manifest["batches"]["batch-1"]["repair_proof"]
    assert proof["repaired_head"] == pushed_head
    assert proof["candidate_sha"] == candidate
    assert manifest["batches"]["batch-1"]["repair_commit"] == pushed_head


def test_stale_or_forbidden_repair_leaves_branch_and_state_untouched(tmp_path: Path) -> None:
    repo, _remote, _base_sha, candidate = _repo_with_batch_branch(tmp_path)
    branch = batch_state.batch_branch_name("batch-1")
    before_manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    stale = _publication_kwargs(tmp_path, repo, candidate, candidate_sha="8" * 40)
    stale["result"] = _result(candidate_sha=candidate)
    with pytest.raises(publication.RepairPublicationError):
        publication.publish_repair(**stale)
    forbidden = _publication_kwargs(tmp_path, repo, candidate)
    forbidden["result"] = _result(candidate_sha=candidate, actions=["git_push"])
    with pytest.raises(publication.RepairPublicationError, match="forbidden repair action"):
        publication.publish_repair(**forbidden)
    pushed = _publication_kwargs(tmp_path, repo, candidate)
    pushed["result"] = _result(candidate_sha=candidate, reviewer="farna-reviewbot")
    with pytest.raises(publication.RepairPublicationError, match="authority"):
        publication.publish_repair(**pushed)
    remote_head = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0]
    assert remote_head == candidate
    after_manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert after_manifest == before_manifest


def test_publication_refuses_when_remote_branch_head_diverged_from_batch_state(tmp_path: Path) -> None:
    repo, _remote, _base_sha, candidate = _repo_with_batch_branch(tmp_path)
    branch = batch_state.batch_branch_name("batch-1")
    _git(repo, "checkout", "-q", "-B", branch, candidate)
    (repo / TARGET_PATH).write_text("value = 1\nvalue = 0\nlate = True\n", encoding="utf-8")
    _git(repo, "add", TARGET_PATH)
    _git(repo, "commit", "-q", "-m", "late push beyond durable batch head")
    moved = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    _git(repo, "checkout", "-q", "main")
    assert moved != candidate
    with pytest.raises(publication.RepairPublicationError, match="remote batch branch"):
        publication.publish_repair(**_publication_kwargs(tmp_path, repo, candidate))


def test_cli_publish_writes_outputs_and_refuses_on_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _remote, _base_sha, candidate = _repo_with_batch_branch(tmp_path)
    result_path = tmp_path / "result.json"
    result_path.write_text(json.dumps(_result(candidate_sha=candidate)), encoding="utf-8")
    out = tmp_path / "output.txt"
    rc = publication.main(
        [
            "publish",
            "--state",
            str(tmp_path / "cli-state.json"),
            "--ref-file",
            str(tmp_path / "cli-state.ref"),
            "--repo-root",
            str(repo),
            "--batch-id",
            "batch-1",
            "--result",
            str(result_path),
            "--composition-fingerprint",
            COMPOSITION,
            "--candidate-sha",
            candidate,
            "--github-output",
            str(out),
        ]
    )
    assert rc == 0
    output_text = out.read_text(encoding="utf-8")
    assert "repaired_head=" in output_text
    assert "repair_commit=" in output_text
    assert "batch_branch_ref=" in output_text
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["batch_id"] == "batch-1"
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    repo2, _remote2, _base2, candidate2 = _repo_with_batch_branch(second_dir)
    bad = second_dir / "bad.json"
    bad.write_text(json.dumps(_result(candidate_sha=candidate2, actions=["merge"])), encoding="utf-8")
    rc_bad = publication.main(
        [
            "publish",
            "--state",
            str(second_dir / "cli-state2.json"),
            "--ref-file",
            str(second_dir / "cli-state2.ref"),
            "--repo-root",
            str(repo2),
            "--batch-id",
            "batch-1",
            "--result",
            str(bad),
            "--composition-fingerprint",
            COMPOSITION,
            "--candidate-sha",
            candidate2,
        ]
    )
    assert rc_bad == 1
    assert "forbidden repair action" in capsys.readouterr().err


def test_publication_aliases_and_unreadable_result_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(publication.RepairPublicationError, match="unreadable"):
        publication._load_result(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(publication.RepairPublicationError, match="not a JSON object"):
        publication._load_result(bad)
    with pytest.raises(publication.RepairPublicationError, match="missing"):
        publication._load_result("")
    assert callable(publication.publish_repair_patch)
    with pytest.raises(publication.RepairPublicationError, match="patch is empty"):
        publication._validate_patch_text("   ", [TARGET_PATH])
    with pytest.raises(publication.RepairPublicationError, match="binary hunks"):
        publication._validate_patch_text("diff --git a/x b/x\nGIT binary patch\n", [TARGET_PATH])
    with pytest.raises(publication.RepairPublicationError, match="no unified diff paths"):
        publication._validate_patch_text("not a diff", [TARGET_PATH])


def test_publication_review_contract_keeps_patch_only_positive_actions() -> None:
    reviewed = batch_repair.review_repair_output(_result(), expected_candidate_sha=CANDIDATE_SHA, expected_composition_fingerprint=COMPOSITION)
    assert reviewed["accepted"] is True
    assert reviewed["files"] == [TARGET_PATH]
