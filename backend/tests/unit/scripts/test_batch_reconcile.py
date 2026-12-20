"""Executable tests for .github/scripts/batch_reconcile.py (FAR-3473).

Covers the durable post-landing delivery reconciliation:

* verified landed-tree equality and the stored delivery manifest (source PRs,
  reviewed commits, squash commits, validation run, landing commit, changelog
  labels and referenced issues/tickets);
* closing unchanged source PRs with the landed-via-batch label and one comment
  linking the batch PR, landing commit and validation run;
* leaving a source PR with newer commits open and marking only the delivered
  reviewed revision;
* idempotent repeat reconciliation with no duplicate labels/comments/closes;
* GitHub closing keywords from reviewed source PRs (batch PR ignored) and
  partial-aware Linear closure from FAR ids;
* crash recovery between the protected merge and bookkeeping without a second
  merge;
* the CLI report, GitHub outputs and step summary.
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


batch_reconcile = _load("batch_reconcile.py")
batch_state = batch_reconcile.batch_state
batch_promotion = _load("batch_promotion.py")
eligibility = _load("merge_train_eligibility.py")


def _sha(char: str) -> str:
    return char * 40


BASE = _sha("b")
S1 = _sha("1")
S2 = _sha("2")
SQUASH1 = _sha("c")
SQUASH2 = _sha("d")
REPO = "owner/name"
BRANCH = "merge-train-reconcile-1"
BATCH_ID = "reconcile-1"
BATCH_PR = 900
LEGACY_BATCH_ID = "merge-train-50572254385"
LEGACY_SOURCE = 4487
LEGACY_SOURCE_HEAD = _sha("4")
LEGACY_SQUASH = _sha("5")
LEGACY_BATCH_HEAD = _sha("6")
LEGACY_LANDING = _sha("7")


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


def _repo_with_batch_landed(tmp_path: Path, *, mismatch_tree: bool = False) -> tuple[Path, Path, str, str, str]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir(parents=True)
    repo.mkdir(parents=True)
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "push", "-q", "-u", "origin", "main")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", BRANCH, base)
    (repo / "delivered.txt").write_text("delivered\n", encoding="utf-8")
    _git(repo, "add", "delivered.txt")
    _git(repo, "commit", "-q", "-m", "squash! Merge PR #101")
    batch_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--squash", "-q", BRANCH)
    _git(repo, "commit", "-q", "-m", "feat: deliver batch (#900)")
    landing = _git(repo, "rev-parse", "HEAD")
    if mismatch_tree:
        (repo / "mismatch.txt").write_text("different tree\n", encoding="utf-8")
        _git(repo, "add", "mismatch.txt")
        _git(repo, "commit", "-q", "-m", "unexpected extra content")
        landing = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    return repo, remote, base, batch_head, landing


def _landed_state(
    base: str,
    batch_head: str,
    landing: str,
    *,
    entries: tuple[tuple[int, str, str], ...] = ((101, S1, SQUASH1), (102, S2, SQUASH2)),
    land: bool = True,
    partial_merged: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base,
        sources=[{"number": number, "head_sha": head} for number, head, _squash in entries],
    )
    batch_state.record_squash_commits(state, BATCH_ID, {number: squash for number, _head, squash in entries})
    batch_state.record_validation_attempt(state, BATCH_ID, "run-1-attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=batch_head)
    batch_state.record_approval(state, BATCH_ID, batch_head=batch_head, approver="farna-reviewbot")
    batch_state.record_authority_transfer(state, BATCH_ID, batch_head=batch_head, transferred_at="2026-12-19T12:00:00Z")
    batch_state.register_artefact(state, BATCH_PR, head_sha=batch_head, batch_id=BATCH_ID)
    if partial_merged is not None:
        batch_state.record_partial_landing(state, BATCH_ID, landing_commit=landing, merged_prs=partial_merged)
    elif land:
        batch_state.record_landing(state, BATCH_ID, landing_commit=landing)
    return state


def _add_legacy_landed_batch(state: dict[str, Any], *, base: str, partial: bool = False) -> None:
    """Add a pre-manifest record shaped like the live legacy batch."""
    state["revision"] = max(int(state.get("revision", 0)), 15)
    sources = [
        {
            "number": LEGACY_SOURCE,
            "head_sha": LEGACY_SOURCE_HEAD,
            "squash_commit": LEGACY_SQUASH,
            "state": batch_state.SOURCE_LANDED,
        }
    ]
    if partial:
        sources.append(
            {
                "number": LEGACY_SOURCE + 1,
                "head_sha": _sha("8"),
                "squash_commit": None,
                "state": batch_state.SOURCE_RELEASED,
            }
        )
    state["batches"][LEGACY_BATCH_ID] = {
        "batch_id": LEGACY_BATCH_ID,
        "status": batch_state.BATCH_PARTIALLY_LANDED if partial else batch_state.BATCH_LANDED,
        "base_sha": base,
        "sources": sources,
        "batch_head": LEGACY_BATCH_HEAD,
        "validation_attempts": [
            {
                "attempt_key": "run-50572254385-attempt-1",
                "head_sha": LEGACY_BATCH_HEAD,
                "outcome": batch_state.ATTEMPT_STARTED,
            }
        ],
        "approval": None,
        "landing_commit": LEGACY_LANDING,
        "reason": "partial landing" if partial else "",
        "created_revision": 15,
    }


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
    """In-memory GitHub stand-in for batch_reconcile calls."""

    def __init__(self, repo: str = REPO) -> None:
        self.repo = repo
        self.pulls: dict[int, dict[str, Any]] = {}
        self.issues: dict[int, dict[str, Any]] = {}
        self.labels: dict[int, set[str]] = {}
        self.repo_labels: set[str] = set()
        self.comments: dict[int, list[str]] = {}
        self.calls: list[tuple[str, ...]] = []
        self.added_labels: list[tuple[int, str]] = []
        self.posted_comments: list[tuple[int, str]] = []
        self.prs_closed: list[int] = []
        self.issues_closed: list[int] = []

    def add_pull(
        self,
        number: int,
        *,
        state: str = "open",
        merged: bool = False,
        merge_commit_sha: str | None = None,
        head_sha: str,
        title: str = "",
        body: str = "",
        labels: tuple[str, ...] = (),
        comments: tuple[str, ...] = (),
    ) -> None:
        self.pulls[number] = {
            "number": number,
            "state": state,
            "merged": merged,
            "merge_commit_sha": merge_commit_sha,
            "head": {"sha": head_sha},
            "title": title,
            "body": body,
        }
        self.labels.setdefault(number, set()).update(labels)
        self.comments.setdefault(number, []).extend(comments)

    def add_issue(self, number: int, *, state: str = "open", labels: tuple[str, ...] = ()) -> None:
        self.issues[number] = {"state": state}
        self.labels.setdefault(number, set()).update(labels)

    def __call__(self, *args: str) -> str:
        self.calls.append(tuple(args))
        if args[0] == "api":
            return self._api(list(args[1:]))
        if args[0] == "issue":
            return self._issue(list(args[1:]))
        if args[0] == "pr" and args[1] == "close":
            number = int(args[2])
            pull = self.pulls[number]
            if pull["state"] == "open":
                pull["state"] = "closed"
                self.prs_closed.append(number)
            return ""
        raise AssertionError(f"unexpected gh call: {args!r}")

    def _api(self, args: list[str]) -> str:
        method = "GET"
        if "--method" in args:
            method = args[args.index("--method") + 1]
        fields: dict[str, str] = {}
        for index, token in enumerate(args):
            if token == "-f" and index + 1 < len(args):
                key, _, value = args[index + 1].partition("=")
                fields[key] = value
        endpoint = next(token for token in args if token.startswith("repos/"))
        rest = endpoint.removeprefix(f"repos/{self.repo}/")
        if rest.startswith("pulls/"):
            number = int(rest.split("/")[1].split("?", 1)[0])
            return json.dumps(self.pulls[number])
        if rest.startswith("issues/"):
            parts = rest.split("/")
            number = int(parts[1].split("?", 1)[0])
            if len(parts) >= 3 and parts[2].startswith("labels"):
                if method == "POST":
                    label = fields["labels[]"]
                    self.labels.setdefault(number, set()).add(label)
                    self.added_labels.append((number, label))
                    return json.dumps([{"name": name} for name in sorted(self.labels[number])])
                return json.dumps([{"name": name} for name in sorted(self.labels.get(number, set()))])
            if len(parts) >= 3 and parts[2].startswith("comments"):
                if method == "POST":
                    body = fields["body"]
                    self.comments.setdefault(number, []).append(body)
                    self.posted_comments.append((number, body))
                    return json.dumps({"id": len(self.comments[number])})
                return json.dumps([{"body": body} for body in self.comments.get(number, [])])
            issue = self.issues.get(number)
            if issue is not None:
                return json.dumps({"number": number, "state": issue["state"]})
            pull = self.pulls[number]
            return json.dumps({"number": number, "state": pull["state"]})
        if rest.startswith("labels/"):
            name = rest.removeprefix("labels/")
            if name in self.repo_labels:
                return json.dumps({"name": name})
            raise batch_reconcile.ReconciliationError("gh api failed (1): gh: Not Found (HTTP 404)")
        if rest == "labels" and method == "POST":
            name = fields["name"]
            if name in self.repo_labels:
                raise batch_reconcile.ReconciliationError("gh api failed (1): already exists")
            self.repo_labels.add(name)
            return json.dumps({"name": name})
        raise AssertionError(f"unexpected gh api endpoint: {endpoint}")

    def _issue(self, args: list[str]) -> str:
        action = args[0]
        number = int(args[1])
        if action == "comment":
            body = args[args.index("--body") + 1]
            self.comments.setdefault(number, []).append(body)
            self.posted_comments.append((number, body))
            return ""
        if action == "close":
            self.issues.setdefault(number, {"state": "open"})["state"] = "closed"
            self.issues_closed.append(number)
            return ""
        raise AssertionError(f"unexpected gh issue call: {args!r}")


class FakeLinear:
    """In-memory Linear GraphQL stand-in."""

    def __init__(self) -> None:
        self.by_identifier: dict[str, dict[str, Any]] = {}
        self.by_id: dict[str, dict[str, Any]] = {}
        self.state_updates: list[str] = []
        self.posted_comments: list[str] = []

    def add_ticket(self, identifier: str, *, state: str = "In Progress", with_done: bool = True) -> None:
        ticket = {
            "id": f"lin-{identifier}",
            "identifier": identifier,
            "state": state,
            "with_done": with_done,
            "comments": [],
        }
        self.by_identifier[identifier] = ticket
        self.by_id[ticket["id"]] = ticket

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if "issueUpdate" in query:
            ticket = self.by_id[variables["id"]]
            ticket["state"] = "Done"
            self.state_updates.append(ticket["identifier"])
            return {"issueUpdate": {"success": True}}
        if "commentCreate" in query:
            ticket = self.by_id[variables["issueId"]]
            ticket["comments"].append(variables["body"])
            self.posted_comments.append(ticket["identifier"])
            return {"commentCreate": {"success": True}}
        ticket = self.by_identifier.get(str(variables["identifier"]))
        if ticket is None:
            return {"issue": None}
        states = [{"id": "done-1", "name": "Done"}] if ticket["with_done"] else []
        return {
            "issue": {
                "id": ticket["id"],
                "identifier": ticket["identifier"],
                "state": {"name": ticket["state"]},
                "team": {"states": {"nodes": states}},
                "comments": {"nodes": [{"body": body} for body in ticket["comments"]]},
            }
        }


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    entries: tuple[tuple[int, str, str], ...] = ((101, S1, SQUASH1), (102, S2, SQUASH2)),
    land: bool = True,
    partial_merged: tuple[int, ...] | None = None,
    crashed: bool = False,
    mismatch_tree: bool = False,
    linear_configured: bool = True,
    with_legacy_batch: bool = False,
    partial_legacy_batch: bool = False,
    include_current: bool = True,
    strip_artefacts: bool = False,
) -> tuple[Path, str, str, str, dict[str, Any], FakeGh, FakeLinear, Path, Path]:
    repo, _remote, base, batch_head, landing = _repo_with_batch_landed(tmp_path, mismatch_tree=mismatch_tree)
    state = _landed_state(base, batch_head, landing, entries=entries, land=land, partial_merged=partial_merged) if include_current else batch_state.initial_manifest()
    if with_legacy_batch:
        _add_legacy_landed_batch(state, base=base, partial=partial_legacy_batch)
    if strip_artefacts:
        state["artefacts"] = {}
    _seed_state(repo, state)
    fake_gh = FakeGh()
    if land or crashed:
        fake_gh.add_pull(
            BATCH_PR,
            state="closed",
            merged=True,
            merge_commit_sha=landing,
            head_sha=batch_head,
            title="Merge train batch",
            body="Closes #999",
        )
    else:
        fake_gh.add_pull(
            BATCH_PR,
            state="open",
            merged=False,
            merge_commit_sha=None,
            head_sha=batch_head,
            title="Merge train batch",
            body="Closes #999",
        )
    fake_linear = FakeLinear()
    monkeypatch.setattr(batch_reconcile, "_gh", fake_gh)
    monkeypatch.setattr(batch_reconcile, "_linear_graphql", fake_linear)
    monkeypatch.setattr(batch_reconcile, "_now_iso", lambda: "2026-12-19T12:30:00Z")
    if linear_configured:
        monkeypatch.setenv("LINEAR_API_KEY", "test-linear-key")
    else:
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    return repo, base, batch_head, landing, state, fake_gh, fake_linear, state_path, ref_path


def _reconcile(
    repo: Path,
    state_path: Path,
    ref_path: Path,
    *,
    batch_id: str | None = BATCH_ID,
) -> dict[str, Any]:
    return batch_reconcile.reconcile(
        repo=REPO,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
        batch_id=batch_id,
    )


# --- pure extractors --------------------------------------------------------


def test_closing_references_ignore_fenced_code_and_support_lists() -> None:
    text = "Fixes #12, #13 and resolves: #14\n```\nCloses #999\n```\nunrelated #998\nCloses #12 and #15\n"
    assert batch_reconcile.extract_closing_references(text) == [12, 13, 14, 15]
    assert not batch_reconcile.extract_closing_references("```\nCloses #1\n```")


def test_linear_ids_and_partial_title_extraction() -> None:
    assert batch_reconcile.extract_linear_ids("feat: FAR-22 then far-3 then FAR-22") == ["FAR-3", "FAR-22"]
    assert batch_reconcile.is_partial_title("feat(FAR-1) [Partial]: slice")
    assert not batch_reconcile.is_partial_title("feat(FAR-1): complete")


# --- landed tree verification and manifest ---------------------------------


def test_reconcile_stores_durable_delivery_manifest_and_closes_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base, _batch_head, landing, _state, fake_gh, fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    fake_gh.add_pull(
        101,
        head_sha=S1,
        title="feat(FAR-123): add delivery record",
        body="Closes #55\nCloses: #56",
        labels=("changelog: feature",),
    )
    fake_gh.add_pull(
        102,
        head_sha=S2,
        title="fix(FAR-456): reconcile delivery",
        body="Fixes #56, #57",
        labels=("changelog: fix",),
    )
    for number in (55, 56, 57, 999):
        fake_gh.add_issue(number)
    fake_linear.add_ticket("FAR-123")
    fake_linear.add_ticket("FAR-456")

    result = _reconcile(repo, state_path, ref_path)

    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"][BATCH_ID]
    delivery = batch["delivery"]
    assert delivery["batch_pr_number"] == BATCH_PR
    assert delivery["reviewed_commits"] == [S1, S2]
    assert delivery["squash_commits"] == [SQUASH1, SQUASH2]
    assert delivery["validation_run"] == "run-1-attempt-1"
    assert delivery["landing_commit"] == landing
    assert delivery["changelog_labels"] == ["changelog: feature", "changelog: fix"]
    assert delivery["github_issue_references"] == [55, 56, 57]
    assert delivery["linear_ticket_ids"] == ["FAR-123", "FAR-456"]
    assert [entry["number"] for entry in delivery["source_prs"]] == [101, 102]
    assert [entry["status"] for entry in delivery["source_prs"]] == ["delivered", "delivered"]
    assert [entry["reviewed_commit"] for entry in delivery["source_prs"]] == [S1, S2]
    assert all(entry["delivered_revision"] == entry["reviewed_commit"] for entry in delivery["source_prs"])
    assert fake_gh.pulls[101]["state"] == "closed"
    assert fake_gh.pulls[102]["state"] == "closed"
    assert "landed-via-batch" in fake_gh.labels[101]
    assert "landed-via-batch" in fake_gh.labels[102]
    assert "landed-via-batch" in fake_gh.repo_labels
    comment_101 = fake_gh.comments[101][0]
    assert "merge-train batch PR #900" in comment_101
    assert landing in comment_101
    assert "run-1-attempt-1" in comment_101
    assert S1 in comment_101
    assert fake_gh.comments[102]
    assert fake_gh.issues[55]["state"] == "closed"
    assert fake_gh.issues[56]["state"] == "closed"
    assert fake_gh.issues[57]["state"] == "closed"
    assert fake_gh.issues[999]["state"] == "open"
    assert fake_linear.by_identifier["FAR-123"]["state"] == "Done"
    assert fake_linear.by_identifier["FAR-456"]["state"] == "Done"
    report = result["reconciled_batches"][0]
    assert report["closed_source_prs"] == [101, 102]
    assert report["closed_github_issues"] == [55, 56, 57]
    assert report["closed_linear_tickets"] == ["FAR-123", "FAR-456"]
    assert report["delivery_recorded"] is True
    assert result["changed"] is True
    assert base != landing


def test_reconcile_leaves_newer_source_commits_open_and_marks_only_delivered_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    newer = _sha("f")
    fake_gh.add_pull(101, head_sha=newer, title="feat: newer work", body="Closes #77")
    fake_gh.add_pull(102, head_sha=S2, title="fix: unchanged source", body="")
    fake_gh.add_issue(77)

    result = _reconcile(repo, state_path, ref_path)

    assert fake_gh.pulls[101]["state"] == "open"
    assert "landed-via-batch" not in fake_gh.labels.get(101, set())
    assert not fake_gh.comments.get(101)
    assert fake_gh.pulls[102]["state"] == "closed"
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    delivery = manifest["batches"][BATCH_ID]["delivery"]
    by_number = {entry["number"]: entry for entry in delivery["source_prs"]}
    assert by_number[101]["status"] == "newer-work-preserved"
    assert by_number[101]["reviewed_commit"] == S1
    assert by_number[101]["delivered_revision"] == S1
    assert by_number[102]["status"] == "delivered"
    assert by_number[102]["delivered_revision"] == S2
    report = result["reconciled_batches"][0]
    assert report["preserved_source_prs"] == [101]
    assert report["closed_source_prs"] == [102]
    assert report["landing_commit"] == landing


def test_reconcile_refuses_a_landed_tree_that_differs_from_the_validated_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        mismatch_tree=True,
    )
    fake_gh.add_pull(101, head_sha=S1, title="feat: source", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source", body="")
    with pytest.raises(batch_reconcile.ReconciliationBlockedError) as excinfo:
        _reconcile(repo, state_path, ref_path)
    assert "does not equal the validated batch tree" in str(excinfo.value)
    assert fake_gh.pulls[101]["state"] == "open"
    assert not fake_gh.posted_comments
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID].get("delivery") is None


# --- idempotency ------------------------------------------------------------


def test_repeated_reconciliation_is_idempotent_and_never_duplicates_remote_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    fake_gh.add_pull(101, head_sha=S1, title="feat(FAR-123): source", body="Closes #55", labels=("changelog: feature",))
    fake_gh.add_pull(102, head_sha=S2, title="fix(FAR-456): source", body="Fixes #56")
    fake_gh.add_issue(55)
    fake_gh.add_issue(56)
    fake_linear.add_ticket("FAR-123")
    fake_linear.add_ticket("FAR-456")

    first = _reconcile(repo, state_path, ref_path)
    assert first["changed"] is True
    first_manifest, first_ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    label_writes = len(fake_gh.added_labels)
    comment_writes = len(fake_gh.posted_comments)
    pr_closes = len(fake_gh.prs_closed)
    issue_closes = len(fake_gh.issues_closed)
    linear_updates = len(fake_linear.state_updates)

    second = _reconcile(repo, state_path, ref_path)

    assert second["changed"] is False
    assert second["reconciled_batches"][0]["delivery_recorded"] is False
    assert len(fake_gh.added_labels) == label_writes
    assert len(fake_gh.posted_comments) == comment_writes
    assert len(fake_gh.prs_closed) == pr_closes
    assert len(fake_gh.issues_closed) == issue_closes
    assert len(fake_linear.state_updates) == linear_updates
    second_manifest, second_ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert second_manifest["revision"] == first_manifest["revision"]
    assert second_ref == first_ref
    assert len(fake_gh.comments[101]) == 1
    assert not fake_linear.by_identifier["FAR-123"]["comments"]


def test_run_all_mode_reconciles_only_batches_missing_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    fake_gh.add_pull(101, head_sha=S1, title="feat: source", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source", body="")

    first = _reconcile(repo, state_path, ref_path, batch_id=None)
    assert len(first["reconciled_batches"]) == 1
    assert first["reconciled_batches"][0]["batch_id"] == BATCH_ID
    after_first = len(fake_gh.calls)

    second = _reconcile(repo, state_path, ref_path, batch_id=None)

    assert not second["reconciled_batches"]
    assert second["changed"] is False
    assert len(fake_gh.calls) == after_first


# --- closing keywords and partial-aware Linear ------------------------------


def test_closing_references_close_once_and_batch_pr_keywords_are_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    fake_gh.add_pull(101, head_sha=S1, title="feat: one", body="Closes #77")
    fake_gh.add_pull(102, head_sha=S2, title="feat: two", body="Closes #77")
    fake_gh.add_issue(77)
    fake_gh.add_issue(999)

    _reconcile(repo, state_path, ref_path)
    _reconcile(repo, state_path, ref_path)

    assert fake_gh.issues[77]["state"] == "closed"
    assert fake_gh.issues[999]["state"] == "open"
    assert fake_gh.issues_closed.count(77) == 1
    assert len(fake_gh.comments[77]) == 1
    assert "batch PR #900" in fake_gh.comments[77][0]


def test_partial_source_comments_and_leaves_github_issue_and_linear_ticket_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        entries=((101, S1, SQUASH1),),
    )
    fake_gh.add_pull(
        101,
        head_sha=S1,
        title="feat(FAR-123) [partial]: slice one",
        body="Closes #55",
        labels=("changelog: feature",),
    )
    fake_gh.add_issue(55)
    fake_linear.add_ticket("FAR-123")

    _reconcile(repo, state_path, ref_path)
    _reconcile(repo, state_path, ref_path)

    assert fake_gh.issues[55]["state"] == "open"
    assert len(fake_gh.comments[55]) == 1
    assert "[partial]" in fake_gh.comments[55][0]
    assert fake_linear.by_identifier["FAR-123"]["state"] == "In Progress"
    assert len(fake_linear.by_identifier["FAR-123"]["comments"]) == 1
    assert not fake_linear.state_updates
    assert len(fake_gh.posted_comments) == 2
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    delivery = manifest["batches"][BATCH_ID]["delivery"]
    assert delivery["source_prs"][0]["status"] == "delivered"
    assert fake_gh.pulls[101]["state"] == "closed"


def test_linear_closure_is_partial_aware_and_missing_key_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, fake_gh, fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        entries=((101, S1, SQUASH1), (102, S2, SQUASH2)),
    )
    fake_gh.add_pull(101, head_sha=S1, title="feat(FAR-123): full slice", body="")
    fake_gh.add_pull(102, head_sha=S2, title="feat(FAR-456) [partial]: next slice", body="")
    fake_linear.add_ticket("FAR-123")
    fake_linear.add_ticket("FAR-456")

    _reconcile(repo, state_path, ref_path)

    assert fake_linear.by_identifier["FAR-123"]["state"] == "Done"
    assert fake_linear.by_identifier["FAR-456"]["state"] == "In Progress"
    assert len(fake_linear.by_identifier["FAR-456"]["comments"]) == 1
    assert "batch PR #900" in fake_linear.by_identifier["FAR-456"]["comments"][0]

    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    repo2 = tmp_path / "second"
    repo2.mkdir()
    repo_b, _base_b, _head_b, _landing_b, _state_b, fake_gh_b, fake_linear_b, state_path_b, ref_path_b = _setup(
        repo2,
        monkeypatch,
        entries=((201, _sha("3"), SQUASH1),),
        linear_configured=False,
    )
    fake_gh_b.add_pull(201, head_sha=_sha("3"), title="feat(FAR-999): unresolved", body="")
    fake_linear_b.add_ticket("FAR-999")
    result = _reconcile(repo_b, state_path_b, ref_path_b)
    assert fake_linear_b.by_identifier["FAR-999"]["state"] == "In Progress"
    manifest, _ref = batch_state.fetch_state_from_git(repo_b, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID]["delivery"]["linear_ticket_ids"] == ["FAR-999"]
    assert not result["reconciled_batches"][0]["closed_linear_tickets"]


def test_reconcile_partial_landing_records_and_closes_only_landed_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, landing, _state, fake_gh, fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        partial_merged=(101,),
    )
    fake_gh.add_pull(
        101,
        head_sha=S1,
        title="feat(FAR-123): landed source",
        body="Closes #55",
        labels=("changelog: feature",),
    )
    fake_gh.add_pull(
        102,
        head_sha=S2,
        title="fix(FAR-456): released source",
        body="Closes #66",
        labels=("changelog: fix",),
    )
    fake_gh.add_issue(55)
    fake_gh.add_issue(66)
    fake_linear.add_ticket("FAR-123")
    fake_linear.add_ticket("FAR-456")

    result = _reconcile(repo, state_path, ref_path, batch_id=None)

    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"][BATCH_ID]
    assert batch["status"] == batch_state.BATCH_PARTIALLY_LANDED
    delivery = batch["delivery"]
    assert delivery["landing_commit"] == landing
    assert delivery["reviewed_commits"] == [S1]
    assert delivery["squash_commits"] == [SQUASH1]
    assert delivery["changelog_labels"] == ["changelog: feature"]
    assert delivery["github_issue_references"] == [55]
    assert delivery["linear_ticket_ids"] == ["FAR-123"]
    assert [entry["number"] for entry in delivery["source_prs"]] == [101]
    assert [entry["status"] for entry in delivery["source_prs"]] == ["delivered"]
    assert fake_gh.pulls[101]["state"] == "closed"
    assert "landed-via-batch" in fake_gh.labels[101]
    assert fake_gh.pulls[102]["state"] == "open"
    assert "landed-via-batch" not in fake_gh.labels.get(102, set())
    assert not fake_gh.comments.get(102)
    assert fake_gh.issues[55]["state"] == "closed"
    assert fake_gh.issues[66]["state"] == "open"
    assert not fake_gh.comments.get(66)
    assert fake_linear.by_identifier["FAR-123"]["state"] == "Done"
    assert fake_linear.by_identifier["FAR-456"]["state"] == "In Progress"
    assert not fake_linear.by_identifier["FAR-456"]["comments"]
    report = result["reconciled_batches"][0]
    assert report["closed_source_prs"] == [101]
    assert report["closed_github_issues"] == [55]
    assert report["closed_linear_tickets"] == ["FAR-123"]
    assert result["changed"] is True

    label_writes = len(fake_gh.added_labels)
    comment_writes = len(fake_gh.posted_comments)
    pr_closes = len(fake_gh.prs_closed)
    issue_closes = len(fake_gh.issues_closed)
    linear_updates = len(fake_linear.state_updates)
    explicit = _reconcile(repo, state_path, ref_path, batch_id=BATCH_ID)
    assert explicit["changed"] is False
    assert not explicit["reconciled_batches"][0]["delivery_recorded"]
    assert len(fake_gh.added_labels) == label_writes
    assert len(fake_gh.posted_comments) == comment_writes
    assert len(fake_gh.prs_closed) == pr_closes
    assert len(fake_gh.issues_closed) == issue_closes
    assert len(fake_linear.state_updates) == linear_updates


def test_explicit_batch_id_refuses_unlanded_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, _landing, _state, _fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        land=False,
    )
    with pytest.raises(batch_reconcile.ReconciliationError, match="is not landed"):
        _reconcile(repo, state_path, ref_path, batch_id=BATCH_ID)


# --- crash recovery ---------------------------------------------------------


def test_crash_between_merge_and_bookkeeping_resumes_without_a_second_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, batch_head, landing, state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        land=False,
        crashed=True,
    )
    assert state["batches"][BATCH_ID]["status"] == batch_state.BATCH_ACTIVE
    fake_gh.add_pull(101, head_sha=S1, title="feat: source one", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source two", body="")
    assert fake_gh.pulls[BATCH_PR]["merged"] is True
    assert fake_gh.pulls[BATCH_PR]["merge_commit_sha"] == landing

    result = _reconcile(repo, state_path, ref_path)

    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    batch = manifest["batches"][BATCH_ID]
    assert batch["status"] == batch_state.BATCH_LANDED
    assert batch["landing_commit"] == landing
    assert batch["delivery"]["landing_commit"] == landing
    assert batch["delivery"]["reviewed_commits"] == [S1, S2]
    assert fake_gh.pulls[101]["state"] == "closed"
    assert fake_gh.pulls[102]["state"] == "closed"
    assert result["reconciled_batches"][0]["delivery_recorded"] is True
    merge_calls = [call for call in fake_gh.calls if call[:2] == ("pr", "merge")]
    assert not merge_calls
    # A later promotion call is a landed no-op and makes no second merge call.
    before = len(fake_gh.calls)
    promote_result = batch_promotion.promote_batch(
        repo=REPO,
        batch_id=BATCH_ID,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo,
        remote="origin",
        state_branch="merge-train-state",
        path_in_branch="batch_state.json",
    )
    assert promote_result["already_landed"] is True
    assert promote_result["landing_commit"] == landing
    assert len(fake_gh.calls) == before
    assert batch_head != landing


def test_crash_landing_tree_mismatch_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _batch_head, landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        land=False,
        crashed=True,
    )
    fake_gh.add_pull(101, head_sha=S1, title="feat: source one", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source two", body="")
    (repo / "different.txt").write_text("unrelated landing\n", encoding="utf-8")
    _git(repo, "add", "different.txt")
    _git(repo, "commit", "-q", "-m", "different tree landing")
    different = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    fake_gh.pulls[BATCH_PR]["merge_commit_sha"] = different
    with pytest.raises(batch_reconcile.ReconciliationBlockedError) as excinfo:
        _reconcile(repo, state_path, ref_path)
    assert "does not equal the validated batch tree" in str(excinfo.value)
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID]["status"] == batch_state.BATCH_ACTIVE
    assert landing != different
    assert fake_gh.pulls[101]["state"] == "open"


# --- CLI reporting ----------------------------------------------------------


def test_cli_reconcile_writes_report_outputs_and_step_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base, _batch_head, landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    fake_gh.add_pull(101, head_sha=S1, title="feat: source one", body="", labels=("changelog: feature",))
    fake_gh.add_pull(102, head_sha=S2, title="fix: source two", body="")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    report_file = tmp_path / "report.json"
    github_output = tmp_path / "out.txt"
    args = [
        "reconcile",
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-train-state",
        "--path-in-branch",
        "batch_state.json",
        "--repo",
        REPO,
        "--batch-id",
        BATCH_ID,
        "--report-file",
        str(report_file),
        "--github-output",
        str(github_output),
    ]
    assert batch_reconcile.main(args) == 0
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["reconciled_batches"][0]["landing_commit"] == landing
    outputs = github_output.read_text(encoding="utf-8")
    assert "reconciled_count=1" in outputs
    assert "closed_source_prs=101,102" in outputs
    summary_text = summary.read_text(encoding="utf-8")
    assert "Merge-train delivery reconciliation" in summary_text
    assert str(landing) in summary_text
    captured = capsys.readouterr()
    assert "batch_reconcile:" in captured.out


def test_cli_rejects_unknown_batch_and_malformed_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base, _batch_head, _landing, _state, _fake_gh, _fake_linear, state_path, ref_path = _setup(tmp_path, monkeypatch)
    base_args = [
        "reconcile",
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--branch",
        "merge-train-state",
        "--repo",
        REPO,
    ]
    assert batch_reconcile.main([*base_args, "--batch-id", "missing-batch"]) == 1
    captured = capsys.readouterr()
    assert "unknown batch" in captured.err
    assert batch_reconcile.main([*base_args, "--repo", "not a repo"]) == 1
    captured = capsys.readouterr()
    assert "::error::batch_reconcile:" in captured.err


# --- legacy pre-manifest base records (rollout compatibility) ---------------


def test_legacy_pre_manifest_batch_is_deferred_idempotently_without_github_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        include_current=False,
        with_legacy_batch=True,
    )

    first = _reconcile(repo, state_path, ref_path, batch_id=None)

    assert not first["reconciled_batches"]
    assert len(first["skipped_batches"]) == 1
    skipped = first["skipped_batches"][0]
    assert skipped["batch_id"] == LEGACY_BATCH_ID
    assert skipped["skip_reason"] == batch_state.LEGACY_UNRECONCILABLE
    assert skipped["batch_pr_number"] is None
    assert skipped["delivery_recorded"] is False
    assert skipped["deferred_recorded"] is True
    assert "no batch PR metadata" in skipped["reason"]
    assert first["changed"] is True
    manifest, first_ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    legacy = manifest["batches"][LEGACY_BATCH_ID]
    assert legacy["delivery"] is None
    assert legacy["delivery_deferral"]["status"] == batch_state.LEGACY_UNRECONCILABLE
    assert legacy["delivery_deferral"]["reason"] == skipped["reason"]
    assert not manifest["artefacts"]
    assert not fake_gh.calls

    second = _reconcile(repo, state_path, ref_path, batch_id=None)

    assert second["changed"] is False
    assert not second["reconciled_batches"]
    assert not second["skipped_batches"]
    assert len(second["deferred_batches"]) == 1
    assert second["deferred_batches"][0]["batch_id"] == LEGACY_BATCH_ID
    manifest_after, second_ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest_after["revision"] == manifest["revision"]
    assert second_ref == first_ref
    assert not fake_gh.calls

    explicit = _reconcile(repo, state_path, ref_path, batch_id=LEGACY_BATCH_ID)

    assert explicit["changed"] is False
    assert not explicit["reconciled_batches"]
    assert len(explicit["skipped_batches"]) == 1
    assert explicit["skipped_batches"][0]["deferred_recorded"] is False
    assert not fake_gh.calls
    with pytest.raises(batch_reconcile.ReconciliationError, match="contradictory state"):
        batch_reconcile.reconcile(
            repo=REPO,
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo,
            remote="origin",
            state_branch="merge-train-state",
            path_in_branch="batch_state.json",
            batch_id=LEGACY_BATCH_ID,
            batch_pr_number=BATCH_PR,
        )


def test_legacy_pre_manifest_partially_landed_batch_is_deferred(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        include_current=False,
        with_legacy_batch=True,
        partial_legacy_batch=True,
    )

    result = _reconcile(repo, state_path, ref_path, batch_id=None)

    assert not result["reconciled_batches"]
    assert len(result["skipped_batches"]) == 1
    assert result["skipped_batches"][0]["batch_id"] == LEGACY_BATCH_ID
    assert result["skipped_batches"][0]["skip_reason"] == batch_state.LEGACY_UNRECONCILABLE
    assert not fake_gh.calls
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    legacy = manifest["batches"][LEGACY_BATCH_ID]
    assert legacy["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert legacy["delivery"] is None
    assert legacy["delivery_deferral"]["status"] == batch_state.LEGACY_UNRECONCILABLE


def test_legacy_deferral_does_not_block_current_batch_reconcile_or_eligibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        with_legacy_batch=True,
    )
    fake_gh.add_pull(101, head_sha=S1, title="feat: source one", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source two", body="")

    result = _reconcile(repo, state_path, ref_path, batch_id=None)

    assert len(result["skipped_batches"]) == 1
    assert result["skipped_batches"][0]["batch_id"] == LEGACY_BATCH_ID
    assert len(result["reconciled_batches"]) == 1
    current_report = result["reconciled_batches"][0]
    assert current_report["batch_id"] == BATCH_ID
    assert current_report["delivery_recorded"] is True
    assert current_report["batch_pr_number"] == BATCH_PR
    assert result["changed"] is True
    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID]["delivery"]["batch_pr_number"] == BATCH_PR
    assert manifest["batches"][LEGACY_BATCH_ID]["delivery"] is None
    assert manifest["batches"][LEGACY_BATCH_ID]["delivery_deferral"]["status"] == batch_state.LEGACY_UNRECONCILABLE
    assert LEGACY_SOURCE not in fake_gh.pulls

    output = tmp_path / "eligibility.out"
    monkeypatch.setenv("BATCH_STATE_PATH", str(state_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.delenv("NOMINATED_PRS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    eligible_pr = {
        "number": 500,
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "labels": [],
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "Lint (Backend)",
                "workflowName": eligibility.FAST_TIER_WORKFLOW,
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            }
        ],
    }
    monkeypatch.setattr(eligibility, "_gh_json", lambda *_args: [eligible_pr])

    assert eligibility.main() == 0

    written = output.read_text(encoding="utf-8")
    assert "eligible=true" in written
    assert "eligible_count=1" in written
    assert "unresolved_batches=false" in written


def test_current_format_landed_batch_missing_artefact_fails_strictly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _base, _head, _landing, _state, fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        strip_artefacts=True,
    )
    fake_gh.add_pull(101, head_sha=S1, title="feat: source one", body="")
    fake_gh.add_pull(102, head_sha=S2, title="fix: source two", body="")

    with pytest.raises(batch_reconcile.ReconciliationError, match="has no recorded batch PR number"):
        _reconcile(repo, state_path, ref_path, batch_id=None)

    manifest, _ref = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")
    assert manifest["batches"][BATCH_ID]["delivery"] is None
    assert manifest["batches"][BATCH_ID].get("delivery_deferral") is None
    assert not fake_gh.calls


def test_cli_reports_deferred_legacy_batch_and_exits_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base, _head, _landing, _state, _fake_gh, _fake_linear, state_path, ref_path = _setup(
        tmp_path,
        monkeypatch,
        include_current=False,
        with_legacy_batch=True,
    )
    report_file = tmp_path / "report.json"
    github_output = tmp_path / "out.txt"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    args = [
        "reconcile",
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-train-state",
        "--path-in-branch",
        "batch_state.json",
        "--repo",
        REPO,
        "--report-file",
        str(report_file),
        "--github-output",
        str(github_output),
    ]

    assert batch_reconcile.main(args) == 0

    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert len(report["skipped_batches"]) == 1
    assert report["skipped_batches"][0]["batch_id"] == LEGACY_BATCH_ID
    assert not report["reconciled_batches"]
    outputs = github_output.read_text(encoding="utf-8")
    assert "reconciled_count=0" in outputs
    assert "skipped_count=1" in outputs
    assert "deferred_count=1" in outputs
    summary_text = summary.read_text(encoding="utf-8")
    assert "Merge-train delivery reconciliation deferred" in summary_text
    assert batch_state.LEGACY_UNRECONCILABLE in summary_text
    captured = capsys.readouterr()
    assert f"skipped={batch_state.LEGACY_UNRECONCILABLE}" in captured.out
    assert "recorded=True" in captured.out
