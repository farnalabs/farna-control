"""Executable tests for .github/scripts/batch_promotion.py (FAR-3472).

Covers the single protected batch promotion with final authority transfer:

* authority transfer re-checks every source PR's eligibility (approved, head
  unchanged at the pinned reviewed commit, open, freeze state) and records an
  explicit durable transfer bound to the combined batch head;
* a fresh independent approval must bind the exact combined batch head, with a
  reviewer distinct from source, repair and batch authors;
* both required checks (merge-gate/verified, Prove the fix marker), strict
  up-to-date main and mergeability must pass before landing;
* the single merge call carries the expected batch-head SHA precondition and
  never uses an administrator bypass;
* late source changes after authority transfer are recorded and alerted but do
  not alter or veto the landed batch;
* outdated batch heads, missing checks, conflicts and malformed/unknown states
  fail closed and never merge.
"""

from __future__ import annotations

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


batch_promotion = _load("batch_promotion.py")
batch_state = _load("batch_state.py")
publication = _load("batch_repair_publication.py")
TRUSTED_PUBLISHER = publication.TRUSTED_PUBLISHER


def _sha(char: str) -> str:
    return char * 40


BASE = _sha("b")
S1 = _sha("1")
S2 = _sha("2")
BATCH_HEAD = _sha("9")
OUTDATED_HEAD = _sha("8")
REPAIR_COMMIT = _sha("7")
LANDING = _sha("e")
REPO = "owner/name"
BRANCH = "merge-train-batch-1"
BATCH_ID = "batch-1"
BATCH_PR = 900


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


def _make_batch_branch(repo: Path, *, base_sha: str, numbers: tuple[int, ...] = (101, 102)) -> str:
    _git(repo, "checkout", "-q", "-B", BRANCH, base_sha)
    for number in numbers:
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"squash! Merge PR #{number}")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{BRANCH}:refs/heads/{BRANCH}")
    _git(repo, "checkout", "-q", base_sha)
    return head


def _reserved_state(base_sha: str, *, head: str = BATCH_HEAD, repair_commit: str | None = None) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base_sha,
        sources=[{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    )
    if repair_commit is None:
        batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=head)
    else:
        batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=OUTDATED_HEAD)
        batch_state.record_repair(state, BATCH_ID, repair_commit=repair_commit, batch_head=head)
    batch_state.register_artefact(state, BATCH_PR, head_sha=head, batch_id=BATCH_ID)
    return state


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


class FakeGh:
    """In-memory stand-in for the ``gh`` calls batch_promotion makes."""

    def __init__(self) -> None:
        self.pulls: dict[int, dict[str, Any]] = {}
        self.review_decisions: dict[int, str] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.statuses: dict[str, list[dict[str, Any]]] = {}
        self.check_runs: dict[str, list[dict[str, Any]]] = {}
        self.mergeability: dict[int, dict[str, str]] = {}
        self.mergeability_sequences: dict[int, list[dict[str, str]]] = {}
        self.mergeability_calls: list[int] = []
        self.files: dict[int, list[dict[str, Any]]] = {}
        self.commit_authors: dict[str, dict[str, Any]] = {}
        self.merge_calls: list[tuple[str, ...]] = []
        self.merge_envs: list[dict[str, str] | None] = []
        self.merge_refusals: list[str] = []
        self.on_merge: Any = None
        self.status_posts: list[dict[str, str]] = []
        self.calls: list[tuple[str, ...]] = []
        self.fail_status_post: bool = False
        self.issue_comments: dict[int, list[str]] = {}
        self.comment_calls: list[tuple[int, str]] = []
        self.close_calls: list[int] = []

    def add_pull(
        self,
        number: int,
        *,
        state: str = "open",
        author_login: str = "github-actions[bot]",
        head_ref: str = BRANCH,
        head_sha: str = BATCH_HEAD,
        base_ref: str = "main",
        closed_at: str | None = None,
    ) -> None:
        self.pulls[number] = {
            "number": number,
            "state": state,
            "author_login": author_login,
            "head_ref": head_ref,
            "head_sha": head_sha,
            "base_ref": base_ref,
            "closed_at": closed_at,
        }

    def add_review(
        self,
        number: int,
        *,
        reviewer: str,
        state: str = "APPROVED",
        commit_id: str = BATCH_HEAD,
        submitted_at: str = "2026-12-19T12:30:00Z",
    ) -> None:
        self.reviews.setdefault(number, []).append(
            {
                "user": {"login": reviewer},
                "state": state,
                "commit_id": commit_id,
                "submitted_at": submitted_at,
            }
        )

    def add_required_checks(self, sha: str, *, prove: str = "SUCCESS", merge_gate: str | None = None) -> None:
        runs = [{"name": "Prove the fix marker", "status": "COMPLETED", "conclusion": prove, "head_sha": sha, "id": 1, "started_at": "2026-12-19T12:20:00Z"}]
        self.check_runs[sha] = runs
        self.statuses[sha] = []
        if merge_gate is not None:
            self.statuses[sha].append({"context": "merge-gate/verified", "state": merge_gate, "created_at": "2026-12-19T12:25:00Z"})

    def __call__(self, *args: str, **kwargs: Any) -> str:
        self.calls.append(tuple(args))
        env_extra = kwargs.get("env_extra")
        if args[0] == "pr" and args[1] == "view":
            number = int(args[2])
            json_index = args.index("--json")
            fields = args[json_index + 1]
            if fields == "reviewDecision":
                return json.dumps({"reviewDecision": self.review_decisions.get(number, "APPROVED")})
            if fields == "mergeable,mergeStateStatus":
                self.mergeability_calls.append(number)
                sequence = self.mergeability_sequences.get(number)
                if sequence:
                    data = sequence.pop(0) if len(sequence) > 1 else sequence[0]
                    return json.dumps(data)
                default = {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
                return json.dumps(self.mergeability.get(number, default))
            raise AssertionError(f"unexpected gh pr view fields: {fields}")
        if args[0] == "pr" and args[1] == "comment":
            number = int(args[2])
            body = args[args.index("--body") + 1] if "--body" in args else ""
            self.comment_calls.append((number, body))
            self.issue_comments.setdefault(number, []).append(body)
            return ""
        if args[0] == "pr" and args[1] == "close":
            number = int(args[2])
            self.close_calls.append(number)
            if number in self.pulls:
                self.pulls[number]["state"] = "closed"
            return ""
        if args[0] == "pr" and args[1] == "merge":
            self.merge_calls.append(tuple(args))
            self.merge_envs.append(env_extra)
            if self.merge_refusals:
                raise batch_promotion.BatchPromotionError(self.merge_refusals.pop(0))
            if callable(self.on_merge):
                self.on_merge()
            return ""
        if args[0] == "api":
            return self._api(list(args[1:]))
        raise AssertionError(f"unexpected gh call: {args!r}")

    def _api(self, args: list[str]) -> str:
        if "--method" in args and "POST" in args:
            endpoint = next(token for token in args if token.startswith("repos/"))
            if self.fail_status_post:
                raise batch_promotion.BatchPromotionError("status post failed: HTTP 500")
            fields: dict[str, str] = {}
            for index, token in enumerate(args):
                if token == "-f" and index + 1 < len(args):
                    key, _, value = args[index + 1].partition("=")
                    fields[key] = value
            assert endpoint.startswith(f"repos/{REPO}/statuses/")
            sha = endpoint.rsplit("/", 1)[1]
            self.status_posts.append({**fields, "sha": sha})
            self.statuses.setdefault(sha, []).append({"context": fields["context"], "state": fields["state"], "created_at": "2026-12-19T12:35:00Z"})
            return "{}"
        endpoint = next(token for token in args if token.startswith("repos/"))
        if endpoint.startswith(f"repos/{REPO}/pulls?"):
            return json.dumps(
                [
                    {
                        "number": pull["number"],
                        "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]},
                        "base": {"ref": pull["base_ref"]},
                    }
                    for pull in self.pulls.values()
                    if pull["state"] == "open"
                ]
            )
        if endpoint.startswith(f"repos/{REPO}/issues/") and "/comments" in endpoint:
            number = int(endpoint.removeprefix(f"repos/{REPO}/issues/").split("/", 1)[0])
            return json.dumps([{"body": body} for body in self.issue_comments.get(number, [])])
        if endpoint.startswith(f"repos/{REPO}/pulls/"):
            return self._pulls(endpoint)
        if endpoint.startswith(f"repos/{REPO}/commits/"):
            return self._commits(endpoint)
        raise AssertionError(f"unexpected gh api endpoint: {endpoint}")

    def _pulls(self, endpoint: str) -> str:
        rest = endpoint.removeprefix(f"repos/{REPO}/pulls/")
        parts = rest.split("/")
        number = int(parts[0].split("?", 1)[0])
        if len(parts) == 1:
            pull = self.pulls[number]
            return json.dumps(
                {
                    "number": number,
                    "state": pull["state"],
                    "user": {"login": pull["author_login"]},
                    "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]},
                    "base": {"ref": pull["base_ref"]},
                    "closed_at": pull["closed_at"],
                }
            )
        if parts[1].startswith("reviews"):
            return json.dumps(self.reviews.get(number, []))
        if parts[1].startswith("files"):
            return json.dumps(self.files.get(number, []))
        raise AssertionError(f"unexpected pulls endpoint: {endpoint}")

    def _commits(self, endpoint: str) -> str:
        rest = endpoint.removeprefix(f"repos/{REPO}/commits/").split("?", 1)[0]
        if rest.endswith("/status"):
            sha = rest.removesuffix("/status")
            return json.dumps({"statuses": self.statuses.get(sha, [])})
        if rest.endswith("/check-runs"):
            sha = rest.removesuffix("/check-runs")
            return json.dumps({"check_runs": self.check_runs.get(sha, [])})
        return json.dumps(self.commit_authors.get(rest, {}))


def _default_fake(*, head: str = BATCH_HEAD) -> FakeGh:
    fake = FakeGh()
    fake.add_pull(BATCH_PR, head_sha=head)
    fake.add_review(BATCH_PR, reviewer="farna-reviewbot", commit_id=head)
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=S1)
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=S2)
    for number, sha in ((101, S1), (102, S2)):
        fake.add_review(number, reviewer="farna-reviewbot", commit_id=sha, submitted_at="2026-12-18T10:00:00Z")
        fake.review_decisions[number] = "APPROVED"
    fake.review_decisions[BATCH_PR] = "APPROVED"
    fake.add_required_checks(head)
    fake.files[BATCH_PR] = [{"filename": "docs/readme.md"}]
    fake.mergeability[BATCH_PR] = {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
    return fake


def _patch_env(monkeypatch: pytest.MonkeyPatch, fake: FakeGh, *, main_holder: dict[str, str], now: str = "2026-12-19T12:40:00Z") -> None:
    monkeypatch.setattr(batch_promotion, "_gh", fake)
    monkeypatch.setattr(batch_promotion, "_sleep", lambda _seconds: None)
    monkeypatch.setattr(batch_promotion, "_current_main_sha", lambda _root, remote="origin": main_holder["sha"])
    monkeypatch.setattr(batch_promotion, "_now_iso", lambda: now)
    monkeypatch.setattr(
        batch_promotion,
        "observe_release_freeze",
        lambda _repo: {"verdict": "open", "marker_sha": None, "marker_at": None},
    )


def _state_paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "state.json", tmp_path / "state.ref"


def _transfer(tmp_path: Path, repo: Path) -> dict[str, Any]:
    state_path, ref_path = _state_paths(tmp_path)
    return batch_promotion.transfer_authority(
        repo=REPO,
        batch_id=BATCH_ID,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
    )


def _promote(tmp_path: Path, repo: Path, *, workflow_pat: str = "") -> dict[str, Any]:
    state_path, ref_path = _state_paths(tmp_path)
    return batch_promotion.promote_batch(
        repo=REPO,
        batch_id=BATCH_ID,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
        workflow_pat=workflow_pat,
    )


def _setup_transferred(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake: FakeGh | None = None,
    repair_commit: str | None = None,
) -> tuple[Path, FakeGh, dict[str, str]]:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    actual_head = head
    state = _reserved_state(base_sha, head=actual_head, repair_commit=repair_commit)
    _seed_state(repo, state)
    fake_gh = fake if fake is not None else _default_fake(head=actual_head)
    main_holder = {"sha": base_sha}
    _patch_env(monkeypatch, fake_gh, main_holder=main_holder, now="2026-12-19T12:00:00Z")
    _transfer(tmp_path, repo)
    _patch_env(monkeypatch, fake_gh, main_holder=main_holder, now="2026-12-19T12:40:00Z")
    if fake_gh.on_merge is None:
        fake_gh.on_merge = lambda: main_holder.__setitem__("sha", LANDING)
    return repo, fake_gh, main_holder


# --- pure decision helpers ---------------------------------------------------


def test_required_check_problems_require_both_named_checks() -> None:
    assert not batch_promotion.required_check_problems({"merge-gate/verified": "success", "Prove the fix marker": "success"})
    missing_prove = batch_promotion.required_check_problems({"merge-gate/verified": "success"})
    assert any("Prove the fix marker" in problem for problem in missing_prove)
    missing_gate = batch_promotion.required_check_problems({"Prove the fix marker": "success"})
    assert any("merge-gate/verified" in problem for problem in missing_gate)
    failing = batch_promotion.required_check_problems({"merge-gate/verified": "success", "Prove the fix marker": "failure"})
    assert any("failure" in problem for problem in failing)


def test_pre_gate_check_problems_require_prove_before_posting_gate() -> None:
    assert not batch_promotion.pre_gate_check_problems({"Prove the fix marker": "success"})
    assert not batch_promotion.pre_gate_check_problems({"Prove the fix marker": "success", "merge-gate/verified": "success"})
    pending_gate = batch_promotion.pre_gate_check_problems({"Prove the fix marker": "success", "merge-gate/verified": "pending"})
    assert pending_gate
    assert batch_promotion.pre_gate_check_problems({})


def test_validate_up_to_date_main_requires_the_exact_recorded_base() -> None:
    assert not batch_promotion.validate_up_to_date_main(base_sha=BASE, current_main_sha=BASE)
    moved = batch_promotion.validate_up_to_date_main(base_sha=BASE, current_main_sha=LANDING)
    assert moved
    assert "main moved" in moved[0]


def test_build_merge_command_binds_expected_head_and_has_no_bypass() -> None:
    command = batch_promotion.build_merge_command(repo=REPO, pr_number=BATCH_PR, batch_head=BATCH_HEAD)
    assert command[:2] == ["pr", "merge"]
    assert "--squash" in command
    assert command[command.index("--match-head-commit") + 1] == BATCH_HEAD
    assert str(BATCH_PR) in command
    assert not any("admin" in token.lower() for token in command)


def test_evaluate_independent_approval_requires_the_exact_combined_commit() -> None:
    stale = batch_promotion.evaluate_independent_approval(
        batch_head=BATCH_HEAD,
        reviews=[
            {
                "reviewer": "farna-reviewbot",
                "state": "APPROVED",
                "commit_id": OUTDATED_HEAD,
                "submitted_at": "2026-12-19T12:30:00Z",
            }
        ],
        review_decision="APPROVED",
        batch_author="github-actions[bot]",
        source_authors=["author-one", "author-two"],
        repair_authors=[],
    )
    assert stale["ok"] is False
    assert any("not the combined batch head" in problem for problem in stale["problems"])
    fresh = batch_promotion.evaluate_independent_approval(
        batch_head=BATCH_HEAD,
        reviews=[
            {
                "reviewer": "farna-reviewbot",
                "state": "APPROVED",
                "commit_id": BATCH_HEAD,
                "submitted_at": "2026-12-19T12:30:00Z",
            }
        ],
        review_decision="APPROVED",
        batch_author="github-actions[bot]",
        source_authors=["author-one", "author-two"],
        repair_authors=[],
    )
    assert fresh["ok"] is True
    assert fresh["approver"] == "farna-reviewbot"


@pytest.mark.parametrize("forbidden_reviewer", ["author-one", "repair-bot", "github-actions[bot]"])
def test_evaluate_independent_approval_rejects_non_independent_reviewers(forbidden_reviewer: str) -> None:
    result = batch_promotion.evaluate_independent_approval(
        batch_head=BATCH_HEAD,
        reviews=[
            {
                "reviewer": forbidden_reviewer,
                "state": "APPROVED",
                "commit_id": BATCH_HEAD,
                "submitted_at": "2026-12-19T12:30:00Z",
            }
        ],
        review_decision="APPROVED",
        batch_author="github-actions[bot]",
        source_authors=["author-one", "author-two"],
        repair_authors=["repair-bot"],
    )
    assert result["ok"] is False
    assert any("not independent" in problem for problem in result["problems"])


def test_evaluate_independent_approval_respects_later_changes_requested() -> None:
    result = batch_promotion.evaluate_independent_approval(
        batch_head=BATCH_HEAD,
        reviews=[
            {
                "reviewer": "farna-reviewbot",
                "state": "APPROVED",
                "commit_id": BATCH_HEAD,
                "submitted_at": "2026-12-19T12:30:00Z",
            },
            {
                "reviewer": "farna-reviewbot",
                "state": "CHANGES_REQUESTED",
                "commit_id": BATCH_HEAD,
                "submitted_at": "2026-12-19T12:35:00Z",
            },
        ],
        review_decision="CHANGES_REQUESTED",
        batch_author="github-actions[bot]",
        source_authors=["author-one"],
        repair_authors=[],
    )
    assert result["ok"] is False


def test_source_eligibility_checks_every_precondition() -> None:
    state = _reserved_state(BASE)
    batch = state["batches"][BATCH_ID]
    observed = {
        101: {
            "number": 101,
            "state": "open",
            "base_ref": "main",
            "head_sha": S1,
            "author_login": "author-one",
            "review_decision": "APPROVED",
            "reviews": [{"reviewer": "farna-reviewbot", "state": "APPROVED", "commit_id": S1, "submitted_at": "2026-12-18T10:00:00Z"}],
        },
        102: {
            "number": 102,
            "state": "open",
            "base_ref": "main",
            "head_sha": S2,
            "author_login": "author-two",
            "review_decision": "APPROVED",
            "reviews": [{"reviewer": "farna-reviewbot", "state": "APPROVED", "commit_id": S2, "submitted_at": "2026-12-18T10:00:00Z"}],
        },
    }
    assert not batch_promotion.source_eligibility_problems(batch, observed, freeze_verdict="open")

    def _mutated(number: int, **changes: Any) -> dict[int, dict[str, Any]]:
        copy = {key: dict(value) for key, value in observed.items()}
        copy[number].update(changes)
        return copy

    moved = batch_promotion.source_eligibility_problems(batch, _mutated(101, head_sha=OUTDATED_HEAD), freeze_verdict="open")
    assert any("pinned reviewed commit" in problem for problem in moved)
    closed = batch_promotion.source_eligibility_problems(batch, _mutated(101, state="closed"), freeze_verdict="open")
    assert any("not open" in problem for problem in closed)
    unapproved = batch_promotion.source_eligibility_problems(batch, _mutated(101, review_decision="CHANGES_REQUESTED"), freeze_verdict="open")
    assert any("not APPROVED" in problem for problem in unapproved)
    untrusted = batch_promotion.source_eligibility_problems(
        batch,
        _mutated(101, reviews=[{"reviewer": "random-user", "state": "APPROVED", "commit_id": S1, "submitted_at": "2026-12-18T10:00:00Z"}]),
        freeze_verdict="open",
    )
    assert any("trusted repository approver" in problem for problem in untrusted)
    wrong_base = batch_promotion.source_eligibility_problems(batch, _mutated(101, base_ref="develop"), freeze_verdict="open")
    assert any("not 'main'" in problem for problem in wrong_base)
    frozen = batch_promotion.source_eligibility_problems(batch, observed, freeze_verdict="frozen")
    assert any("release freeze" in problem for problem in frozen)
    missing = batch_promotion.source_eligibility_problems(batch, {101: observed[101]}, freeze_verdict="open")
    assert any("PR #102" in problem for problem in missing)


def test_audit_late_events_records_review_closure_source_change_and_freeze() -> None:
    transfer = {
        "batch_head": BATCH_HEAD,
        "transferred_at": "2026-12-19T12:00:00Z",
        "sources": [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    }
    observed = {
        101: {
            "number": 101,
            "state": "open",
            "head_sha": OUTDATED_HEAD,
            "closed_at": None,
            "reviews": [
                {"reviewer": "farna-reviewbot", "state": "APPROVED", "commit_id": S1, "submitted_at": "2026-12-18T10:00:00Z"},
                {"reviewer": "someone", "state": "COMMENTED", "commit_id": "", "submitted_at": "2026-12-19T12:10:00Z"},
            ],
        },
        102: {
            "number": 102,
            "state": "closed",
            "head_sha": S2,
            "closed_at": "2026-12-19T12:20:00Z",
            "reviews": [],
        },
    }
    freeze = {"verdict": "frozen", "marker_sha": "abc", "marker_at": "2026-12-19T12:30:00Z"}
    events = batch_promotion.audit_late_events(
        authority_transfer=transfer,
        observed_sources=observed,
        freeze_observation=freeze,
        observed_at="2026-12-19T12:40:00Z",
    )
    kinds = [event["kind"] for event in events]
    assert "source_change" in kinds
    assert "review" in kinds
    assert "closure" in kinds
    assert "freeze" in kinds
    assert all(event["kind"] != "review" or "2026-12-18" not in event["detail"] for event in events)
    alerts = [batch_promotion.format_late_event_alert(event) for event in events]
    assert any("late source_change event after authority transfer" in alert for alert in alerts)


# --- authority transfer ------------------------------------------------------


def test_transfer_records_explicit_authority_transfer_in_durable_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = _default_fake(head=head)
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:00:00Z")
    result = _transfer(tmp_path, repo)
    assert result["transferred"] is True
    assert result["batch_head"] == head
    assert result["transferred_at"] == "2026-12-19T12:00:00Z"
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    transfer = manifest["batches"][BATCH_ID]["authority_transfer"]
    assert transfer == {
        "batch_head": head,
        "transferred_at": "2026-12-19T12:00:00Z",
        "sources": [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    }
    repeat = _transfer(tmp_path, repo)
    assert repeat["transferred"] is False
    assert repeat["transferred_at"] == "2026-12-19T12:00:00Z"


def test_transfer_is_idempotent_and_does_not_recheck_sources_after_late_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = _default_fake(head=head)
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:00:00Z")
    _transfer(tmp_path, repo)
    fake.pulls[101]["head_sha"] = OUTDATED_HEAD
    fake.pulls[101]["state"] = "closed"
    fake.review_decisions[101] = "CHANGES_REQUESTED"
    repeat = _transfer(tmp_path, repo)
    assert repeat["transferred"] is False
    assert repeat["batch_head"] == head


@pytest.mark.parametrize(
    "mutation",
    ["moved_head", "closed_source", "unapproved_source", "frozen"],
)
def test_transfer_refuses_ineligible_source_and_records_no_transfer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = _default_fake(head=head)
    freeze = {"verdict": "open", "marker_sha": None, "marker_at": None}
    if mutation == "moved_head":
        fake.pulls[101]["head_sha"] = OUTDATED_HEAD
    elif mutation == "closed_source":
        fake.pulls[101]["state"] = "closed"
    elif mutation == "unapproved_source":
        fake.review_decisions[101] = "CHANGES_REQUESTED"
    else:
        freeze = {"verdict": "frozen", "marker_sha": "abc", "marker_at": "2026-12-19T11:00:00Z"}
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:00:00Z")
    monkeypatch.setattr(batch_promotion, "observe_release_freeze", lambda _repo: freeze)
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _transfer(tmp_path, repo)
    assert "source eligibility re-check failed" in str(excinfo.value)
    assert not fake.merge_calls
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID]["authority_transfer"] is None


# --- protected promotion -----------------------------------------------------


def test_promote_refuses_outdated_batch_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = _default_fake(head=head)
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:00:00Z")
    _transfer(tmp_path, repo)
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:40:00Z")
    fake.pulls[BATCH_PR]["head_sha"] = OUTDATED_HEAD
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "outdated batch head" in str(excinfo.value)
    assert not fake.merge_calls
    assert not fake.status_posts


def test_promote_requires_authority_transfer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = _default_fake(head=head)
    main_holder = {"sha": base_sha}
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:40:00Z")
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "no recorded authority transfer" in str(excinfo.value)
    assert not fake.merge_calls


def test_promote_blocks_stale_approval_and_non_independent_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.reviews[BATCH_PR] = [
        {
            "user": {"login": "farna-reviewbot"},
            "state": "APPROVED",
            "commit_id": OUTDATED_HEAD,
            "submitted_at": "2026-12-19T12:30:00Z",
        }
    ]
    with pytest.raises(batch_promotion.PromotionBlockedError) as stale_exc:
        _promote(tmp_path, repo)
    assert "fresh independent approval gate failed" in str(stale_exc.value)
    assert not fake.merge_calls
    fake.reviews[BATCH_PR] = [
        {
            "user": {"login": "author-one"},
            "state": "APPROVED",
            "commit_id": fake.pulls[BATCH_PR]["head_sha"],
            "submitted_at": "2026-12-19T12:30:00Z",
        }
    ]
    with pytest.raises(batch_promotion.PromotionBlockedError) as independent_exc:
        _promote(tmp_path, repo)
    assert "not independent" in str(independent_exc.value)
    assert not fake.merge_calls


def test_promote_blocks_when_required_checks_missing_or_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.add_required_checks(fake.pulls[BATCH_PR]["head_sha"], prove="FAILURE")
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "required checks gate failed" in str(excinfo.value)
    assert not fake.status_posts
    assert not fake.merge_calls
    fake.check_runs[fake.pulls[BATCH_PR]["head_sha"]] = []
    with pytest.raises(batch_promotion.PromotionBlockedError) as missing_exc:
        _promote(tmp_path, repo)
    assert "missing" in str(missing_exc.value)
    assert not fake.merge_calls


def test_promote_blocks_and_reverts_gate_when_checks_do_not_confirm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    head = fake.pulls[BATCH_PR]["head_sha"]
    original = fake._api
    state: dict[str, bool] = {"drop_next_read": False}

    def _drop_merge_gate_on_reread(args: list[str]) -> str:
        if "--method" in args and "POST" in args:
            result = original(args)
            state["drop_next_read"] = True
            return result
        if state["drop_next_read"] and any("/commits/" in token and "/status?" in token for token in args):
            fake.statuses[head] = [entry for entry in fake.statuses.get(head, []) if entry["context"] != "merge-gate/verified"]
            state["drop_next_read"] = False
        return original(args)

    monkeypatch.setattr(fake, "_api", _drop_merge_gate_on_reread)
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "required checks gate failed after merge-gate post" in str(excinfo.value)
    assert not fake.merge_calls
    assert any(post["context"] == "merge-gate/verified" and post["state"] == "failure" for post in fake.status_posts)


def test_promote_blocks_when_merge_gate_post_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.fail_status_post = True
    with pytest.raises(batch_promotion.BatchPromotionError):
        _promote(tmp_path, repo)
    assert not fake.merge_calls


def test_promote_merges_once_with_expected_head_precondition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, main_holder = _setup_transferred(tmp_path, monkeypatch)
    result = _promote(tmp_path, repo)
    assert result["merged_source_numbers"] == [101, 102]
    assert result["batch_pr_number"] == BATCH_PR
    assert result["batch_head"] == fake.pulls[BATCH_PR]["head_sha"]
    assert result["landing_commit"] == LANDING
    assert result["approver"] == "farna-reviewbot"
    assert len(fake.merge_calls) == 1
    command = fake.merge_calls[0]
    assert command[:2] == ("pr", "merge")
    assert "--squash" in command
    assert "--match-head-commit" in command
    assert command[command.index("--match-head-commit") + 1] == fake.pulls[BATCH_PR]["head_sha"]
    assert not any("admin" in token.lower() for token in command)
    assert any(post["context"] == "merge-gate/verified" and post["state"] == "success" and post["sha"] == fake.pulls[BATCH_PR]["head_sha"] for post in fake.status_posts)
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"][BATCH_ID]
    assert batch["approval"] == {"batch_head": fake.pulls[BATCH_PR]["head_sha"], "approver": "farna-reviewbot"}
    assert batch["status"] == batch_state.BATCH_ACTIVE
    main_holder["sha"] = LANDING


def test_promote_is_idempotent_after_landing_without_a_second_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    _promote(tmp_path, repo)
    state_path, _ref = _state_paths(tmp_path)
    manifest = batch_state.load_manifest(state_path)
    batch_state.record_landing(manifest, BATCH_ID, landing_commit=LANDING)
    batch_state.save_manifest(state_path, manifest)
    repeat = _promote(tmp_path, repo)
    assert repeat["already_landed"] is True
    assert repeat["landing_commit"] == LANDING
    assert len(fake.merge_calls) == 1


def test_promote_refuses_when_main_moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, main_holder = _setup_transferred(tmp_path, monkeypatch)
    main_holder["sha"] = LANDING
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "strict up-to-date main gate failed" in str(excinfo.value)
    assert not fake.merge_calls


def test_promote_refuses_on_merge_conflict_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability[BATCH_PR] = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "merge conflict" in str(excinfo.value)
    assert not fake.merge_calls
    assert fake.mergeability_calls == [BATCH_PR]
    assert not sleep_calls
    assert any(post["state"] == "failure" for post in fake.status_posts)


def test_promote_waits_through_transient_unknown_mergeability_then_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability_sequences[BATCH_PR] = [
        {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"},
        {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
    ]
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    monkeypatch.setattr(batch_promotion, "_monotonic", lambda: 0.0)
    result = _promote(tmp_path, repo)
    assert result["batch_pr_number"] == BATCH_PR
    assert result["landing_commit"] == LANDING
    assert len(fake.merge_calls) == 1
    assert fake.mergeability_calls == [BATCH_PR, BATCH_PR]
    assert sleep_calls == [batch_promotion.MERGEABILITY_POLL_SLEEP_SECONDS]


def test_promote_waits_through_mergeable_blocked_then_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability_sequences[BATCH_PR] = [
        {"mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED"},
        {"mergeable": "MERGEABLE", "mergeStateStatus": "UNKNOWN"},
        {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
    ]
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    monkeypatch.setattr(batch_promotion, "_monotonic", lambda: 0.0)
    result = _promote(tmp_path, repo)
    assert result["batch_pr_number"] == BATCH_PR
    assert result["landing_commit"] == LANDING
    assert len(fake.merge_calls) == 1
    assert fake.mergeability_calls == [BATCH_PR, BATCH_PR, BATCH_PR]
    assert sleep_calls == [batch_promotion.MERGEABILITY_POLL_SLEEP_SECONDS, batch_promotion.MERGEABILITY_POLL_SLEEP_SECONDS]


def test_promote_fails_closed_on_unknown_mergeability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability[BATCH_PR] = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    monkeypatch.setattr(batch_promotion, "_monotonic", lambda: 0.0)
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "uncertain" in str(excinfo.value)
    assert not fake.merge_calls
    assert len(fake.mergeability_calls) == batch_promotion.MERGEABILITY_POLL_ATTEMPTS
    assert len(sleep_calls) == batch_promotion.MERGEABILITY_POLL_ATTEMPTS - 1
    assert sum(sleep_calls) <= batch_promotion.MERGEABILITY_POLL_MAX_SECONDS


def test_promote_fails_closed_on_persistent_mergeable_blocked_after_bounded_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability[BATCH_PR] = {"mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED"}
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    monkeypatch.setattr(batch_promotion, "_monotonic", lambda: 0.0)
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "uncertain" in str(excinfo.value)
    assert "MERGEABLE/BLOCKED" in str(excinfo.value)
    assert not fake.merge_calls
    assert len(fake.mergeability_calls) == batch_promotion.MERGEABILITY_POLL_ATTEMPTS
    assert len(sleep_calls) == batch_promotion.MERGEABILITY_POLL_ATTEMPTS - 1
    assert sum(sleep_calls) <= batch_promotion.MERGEABILITY_POLL_MAX_SECONDS


def test_promote_bounds_mergeability_poll_by_elapsed_time_without_partial_sleep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.mergeability[BATCH_PR] = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    sleep_calls: list[float] = []
    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        now[0] += seconds + 1.0

    monkeypatch.setattr(batch_promotion, "_sleep", fake_sleep)
    monkeypatch.setattr(batch_promotion, "_monotonic", lambda: now[0])
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "uncertain" in str(excinfo.value)
    assert not fake.merge_calls
    assert 0 < len(fake.mergeability_calls) < batch_promotion.MERGEABILITY_POLL_ATTEMPTS
    assert sleep_calls == [batch_promotion.MERGEABILITY_POLL_SLEEP_SECONDS] * len(sleep_calls)
    assert sum(sleep_calls) <= batch_promotion.MERGEABILITY_POLL_MAX_SECONDS


def test_promote_non_transient_merge_refusal_does_not_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.merge_refusals = ["Head branch was modified. Review and try the merge again."] * 5
    with pytest.raises(batch_promotion.BatchPromotionError) as excinfo:
        _promote(tmp_path, repo)
    assert "batch merge refused after 1 attempt(s)" in str(excinfo.value)
    assert len(fake.merge_calls) == 1


def test_execute_merge_retries_only_transient_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr(batch_promotion, "_sleep", lambda seconds: sleep_calls.append(seconds))
    fake = FakeGh()
    fake.merge_refusals = [
        "the base branch policy prohibits the merge",
        "not mergeable",
    ]
    monkeypatch.setattr(batch_promotion, "_gh", fake)
    result = batch_promotion.execute_merge(repo=REPO, pr_number=BATCH_PR, batch_head=BATCH_HEAD)
    assert result == {"merged": True, "attempts": 3}
    assert len(fake.merge_calls) == 3
    assert sleep_calls == [5, 5]


def test_promote_requires_workflow_pat_when_batch_touches_workflows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.files[BATCH_PR] = [{"filename": ".github/workflows/ci.yml"}]
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "workflow-scoped PAT is missing" in str(excinfo.value)
    assert not fake.status_posts
    assert not fake.merge_calls
    result = _promote(tmp_path, repo, workflow_pat="workflow-pat")
    assert result["batch_pr_number"] == BATCH_PR
    assert fake.merge_envs[-1] == {"GH_TOKEN": "workflow-pat"}


def test_promote_records_late_freeze_event_then_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    monkeypatch.setattr(
        batch_promotion,
        "observe_release_freeze",
        lambda _repo: {"verdict": "frozen", "marker_sha": "abc", "marker_at": "2026-12-19T12:20:00Z"},
    )
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "release freeze verdict" in str(excinfo.value)
    assert not fake.merge_calls
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    late = manifest["batches"][BATCH_ID]["late_events"]
    assert any(event["kind"] == "freeze" for event in late)


# --- late source changes do not veto the landed batch -----------------------


def test_late_source_change_after_transfer_is_recorded_and_does_not_veto_landing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    head = fake.pulls[BATCH_PR]["head_sha"]
    fake.pulls[101]["head_sha"] = OUTDATED_HEAD
    fake.add_review(101, reviewer="author-two", state="COMMENTED", commit_id="", submitted_at="2026-12-19T12:15:00Z")
    fake.pulls[102]["state"] = "closed"
    fake.pulls[102]["closed_at"] = "2026-12-19T12:20:00Z"
    result = _promote(tmp_path, repo)
    assert result["batch_head"] == head
    assert len(fake.merge_calls) == 1
    kinds = {event["kind"] for event in result["late_events"]}
    assert {"source_change", "review", "closure"} <= kinds
    assert result["alerts"]
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"][BATCH_ID]
    assert batch["batch_head"] == head
    assert batch["authority_transfer"]["batch_head"] == head
    assert batch["approval"]["batch_head"] == head
    assert batch["late_events"] == result["late_events"]
    # The workflow records landing after the tree proof; a late source change
    # must not prevent or alter that landing record.
    state_path, _ref_path = _state_paths(tmp_path)
    local = batch_state.load_manifest(state_path)
    batch_state.record_landing(local, BATCH_ID, landing_commit=LANDING)
    batch_state.save_manifest(state_path, local)
    landed = batch_state.load_manifest(state_path)["batches"][BATCH_ID]
    assert landed["status"] == batch_state.BATCH_LANDED
    assert landed["landing_commit"] == LANDING
    assert landed["late_events"] == result["late_events"]


def test_cli_transfer_and_promote_write_github_outputs_and_alert_late_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    # Replace the local durable state with the freshly fetched transfer state so
    # the CLI can run both subcommands end-to-end from the state branch.
    state_path, ref_path = _state_paths(tmp_path)
    state_path.unlink(missing_ok=True)
    ref_path.unlink(missing_ok=True)
    transfer_out = tmp_path / "transfer.out"
    transfer_args = [
        "transfer",
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--state-branch",
        "merge-train-state",
        "--path-in-branch",
        "batch_state.json",
        "--batch-id",
        BATCH_ID,
        "--repo",
        REPO,
        "--github-output",
        str(transfer_out),
    ]
    assert batch_promotion.main(transfer_args) == 0
    transfer_outputs = transfer_out.read_text(encoding="utf-8")
    assert "authority_transfer=present" in transfer_outputs
    fake.pulls[101]["head_sha"] = OUTDATED_HEAD
    promote_out = tmp_path / "promote.out"
    promote_args = [
        "promote",
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--state-branch",
        "merge-train-state",
        "--path-in-branch",
        "batch_state.json",
        "--batch-id",
        BATCH_ID,
        "--repo",
        REPO,
        "--github-output",
        str(promote_out),
    ]
    assert batch_promotion.main(promote_args) == 0
    outputs = promote_out.read_text(encoding="utf-8")
    assert "gh_merged_pr_nums=101 102" in outputs
    assert f"batch_pr_number={BATCH_PR}" in outputs
    assert "late_events=1" in outputs
    captured = capsys.readouterr()
    assert "::warning::batch_promotion: late source_change event after authority transfer" in captured.out


# --- fail closed on malformed / unknown state ---------------------------------


def test_promote_fails_closed_on_malformed_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, _base = _repo_with_remote(tmp_path)
    state_path, ref_path = _state_paths(tmp_path)
    state_path.write_text("{not json", encoding="utf-8")
    batch_state.write_state_ref(ref_path, BASE)
    fake = _default_fake()
    _patch_env(monkeypatch, fake, main_holder={"sha": BASE})
    with pytest.raises(batch_promotion.batch_state.BatchStateError):
        _promote(tmp_path, repo)
    assert not fake.merge_calls
    assert not fake.status_posts


def test_promote_fails_closed_on_uncertain_or_unknown_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    state = _reserved_state(base_sha, head=head)
    batch_state.record_authority_transfer(state, BATCH_ID, batch_head=head, transferred_at="2026-12-19T12:00:00Z")
    batch_state.reconcile_state(state, landed_commits={}, live_batch_ids=())
    _seed_state(repo, state)
    fake = _default_fake(head=head)
    _patch_env(monkeypatch, fake, main_holder={"sha": base_sha}, now="2026-12-19T12:40:00Z")
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "uncertain" in str(excinfo.value)
    assert not fake.merge_calls


def test_promote_fails_closed_on_foreign_batch_pr_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.pulls[BATCH_PR]["author_login"] = "someone-else"
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "failed verification" in str(excinfo.value)
    assert not fake.merge_calls


def test_promote_fails_closed_when_batch_branch_head_moved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    _git(repo, "checkout", "-q", "-B", BRANCH, fake.pulls[BATCH_PR]["head_sha"])
    _git(repo, "commit", "-q", "--allow-empty", "-m", "late push to batch branch")
    _git(repo, "push", "-q", "--force", "origin", f"{BRANCH}:refs/heads/{BRANCH}")
    _git(repo, "checkout", "-q", "main")
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "outdated batch branch head" in str(excinfo.value)
    assert not fake.merge_calls


def test_repair_commit_authors_are_collected_for_independence() -> None:
    fake = FakeGh()
    sha = "a" * 40
    fake.commit_authors[sha] = {
        "author": {"login": "repair-agent"},
        "committer": {"login": "merge-bot"},
        "commit": {"author": {"name": "Repair", "email": "repair@example.com"}},
    }
    original_gh = batch_promotion._gh
    try:
        batch_promotion._gh = fake  # type: ignore[assignment]
        authors = batch_promotion._repair_commit_authors(REPO, sha)
    finally:
        batch_promotion._gh = original_gh
    assert "repair-agent" in authors
    assert "merge-bot" in authors


# --- real batch lifecycle: producers are required before promotion ----------


def test_batch_lifecycle_blocks_until_review_and_prove_checks_are_produced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No promotion without the real producers; it proceeds once both exist.

    The batch PR is created with GITHUB_TOKEN (no pull_request events fire), so
    the merge train explicitly dispatches prove-the-fix and pr-review for the
    batch head. This walks the real lifecycle: with neither producer present
    promotion fails closed; with only an independent APPROVED review it still
    blocks on the missing Prove the fix marker; once the check run succeeds on
    the exact batch head the single protected merge executes.
    """
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _reserved_state(base_sha, head=head))
    fake = FakeGh()
    fake.add_pull(BATCH_PR, head_sha=head)
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=S1)
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=S2)
    for number, sha in ((101, S1), (102, S2)):
        fake.add_review(number, reviewer="farna-reviewbot", commit_id=sha, submitted_at="2026-12-18T10:00:00Z")
        fake.review_decisions[number] = "APPROVED"
    fake.review_decisions[BATCH_PR] = "REVIEW_REQUIRED"
    fake.files[BATCH_PR] = [{"filename": "docs/readme.md"}]
    fake.mergeability[BATCH_PR] = {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
    main_holder = {"sha": base_sha}
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:00:00Z")
    _transfer(tmp_path, repo)
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:40:00Z")

    with pytest.raises(batch_promotion.PromotionBlockedError) as no_review:
        _promote(tmp_path, repo)
    assert "fresh independent approval gate failed" in str(no_review.value)
    assert "no APPROVED review exists" in str(no_review.value)
    assert not fake.status_posts
    assert not fake.merge_calls

    fake.add_review(BATCH_PR, reviewer="farna-reviewbot", commit_id=head, submitted_at="2026-12-19T12:30:00Z")
    fake.review_decisions[BATCH_PR] = "APPROVED"
    with pytest.raises(batch_promotion.PromotionBlockedError) as no_prove:
        _promote(tmp_path, repo)
    assert "required checks gate failed before merge-gate post" in str(no_prove.value)
    assert "Prove the fix marker" in str(no_prove.value)
    assert not fake.status_posts
    assert not fake.merge_calls

    fake.add_required_checks(head)
    fake.on_merge = lambda: main_holder.__setitem__("sha", LANDING)
    result = _promote(tmp_path, repo)
    assert result["landing_commit"] == LANDING
    assert result["merge_attempts"] == 1
    assert len(fake.merge_calls) == 1
    assert len(fake.status_posts) == 1
    assert fake.status_posts[0]["context"] == "merge-gate/verified"
    assert fake.status_posts[0]["state"] == "success"


def test_wait_for_prove_fix_check_polls_until_the_check_completes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGh()
    fake.add_required_checks(BATCH_HEAD, prove="SUCCESS")
    states_seen: list[int] = []

    def _populate_then_sleep(_seconds: float) -> None:
        states_seen.append(len(states_seen) + 1)
        if len(states_seen) == 2:
            fake.add_required_checks(BATCH_HEAD, prove="SUCCESS")

    fake.check_runs = {}
    monkeypatch.setattr(batch_promotion, "_gh", fake)
    monkeypatch.setattr(batch_promotion, "_sleep", _populate_then_sleep)
    result = batch_promotion.wait_for_prove_fix_check(REPO, BATCH_HEAD)
    assert result["state"] == "success"
    assert result["attempts"] == 3
    assert states_seen == [1, 2]


def test_promote_clears_merge_gate_when_the_protected_merge_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch)
    fake.merge_refusals = ["Head branch was modified. Review and try the merge again."]
    with pytest.raises(batch_promotion.BatchPromotionError) as excinfo:
        _promote(tmp_path, repo)
    assert "batch merge refused after 1 attempt(s)" in str(excinfo.value)
    assert len(fake.merge_calls) == 1
    assert any(post["context"] == "merge-gate/verified" and post["state"] == "failure" for post in fake.status_posts)


# --- post-landing source closure (FAR-3472 / ADR 074 decision 8) -----------


def _commit_on_branch(repo: Path, base_sha: str, branch: str, relpath: str, content: str, message: str) -> str:
    _git(repo, "checkout", "-q", "-B", branch, base_sha)
    target = repo / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", relpath)
    _git(repo, "commit", "-q", "-m", message)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    _git(repo, "checkout", "-q", base_sha)
    return sha


def _advance_branch(repo: Path, branch: str, relpath: str, content: str, message: str) -> str:
    _git(repo, "checkout", "-q", branch)
    (repo / relpath).write_text(content, encoding="utf-8")
    _git(repo, "add", relpath)
    _git(repo, "commit", "-q", "-m", message)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    _git(repo, "checkout", "-q", "main")
    return sha


def _landed_state_with_heads(base_sha: str, heads: list[str]) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    sources = [{"number": 101 + index, "head_sha": head} for index, head in enumerate(heads)]
    batch_state.reserve_sources(state, BATCH_ID, base_sha=base_sha, sources=sources)
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.register_artefact(state, BATCH_PR, head_sha=BATCH_HEAD, batch_id=BATCH_ID)
    batch_state.record_landing(state, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    return state


def _close_sources(tmp_path: Path, repo: Path) -> dict[str, Any]:
    return batch_promotion.close_landed_source_prs(
        repo=REPO,
        batch_id=BATCH_ID,
        state_path=tmp_path / "state.json",
        ref_path=tmp_path / "state.ref",
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
    )


def test_close_landed_source_prs_closes_unchanged_sources_and_preserves_newer_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    sha1 = _commit_on_branch(repo, base_sha, "feature/one", "one.txt", "one\n", "one")
    sha2_old = _commit_on_branch(repo, base_sha, "feature/two", "two.txt", "v1\n", "two v1")
    sha2_new = _advance_branch(repo, "feature/two", "two.txt", "v2\n", "two v2")
    _seed_state(repo, _landed_state_with_heads(base_sha, [sha1, sha2_old]))
    fake = FakeGh()
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=sha1)
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=sha2_new)
    fake.add_pull(BATCH_PR, head_sha=BATCH_HEAD)
    monkeypatch.setattr(batch_promotion, "_gh", fake)

    result = _close_sources(tmp_path, repo)
    assert result["closed_prs"] == [101]
    assert [item["number"] for item in result["preserved_prs"]] == [102]
    assert "newer commits" in result["preserved_prs"][0]["reason"]
    assert result["deleted_branches"] == ["feature/one"]
    assert fake.close_calls == [101]
    assert fake.pulls[101]["state"] == "closed"
    assert fake.pulls[102]["state"] == "open"
    assert fake.comment_calls
    assert "batch PR #900" in fake.comment_calls[0][1]
    assert LANDING in fake.comment_calls[0][1]
    assert not _git(repo, "ls-remote", "--heads", "origin", "refs/heads/feature/one")
    assert _git(repo, "ls-remote", "--heads", "origin", "refs/heads/feature/two")

    repeat = _close_sources(tmp_path, repo)
    assert not repeat["closed_prs"]
    assert repeat["already_closed_prs"] == [101]
    assert [item["number"] for item in repeat["preserved_prs"]] == [102]
    assert fake.close_calls == [101]
    assert len(fake.comment_calls) == 1


def test_close_landed_source_prs_is_partial_aware_and_closes_only_landed_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    sha1 = _commit_on_branch(repo, base_sha, "feature/one", "one.txt", "one\n", "one")
    sha2 = _commit_on_branch(repo, base_sha, "feature/two", "two.txt", "two\n", "two")
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base_sha,
        sources=[{"number": 101, "head_sha": sha1}, {"number": 102, "head_sha": sha2}],
    )
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.register_artefact(state, BATCH_PR, head_sha=BATCH_HEAD, batch_id=BATCH_ID)
    batch_state.record_partial_landing(state, BATCH_ID, landing_commit=LANDING, merged_prs=[101], approver="merge-queue")
    _seed_state(repo, state)
    fake = FakeGh()
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=sha1)
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=sha2)
    fake.add_pull(BATCH_PR, head_sha=BATCH_HEAD)
    monkeypatch.setattr(batch_promotion, "_gh", fake)

    result = _close_sources(tmp_path, repo)
    assert result["closed_prs"] == [101]
    assert not result["preserved_prs"]
    assert fake.close_calls == [101]
    assert fake.pulls[102]["state"] == "open"
    assert _git(repo, "ls-remote", "--heads", "origin", "refs/heads/feature/two")


def test_close_landed_source_prs_keeps_a_branch_that_is_an_open_stacked_pr_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    sha1 = _commit_on_branch(repo, base_sha, "feature/one", "one.txt", "one\n", "one")
    _seed_state(repo, _landed_state_with_heads(base_sha, [sha1]))
    fake = FakeGh()
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=sha1)
    fake.add_pull(700, author_login="author-one", head_ref="feature/child", head_sha=_sha("c"), base_ref="feature/one")
    fake.add_pull(BATCH_PR, head_sha=BATCH_HEAD)
    monkeypatch.setattr(batch_promotion, "_gh", fake)

    result = _close_sources(tmp_path, repo)
    assert result["closed_prs"] == [101]
    assert not result["deleted_branches"]
    assert any(item["number"] == 101 and "stacked PR" in item["reason"] for item in result["preserved_prs"])
    assert _git(repo, "ls-remote", "--heads", "origin", "refs/heads/feature/one")


def test_close_landed_source_prs_resumes_a_closed_pr_with_a_remaining_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    sha1 = _commit_on_branch(repo, base_sha, "feature/one", "one.txt", "one\n", "one")
    _seed_state(repo, _landed_state_with_heads(base_sha, [sha1]))
    fake = FakeGh()
    fake.add_pull(101, state="closed", author_login="author-one", head_ref="feature/one", head_sha=sha1)
    fake.add_pull(BATCH_PR, head_sha=BATCH_HEAD)
    monkeypatch.setattr(batch_promotion, "_gh", fake)

    result = _close_sources(tmp_path, repo)
    assert not result["closed_prs"]
    assert result["already_closed_prs"] == [101]
    assert result["deleted_branches"] == ["feature/one"]
    assert not fake.close_calls
    assert not fake.comment_calls
    assert not _git(repo, "ls-remote", "--heads", "origin", "refs/heads/feature/one")


# --- FAR-3475: repair evidence gate before landing --------------------------


def _complete_repair_state(base_sha: str, repaired_head: str) -> dict[str, Any]:
    composition = "c" * 64
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base_sha,
        sources=[{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}],
    )
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=OUTDATED_HEAD)
    batch_state.record_repair_publication(
        state,
        BATCH_ID,
        composition_fingerprint=composition,
        base_sha=base_sha,
        candidate_sha=OUTDATED_HEAD,
        repair_commit=repaired_head,
        repaired_head=repaired_head,
        patch_sha256="d" * 64,
        files=["backend/src/farna/example.py"],
        published_by=TRUSTED_PUBLISHER,
        applied_at="2026-12-19T12:00:00Z",
    )
    batch_state.record_reviewer_decision(
        state,
        BATCH_ID,
        batch_head=repaired_head,
        repair_commit=repaired_head,
        composition_fingerprint=composition,
        candidate_sha=OUTDATED_HEAD,
        reviewer="farna-reviewbot",
        decision="approved",
        source_prs=[101, 102],
        combined_diff_sha256="e" * 64,
        decided_at="2026-12-19T12:20:00Z",
    )
    batch_state.record_repair_validation(
        state,
        BATCH_ID,
        head_sha=repaired_head,
        repair_commit=repaired_head,
        composition_fingerprint=composition,
        run_id="9001",
        run_url="https://example.test/run/9001",
        outcome="success",
        failed_jobs=[],
        completed_at="2026-12-19T12:35:00Z",
    )
    batch_state.register_artefact(state, BATCH_PR, head_sha=repaired_head, batch_id=BATCH_ID)
    return state


def test_promote_blocks_repaired_batch_with_missing_repair_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, fake, _main = _setup_transferred(tmp_path, monkeypatch, repair_commit="7" * 40)
    with pytest.raises(batch_promotion.PromotionBlockedError) as excinfo:
        _promote(tmp_path, repo)
    assert "repair evidence gate failed" in str(excinfo.value)
    assert not fake.merge_calls


def test_promote_lands_repaired_batch_with_complete_green_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha)
    _seed_state(repo, _complete_repair_state(base_sha, head))
    fake = _default_fake(head=head)
    fake.commit_authors[head] = {
        "author": {"login": "github-actions[bot]"},
        "committer": {"login": "github-actions[bot]"},
        "commit": {"author": {"name": TRUSTED_PUBLISHER, "email": "bot@farna.dev"}},
    }
    main_holder = {"sha": base_sha}
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:00:00Z")
    _transfer(tmp_path, repo)
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:40:00Z")
    fake.on_merge = lambda: main_holder.__setitem__("sha", LANDING)
    result = _promote(tmp_path, repo)
    assert result["batch_head"] == head
    assert len(fake.merge_calls) == 1


def _excluded_source_state(base_sha: str, *, head: str) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    bad_head = _sha("3")
    sources = [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}, {"number": 103, "head_sha": bad_head}]
    batch_state.reserve_sources(state, BATCH_ID, base_sha=base_sha, sources=sources)
    batch_state.record_build_sources(
        state,
        BATCH_ID,
        merged_prs=[101, 102],
        squash_commits={101: _sha("5"), 102: _sha("6")},
    )
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=head)
    batch_state.register_artefact(state, BATCH_PR, head_sha=head, batch_id=BATCH_ID)
    return state


def test_transfer_and_promote_ignore_a_build_excluded_released_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    head = _make_batch_branch(repo, base_sha=base_sha, numbers=(101, 102))
    state = _excluded_source_state(base_sha, head=head)
    assert [source["state"] for source in state["batches"][BATCH_ID]["sources"]] == [
        batch_state.SOURCE_VALIDATING,
        batch_state.SOURCE_VALIDATING,
        batch_state.SOURCE_RELEASED,
    ]
    _seed_state(repo, state)
    fake = _default_fake(head=head)
    assert 103 not in fake.pulls
    main_holder = {"sha": base_sha}
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:00:00Z")
    transferred = _transfer(tmp_path, repo)
    assert transferred["transferred"] is True
    manifest = batch_state.load_manifest(_state_paths(tmp_path)[0])
    transfer = manifest["batches"][BATCH_ID]["authority_transfer"]
    assert transfer["sources"] == [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}]
    _patch_env(monkeypatch, fake, main_holder=main_holder, now="2026-12-19T12:40:00Z")
    fake.on_merge = lambda: main_holder.__setitem__("sha", LANDING)
    result = _promote(tmp_path, repo)
    assert result["merged_source_numbers"] == [101, 102]
    assert len(fake.merge_calls) == 1
    assert not any("103" in " ".join(call) for call in fake.calls)
    state_path, _ref = _state_paths(tmp_path)
    manifest = batch_state.load_manifest(state_path)
    batch_state.record_landing(manifest, BATCH_ID, landing_commit=LANDING)
    batch_state.save_manifest(state_path, manifest)
    repeat = _promote(tmp_path, repo)
    assert repeat["already_landed"] is True
    assert repeat["merged_source_numbers"] == [101, 102]
    assert len(fake.merge_calls) == 1


def test_close_landed_source_prs_leaves_build_excluded_released_source_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _remote, base_sha = _repo_with_remote(tmp_path)
    sha1 = _commit_on_branch(repo, base_sha, "feature/one", "one.txt", "one\n", "one")
    sha2 = _commit_on_branch(repo, base_sha, "feature/two", "two.txt", "two\n", "two")
    sha3 = _commit_on_branch(repo, base_sha, "feature/three", "three.txt", "three\n", "three")
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base_sha,
        sources=[
            {"number": 101, "head_sha": sha1},
            {"number": 102, "head_sha": sha2},
            {"number": 103, "head_sha": sha3},
        ],
    )
    batch_state.record_build_sources(
        state,
        BATCH_ID,
        merged_prs=[101, 102],
        squash_commits={101: _sha("5"), 102: _sha("6")},
    )
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.register_artefact(state, BATCH_PR, head_sha=BATCH_HEAD, batch_id=BATCH_ID)
    batch_state.record_landing(state, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    _seed_state(repo, state)
    fake = FakeGh()
    fake.add_pull(101, author_login="author-one", head_ref="feature/one", head_sha=sha1)
    fake.add_pull(102, author_login="author-two", head_ref="feature/two", head_sha=sha2)
    fake.add_pull(103, author_login="author-three", head_ref="feature/three", head_sha=sha3)
    fake.add_pull(BATCH_PR, head_sha=BATCH_HEAD)
    monkeypatch.setattr(batch_promotion, "_gh", fake)

    result = _close_sources(tmp_path, repo)
    assert result["closed_prs"] == [101, 102]
    assert fake.pulls[103]["state"] == "open"
    assert fake.close_calls == [101, 102]
    assert not any("103" in " ".join(call) for call in fake.calls)


def test_source_eligibility_rejects_a_batch_with_no_included_sources() -> None:
    batch = {
        "sources": [
            {"number": 103, "head_sha": _sha("3"), "squash_commit": None, "state": batch_state.SOURCE_RELEASED},
        ]
    }
    problems = batch_promotion.source_eligibility_problems(batch, {}, freeze_verdict="open")
    assert any("no included source PRs" in problem for problem in problems)
