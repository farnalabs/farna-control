"""Executable tests for .github/scripts/batch_pr.py (FAR-3471).

Covers the temporary batch PR lifecycle:

* creation tied to a durable active reservation, idempotent re-run and crash
  recovery by adopting an already-open machine-authored PR;
* machine-identity + manifest verification for reserved batch PRs;
* one squash commit per reserved source on the batch branch (missing, extra,
  duplicate, out-of-order and malformed commits rejected);
* generated metadata with no closing-keyword syntax or copied source prose;
* reserved batch PR exclusion from admission and from being reserved again;
* idempotent cleanup on landing or confirmed abort;
* fail-closed handling of unknown, malformed, partial or inconsistent state
  with zero destructive side effects.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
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


batch_pr = _load("batch_pr.py")
batch_state = _load("batch_state.py")
eligibility = _load("merge_train_eligibility.py")
admit = _load("merge_train_admit.py")


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github" / "scripts" / "batch_pr.py").exists():
            return parent
    raise RuntimeError("Could not find repo root")


def _sha(char: str) -> str:
    return char * 40


BASE = _sha("b")
S1 = _sha("1")
S2 = _sha("2")
HEAD = _sha("a")
LANDING = _sha("e")
REPO = "owner/name"
BRANCH = "merge-train-batch-1"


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


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path, str]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir(parents=True)
    repo.mkdir(parents=True)
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote, _git(repo, "rev-parse", "HEAD")


def _reserved_state(base_sha: str, numbers: tuple[int, ...] = (101, 102)) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    sources = [{"number": number, "head_sha": f"{index + 1:040x}"} for index, number in enumerate(numbers)]
    batch_state.reserve_sources(state, "batch-1", base_sha=base_sha, sources=sources)
    return state


def _make_batch_branch(repo: Path, *, base_sha: str, numbers: tuple[int, ...] = (101, 102), branch: str = BRANCH) -> str:
    _git(repo, "checkout", "-q", "-B", branch, base_sha)
    for number in numbers:
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"squash! Merge PR #{number}")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    _git(repo, "checkout", "-q", base_sha)
    return head


def _seed_state(repo: Path, state: dict[str, Any]) -> None:
    batch_state.write_state_to_git(
        repo,
        remote="origin",
        branch="merge-train-state",
        path_in_branch="batch_state.json",
        manifest=state,
        expected_ref="",
        message="seed durable batch state",
    )


def _pull_json(pull: dict[str, Any]) -> str:
    if pull.get("missing"):
        raise batch_pr.BatchPrError("gh api repos/owner/name/pulls/404 exited 1: HTTP 404: Not Found")
    return json.dumps(
        {
            "number": pull["number"],
            "state": pull["state"],
            "user": {"login": pull["author_login"]},
            "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]},
            "base": {"ref": pull["base_ref"]},
            "body": pull.get("body", ""),
        }
    )


class FakeGh:
    """In-memory stand-in for the ``gh`` calls batch_pr makes."""

    def __init__(self, *, head_sha: str = HEAD) -> None:
        self.pulls: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, ...]] = []
        self.create_fields: list[dict[str, str]] = []
        self.close_calls: list[int] = []
        self.next_number = 900
        self.default_head_sha = head_sha

    def add_pull(
        self,
        number: int,
        *,
        state: str = "open",
        author_login: str = "github-actions[bot]",
        head_ref: str = BRANCH,
        head_sha: str | None = None,
        base_ref: str = "main",
        body: str = "",
    ) -> None:
        self.pulls[number] = {
            "number": number,
            "state": state,
            "author_login": author_login,
            "head_ref": head_ref,
            "head_sha": self.default_head_sha if head_sha is None else head_sha,
            "base_ref": base_ref,
            "body": body,
        }

    def __call__(self, *args: str) -> str:
        self.calls.append(tuple(args))
        if args[0] == "api":
            return self._api(list(args[1:]))
        if args[0] == "pr" and args[1] == "close":
            number = int(args[2])
            self.close_calls.append(number)
            if number in self.pulls:
                self.pulls[number]["state"] = "closed"
            return ""
        raise AssertionError(f"unexpected gh call: {args!r}")

    def _api(self, args: list[str]) -> str:
        if len(args) >= 3 and args[0] == "-X" and args[1] == "POST":
            endpoint = args[2]
            fields: dict[str, str] = {}
            rest = args[3:]
            for index, token in enumerate(rest):
                if token == "-f" and index + 1 < len(rest):
                    key, _, value = rest[index + 1].partition("=")
                    fields[key] = value
            assert endpoint == f"repos/{REPO}/pulls"
            self.create_fields.append(fields)
            number = self.next_number
            self.next_number += 1
            self.add_pull(
                number,
                head_ref=fields["head"],
                head_sha=self.default_head_sha,
                body=fields.get("body", ""),
            )
            return json.dumps({"number": number})
        endpoint = args[0]
        if "?" in endpoint:
            assert endpoint.startswith(f"repos/{REPO}/pulls?")
            branch = endpoint.split("head=owner:", 1)[1]
            matches = [pull for pull in self.pulls.values() if pull["state"] == "open" and pull["head_ref"] == branch]
            return json.dumps([{"number": pull["number"], "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]}} for pull in matches])
        prefix = f"repos/{REPO}/pulls/"
        assert endpoint.startswith(prefix)
        number = int(endpoint.removeprefix(prefix))
        if number not in self.pulls:
            return _pull_json({"missing": True})
        return _pull_json(self.pulls[number])


def _ensure(tmp_path: Path, repo: Path, fake: FakeGh, *, branch_ref: str = BRANCH, batch_id: str = "batch-1") -> dict[str, Any]:
    return batch_pr.ensure_batch_pr(
        repo=REPO,
        batch_id=batch_id,
        branch_ref=branch_ref,
        state_path=tmp_path / "state.json",
        ref_path=tmp_path / "state.ref",
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
    )


def _cleanup(tmp_path: Path, repo: Path, fake: FakeGh, *, batch_id: str = "batch-1") -> dict[str, Any]:
    return batch_pr.cleanup_batch_pr(
        repo=REPO,
        batch_id=batch_id,
        state_path=tmp_path / "state.json",
        ref_path=tmp_path / "state.ref",
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
    )


def _landed_state(base_sha: str, *, head: str, number: int = 900, artifact_status: str | None = None) -> dict[str, Any]:
    state = _reserved_state(base_sha)
    batch_state.register_artefact(state, number, head_sha=head, batch_id="batch-1")
    if artifact_status == batch_state.ARTEFACT_ABANDONED:
        batch_state.abandon_artefact(state, number, reason="already abandoned")
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=head)
    batch_state.record_landing(state, "batch-1", landing_commit=LANDING, approver="merge-queue")
    return state


def _aborted_state(base_sha: str, *, head: str, number: int = 900) -> dict[str, Any]:
    state = _reserved_state(base_sha)
    batch_state.register_artefact(state, number, head_sha=head, batch_id="batch-1")
    batch_state.abort_batch(state, "batch-1", confirmed=True, reason="operator confirmed abort")
    return state


# --- metadata / closing keywords --------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Closes #101",
        "fixes https://github.com/owner/name/issues/3",
        "Resolve: owner/name#44",
        "closed #9",
    ],
)
def test_closing_keyword_problem_detects_closing_syntax(text: str) -> None:
    assert batch_pr.closing_keyword_problem(text) is not None


def test_generated_metadata_has_no_closing_keywords_or_source_prose() -> None:
    metadata = batch_pr.build_batch_pr_metadata(
        batch_id="batch-1",
        source_numbers=[101, 102],
        head_sha=HEAD,
        base_sha=BASE,
    )
    combined = f"{metadata['title']}\n{metadata['body']}"
    assert batch_pr.closing_keyword_problem(combined) is None
    assert "Merge train batch batch-1" in metadata["title"]
    assert "#101" in metadata["body"]
    assert "#102" in metadata["body"]
    for token in ("closes", "fixes", "resolves"):
        assert token not in combined.lower()


def test_generated_metadata_rejects_duplicate_or_empty_sources() -> None:
    with pytest.raises(batch_pr.BatchPrError):
        batch_pr.build_batch_pr_metadata(batch_id="batch-1", source_numbers=[101, 101], head_sha=HEAD, base_sha=BASE)
    with pytest.raises(batch_pr.BatchPrError):
        batch_pr.build_batch_pr_metadata(batch_id="batch-1", source_numbers=[], head_sha=HEAD, base_sha=BASE)


def test_extract_proves_refs_ignores_documentation_and_off_diff_modules() -> None:
    body = (
        "Some prose\n"
        "```\nProves: backend/tests/unit/test_fenced.py::test_x\n```\n"
        "<!-- Proves: backend/tests/unit/test_commented.py::test_y -->\n"
        "Proves: backend/tests/unit/test_app.py::test_ok\n"
        "- Proves: `backend/tests/unit/test_app.py::test_ok`\n"
        "Proves: backend/tests/unit/test_app.py::test_a, backend/tests/unit/test_app.py::test_b\n"
        "Proves: backend/tests/unit/test_untouched.py::test_z\n"
    )
    refs = batch_pr.extract_proves_refs(
        body,
        changed_files=["backend/tests/unit/test_app.py", "backend/src/app.py"],
    )
    assert refs == ["backend/tests/unit/test_app.py::test_ok"]


def test_build_batch_pr_metadata_carries_proves_refs() -> None:
    metadata = batch_pr.build_batch_pr_metadata(
        batch_id="batch-1",
        source_numbers=[101, 102],
        head_sha=HEAD,
        base_sha=BASE,
        proves_refs=["backend/tests/unit/test_app.py::test_ok"],
    )
    assert "Proves: backend/tests/unit/test_app.py::test_ok" in metadata["body"]
    assert batch_pr.closing_keyword_problem(f"{metadata['title']}\n{metadata['body']}") is None
    with pytest.raises(batch_pr.BatchPrError):
        batch_pr.build_batch_pr_metadata(
            batch_id="batch-1",
            source_numbers=[101],
            head_sha=HEAD,
            base_sha=BASE,
            proves_refs=["backend/tests/unit/test_app.py::test_a, backend/tests/unit/test_app.py::test_b"],
        )
    with pytest.raises(batch_pr.BatchPrError):
        batch_pr.build_batch_pr_metadata(
            batch_id="batch-1",
            source_numbers=[101],
            head_sha=HEAD,
            base_sha=BASE,
            proves_refs=["   "],
        )


def test_ensure_derives_batch_proves_refs_and_the_real_checker_accepts_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    _git(repo, "checkout", "-q", "-B", BRANCH, base_sha)
    src = repo / "backend" / "src"
    src.mkdir(parents=True)
    (src / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
    tests_dir = repo / "backend" / "tests" / "unit"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "backend/src/app.py", "backend/tests/unit/test_app.py")
    _git(repo, "commit", "-q", "-m", "squash! Merge PR #101")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "squash! Merge PR #102")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{BRANCH}:refs/heads/{BRANCH}")
    _git(repo, "checkout", "-q", base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh(head_sha=head)
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=S1, body="Proves: backend/tests/unit/test_app.py::test_ok\n")
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=S2, body="Docs only.")
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _ensure(tmp_path, repo, fake)
    assert result["created"] is True
    created_body = fake.create_fields[0]["body"]
    assert "Proves: backend/tests/unit/test_app.py::test_ok" in created_body
    assert batch_pr.closing_keyword_problem(created_body) is None

    # The real prove-the-fix checker accepts the generated batch body against
    # the actual combined diff (the source PR's proving test is in the diff).
    _git(repo, "checkout", "-q", head)
    body_file = repo / "batch_body.md"
    body_file.write_text(created_body, encoding="utf-8")
    changed_file = repo / "changed_files.txt"
    changed_file.write_text(_git(repo, "diff", "--name-only", f"{base_sha}...{head}") + "\n", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed argv against the real checker
        [
            sys.executable,
            str(_repo_root() / "scripts" / "run_check_prove_the_fix.py"),
            "--pr-body",
            str(body_file),
            "--changed-files",
            str(changed_file),
            "--repo-root",
            str(repo),
            "--base-ref",
            base_sha,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 proving test" in proc.stdout


# --- one commit per source --------------------------------------------------


def test_branch_commits_must_match_reserved_sources_one_for_one() -> None:
    good = ["squash! Merge PR #101", "squash! Merge PR #102"]
    assert not batch_pr.validate_branch_commits(base_sha=BASE, head_sha=HEAD, commit_subjects=good, source_numbers=[101, 102])
    missing = batch_pr.validate_branch_commits(base_sha=BASE, head_sha=HEAD, commit_subjects=good[:1], source_numbers=[101, 102])
    assert missing
    extra = batch_pr.validate_branch_commits(
        base_sha=BASE,
        head_sha=HEAD,
        commit_subjects=[*good, "squash! Merge PR #103"],
        source_numbers=[101, 102],
    )
    assert extra
    duplicate = batch_pr.validate_branch_commits(
        base_sha=BASE,
        head_sha=HEAD,
        commit_subjects=["squash! Merge PR #101", "squash! Merge PR #101"],
        source_numbers=[101, 102],
    )
    assert duplicate
    reordered = batch_pr.validate_branch_commits(
        base_sha=BASE,
        head_sha=HEAD,
        commit_subjects=["squash! Merge PR #102", "squash! Merge PR #101"],
        source_numbers=[101, 102],
    )
    assert reordered
    malformed = batch_pr.validate_branch_commits(
        base_sha=BASE,
        head_sha=HEAD,
        commit_subjects=["squash! Merge PR #101", "hand-written commit"],
        source_numbers=[101, 102],
    )
    assert malformed


# --- machine identity + manifest verification ------------------------------


def test_batch_artefact_verification_requires_machine_identity_and_manifest_match() -> None:
    state = _reserved_state(BASE)
    batch_state.register_artefact(state, 900, head_sha=HEAD, batch_id="batch-1")
    assert (
        batch_state.batch_artefact_problem(
            state,
            number=900,
            head_sha=HEAD,
            head_ref=BRANCH,
            author_login=batch_state.BATCH_PR_AUTHOR_LOGIN,
            base_ref="main",
        )
        is None
    )
    assert "not the machine identity" in str(batch_state.batch_artefact_problem(state, number=900, head_sha=HEAD, head_ref=BRANCH, author_login="someone", base_ref="main"))
    assert "does not match batch" in str(
        batch_state.batch_artefact_problem(
            state,
            number=900,
            head_sha=HEAD,
            head_ref="merge-train-other",
            author_login=batch_state.BATCH_PR_AUTHOR_LOGIN,
            base_ref="main",
        )
    )
    assert "does not match the durable manifest head" in str(
        batch_state.batch_artefact_problem(
            state,
            number=900,
            head_sha=_sha("f"),
            head_ref=BRANCH,
            author_login=batch_state.BATCH_PR_AUTHOR_LOGIN,
            base_ref="main",
        )
    )
    assert "not recorded" in str(
        batch_state.batch_artefact_problem(
            state,
            number=901,
            head_sha=HEAD,
            head_ref=BRANCH,
            author_login=batch_state.BATCH_PR_AUTHOR_LOGIN,
            base_ref="main",
        )
    )


def test_reserved_batch_pr_is_never_admitted_or_reserved_as_a_source(monkeypatch) -> None:
    state = _reserved_state(BASE)
    batch_state.register_artefact(state, 900, head_sha=HEAD, batch_id="batch-1")
    assert "batch-artefact" in str(batch_state.exclusion_reason(state, number=900, head_sha=HEAD, head_ref=BRANCH))
    rollup = [
        {
            "__typename": "CheckRun",
            "name": "Lint (Backend)",
            "workflowName": eligibility.FAST_TIER_WORKFLOW,
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    batch_pr_fixture = {
        "number": 900,
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "labels": [],
        "statusCheckRollup": rollup,
        "headRefName": BRANCH,
        "headRefOid": HEAD,
    }
    ordinary_pr = {
        "number": 901,
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "labels": [],
        "statusCheckRollup": rollup,
        "headRefName": "feature/ordinary",
        "headRefOid": _sha("c"),
    }
    assert eligibility.eligible_pr_numbers([batch_pr_fixture, ordinary_pr], state=state) == [901]

    def _explode(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("an excluded batch PR must not reach admission's network reads")

    monkeypatch.setattr(admit, "same_repo_ok", _explode)
    monkeypatch.setattr(admit, "_gh_json", _explode)
    verdict, detail = admit.evaluate(
        REPO,
        {"number": 900, "headRefName": BRANCH, "headRefOid": HEAD, "baseRefName": "main", "labels": []},
        dt.datetime.now(dt.UTC),
        state=state,
    )
    assert verdict == "skip"
    assert "durable batch state" in detail
    with pytest.raises(batch_state.BatchStateError):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=[{"number": 900, "head_sha": HEAD}])


def test_pr_gate_classifies_reserved_batch_and_ordinary_prs() -> None:
    pull = {
        "number": 900,
        "state": "open",
        "author_login": batch_state.BATCH_PR_AUTHOR_LOGIN,
        "head_ref": BRANCH,
        "head_sha": HEAD,
        "base_ref": "main",
    }
    reserved = batch_pr.classify_pull_for_gate(pull, run_head_sha=HEAD)
    assert reserved["reserved"] is True
    assert reserved["current"] is False
    human = {**pull, "author_login": "duncan"}
    ordinary = batch_pr.classify_pull_for_gate(human, run_head_sha=HEAD)
    assert ordinary["reserved"] is False
    assert ordinary["current"] is True
    moved = batch_pr.classify_pull_for_gate(human, run_head_sha=_sha("f"))
    assert moved["current"] is False
    wrong_branch = {**pull, "head_ref": "feature/x"}
    unscoped = batch_pr.classify_pull_for_gate(wrong_branch, run_head_sha=HEAD)
    assert unscoped["reserved"] is False
    assert unscoped["current"] is True


def test_is_reserved_pr_reads_machine_identity(tmp_path: Path, monkeypatch) -> None:
    fake = FakeGh()
    fake.add_pull(900)
    fake.add_pull(901, author_login="duncan", head_ref="feature/x", head_sha=_sha("c"))
    monkeypatch.setattr(batch_pr, "_gh", fake)
    assert batch_pr.is_reserved_pr(REPO, 900) is True
    assert batch_pr.is_reserved_pr(REPO, 901) is False
    out = tmp_path / "out"
    assert batch_pr.main(["is-reserved-pr", "--repo", REPO, "--pr", "900", "--github-output", str(out)]) == 0
    assert "reserved=true" in out.read_text(encoding="utf-8")


# --- creation: tied to the reservation, idempotent and recoverable ----------


def test_ensure_creates_machine_authored_pr_and_registers_artefact(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh(head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _ensure(tmp_path, repo, fake)
    assert result["created"] is True
    assert result["adopted"] is False
    assert result["pr_number"] == 900
    assert result["head_sha"] == head
    assert fake.pulls[900]["author_login"] == batch_state.BATCH_PR_AUTHOR_LOGIN
    assert fake.pulls[900]["head_ref"] == BRANCH
    assert len(fake.create_fields) == 1
    created_metadata = f"{fake.create_fields[0]['title']}\n{fake.create_fields[0]['body']}"
    assert batch_pr.closing_keyword_problem(created_metadata) is None
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    artefact = manifest["artefacts"]["900"]
    assert artefact["batch_id"] == "batch-1"
    assert artefact["head_sha"] == head
    assert artefact["status"] == batch_state.ARTEFACT_ACTIVE
    repeat = _ensure(tmp_path, repo, fake)
    assert repeat["created"] is False
    assert repeat["adopted"] is False
    assert repeat["changed"] is False
    assert repeat["pr_number"] == 900
    assert len(fake.create_fields) == 1


def test_ensure_adopts_existing_machine_pr_after_crash_before_registration(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh()
    fake.add_pull(777, head_ref=BRANCH, head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _ensure(tmp_path, repo, fake)
    assert result["adopted"] is True
    assert result["created"] is False
    assert result["pr_number"] == 777
    assert not fake.create_fields
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["artefacts"]["777"]["batch_id"] == "batch-1"
    assert manifest["artefacts"]["777"]["head_sha"] == head
    repeat = _ensure(tmp_path, repo, fake)
    assert repeat["adopted"] is False
    assert repeat["created"] is False
    assert repeat["changed"] is False


def test_ensure_requires_an_active_reserved_batch(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    _make_batch_branch(repo, base_sha=base_sha)
    state = _reserved_state(base_sha)
    batch_state.abort_batch(state, "batch-1", confirmed=True, reason="operator abort")
    _seed_state(repo, state)
    fake = FakeGh()
    monkeypatch.setattr(batch_pr, "_gh", fake)
    with pytest.raises(batch_pr.BatchPrError) as excinfo:
        _ensure(tmp_path, repo, fake)
    assert "only an active reserved batch" in str(excinfo.value)
    assert not fake.calls


def test_ensure_rejects_branch_and_composition_mismatches(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh()
    monkeypatch.setattr(batch_pr, "_gh", fake)
    with pytest.raises(batch_pr.BatchPrError) as branch_exc:
        _ensure(tmp_path, repo, fake, branch_ref="merge-train-other")
    assert "does not match the durable batch branch" in str(branch_exc.value)
    assert not fake.calls

    repo2, _remote2, base2 = _repo_with_remote(tmp_path / "second")
    _make_batch_branch(repo2, base_sha=base2, numbers=(101,))
    _seed_state(repo2, _reserved_state(base2))
    (tmp_path / "state.json").unlink(missing_ok=True)
    (tmp_path / "state.ref").unlink(missing_ok=True)
    fake2 = FakeGh()
    monkeypatch.setattr(batch_pr, "_gh", fake2)
    with pytest.raises(batch_pr.BatchPrError) as comp_exc:
        _ensure(tmp_path, repo2, fake2)
    assert "composition is invalid" in str(comp_exc.value)
    assert not fake2.calls


def test_ensure_rejects_a_foreign_preexisting_pr(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh(head_sha=head)
    fake.add_pull(555, author_login="duncan", head_ref=BRANCH, head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    with pytest.raises(batch_pr.BatchPrError) as excinfo:
        _ensure(tmp_path, repo, fake)
    assert "not the machine identity" in str(excinfo.value)
    assert not fake.create_fields
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert not manifest["artefacts"]


# --- cleanup: idempotent on landing or confirmed abort ----------------------


def test_cleanup_landed_closes_pr_and_deletes_branch_idempotently(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head))
    fake = FakeGh(head_sha=head)
    fake.add_pull(900, head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is True
    assert result["branch_deleted"] is True
    assert result["changed"] is True
    assert fake.pulls[900]["state"] == "closed"
    assert fake.close_calls == [900]
    assert not _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["artefacts"]["900"]["status"] == batch_state.ARTEFACT_ABANDONED
    assert "cleaned up" in manifest["artefacts"]["900"]["reason"]

    repeat = _cleanup(tmp_path, repo, fake)
    assert repeat["closed"] is False
    assert repeat["branch_deleted"] is False
    assert repeat["changed"] is False
    assert fake.close_calls == [900]


def test_cleanup_aborted_batch_closes_and_deletes_once(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _aborted_state(base_sha, head=head))
    fake = FakeGh(head_sha=head)
    fake.add_pull(900, head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is True
    assert result["branch_deleted"] is True
    assert result["changed"] is False
    assert fake.close_calls == [900]
    assert not _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")
    repeat = _cleanup(tmp_path, repo, fake)
    assert repeat["closed"] is False
    assert repeat["branch_deleted"] is False
    assert fake.close_calls == [900]


def test_cleanup_already_closed_and_deleted_pr_is_idempotent_noop(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head, artifact_status=batch_state.ARTEFACT_ABANDONED))
    fake = FakeGh()
    fake.add_pull(900, state="closed", head_sha=head)
    _git(repo, "push", "-q", "origin", f":refs/heads/{BRANCH}")
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is False
    assert result["branch_deleted"] is False
    assert result["changed"] is False
    assert not fake.close_calls


def test_cleanup_resumes_when_pr_already_closed_but_branch_remains(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head))
    fake = FakeGh(head_sha=head)
    fake.add_pull(900, state="closed", head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is False
    assert result["branch_deleted"] is True
    assert not fake.close_calls
    assert not _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")


def test_cleanup_resumes_when_branch_already_deleted_but_pr_remains_open(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head))
    fake = FakeGh(head_sha=head)
    fake.add_pull(900, state="open", head_sha=head)
    _git(repo, "push", "-q", "origin", f":refs/heads/{BRANCH}")
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is True
    assert result["branch_deleted"] is False
    assert fake.close_calls == [900]
    assert fake.pulls[900]["state"] == "closed"


# --- fail closed on unknown / partial / inconsistent state ------------------


def test_cleanup_fails_closed_on_malformed_state_without_side_effects(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text("{not json", encoding="utf-8")
    batch_state.write_state_ref(tmp_path / "state.ref", BASE)
    fake = FakeGh()

    def _must_not_delete(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cleanup must not delete anything on malformed state")

    monkeypatch.setattr(batch_pr, "_gh", fake)
    monkeypatch.setattr(batch_pr, "_delete_remote_branch", _must_not_delete)
    with pytest.raises(batch_pr.batch_state.BatchStateError):
        batch_pr.cleanup_batch_pr(
            repo=REPO,
            batch_id="batch-1",
            state_path=state_file,
            ref_path=tmp_path / "state.ref",
            repo_root=tmp_path,
        )
    assert not fake.calls


def test_cleanup_fails_closed_for_unknown_or_active_batch(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha))
    fake = FakeGh()
    fake.add_pull(900, head_sha=head)

    def _must_not_delete(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cleanup must not delete anything for an active/unknown batch")

    monkeypatch.setattr(batch_pr, "_gh", fake)
    monkeypatch.setattr(batch_pr, "_delete_remote_branch", _must_not_delete)
    with pytest.raises(batch_pr.BatchPrError):
        _cleanup(tmp_path, repo, fake, batch_id="batch-unknown")
    assert not fake.calls
    with pytest.raises(batch_pr.BatchPrError):
        _cleanup(tmp_path, repo, fake)
    assert not fake.calls
    assert _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")


def test_cleanup_fails_closed_on_partial_aborted_state_without_reason(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    state = _aborted_state(base_sha, head=head)
    state["batches"]["batch-1"]["reason"] = ""
    state_file = tmp_path / "state.json"
    ref_file = tmp_path / "state.ref"
    batch_state.save_manifest(state_file, state)
    batch_state.write_state_ref(ref_file, BASE)
    fake = FakeGh()

    def _must_not_delete(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cleanup must not delete anything on partial state")

    monkeypatch.setattr(batch_pr, "_gh", fake)
    monkeypatch.setattr(batch_pr, "_delete_remote_branch", _must_not_delete)
    with pytest.raises(batch_pr.BatchPrError) as excinfo:
        batch_pr.cleanup_batch_pr(
            repo=REPO,
            batch_id="batch-1",
            state_path=state_file,
            ref_path=ref_file,
            repo_root=repo,
        )
    assert "confirmation reason" in str(excinfo.value)
    assert not fake.calls


def test_cleanup_fails_closed_on_artefact_pr_mismatch_without_side_effects(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head))
    fake = FakeGh()
    fake.add_pull(900, head_sha=_sha("f"))
    delete_calls: list[str] = []

    def _track_delete(_repo_root: object, _remote: str, branch: str) -> None:
        delete_calls.append(branch)

    monkeypatch.setattr(batch_pr, "_gh", fake)
    monkeypatch.setattr(batch_pr, "_delete_remote_branch", _track_delete)
    with pytest.raises(batch_pr.BatchPrError) as excinfo:
        _cleanup(tmp_path, repo, fake)
    assert "does not match" in str(excinfo.value)
    assert not fake.close_calls
    assert not delete_calls
    assert _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")


def test_cleanup_fails_closed_on_unexpected_merged_pr_state(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _aborted_state(base_sha, head=head))
    fake = FakeGh()
    fake.add_pull(900, state="merged", head_sha=head)

    def _must_not_delete(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cleanup must not delete anything after an unexpected merged batch PR")

    monkeypatch.setattr(batch_pr, "_gh", fake)
    monkeypatch.setattr(batch_pr, "_delete_remote_branch", _must_not_delete)
    with pytest.raises(batch_pr.BatchPrError) as excinfo:
        _cleanup(tmp_path, repo, fake)
    assert "unexpected state" in str(excinfo.value)
    assert not fake.close_calls


def test_cleanup_landed_merged_batch_pr_deletes_branch_without_closing(tmp_path: Path, monkeypatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _landed_state(base_sha, head=head))
    fake = FakeGh()
    fake.add_pull(900, state="merged", head_sha=head)
    monkeypatch.setattr(batch_pr, "_gh", fake)
    result = _cleanup(tmp_path, repo, fake)
    assert result["closed"] is False
    assert result["branch_deleted"] is True
    assert not fake.close_calls
    assert not _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["artefacts"]["900"]["status"] == batch_state.ARTEFACT_ABANDONED
    repeat = _cleanup(tmp_path, repo, fake)
    assert repeat["closed"] is False
    assert repeat["branch_deleted"] is False
    assert repeat["changed"] is False
