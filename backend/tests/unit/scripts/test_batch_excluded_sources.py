"""Executable contract for merge-train batch exclusion of admitted sources.

A build can exclude an admitted source (for example a migration-head collision
or a no-changes PR). The durable batch must record that source explicitly
RELEASED and clear any squash commit, keep the exactly-one-commit-per-included-
source guarantee, and carry the exclusion through landing, promotion, delivery
and reconciliation without touching the excluded source PR.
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


batch_state = _load("batch_state.py")
batch_pr = _load("batch_pr.py")
batch_promotion = _load("batch_promotion.py")
batch_reconcile = _load("batch_reconcile.py")
batch_repair_review = _load("batch_repair_review.py")
batch_repair_publication = _load("batch_repair_publication.py")
batch_isolation = _load("batch_isolation.py")

REPO = "owner/name"
BRANCH = "merge-train-batch-1"
BATCH_ID = "batch-1"
BATCH_PR = 900


def _sha(char: str) -> str:
    return char * 40


def _head(index: int) -> str:
    return f"{index + 1:040x}"


BASE = _sha("b")
S1 = _head(0)
S2 = _head(1)
S3 = _head(2)
SQUASH1 = _sha("c")
SQUASH2 = _sha("d")
SQUASH3 = _sha("e")
BATCH_HEAD = _sha("9")
CANDIDATE = _sha("8")
REPAIRED = _sha("7")
LANDING = _sha("6")


def _squash(index: int) -> str:
    return (SQUASH1, SQUASH2, SQUASH3)[index]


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
    base = _git(repo, "rev-parse", "HEAD")
    return repo, remote, base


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


def _reserved(
    base_sha: str,
    numbers: tuple[int, ...] = (101, 102, 103),
) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base_sha,
        sources=[{"number": number, "head_sha": _head(index)} for index, number in enumerate(numbers)],
    )
    return state


def _built_with_exclusion(
    base_sha: str,
    *,
    merged: tuple[int, ...] = (101, 102),
    numbers: tuple[int, ...] = (101, 102, 103),
) -> dict[str, Any]:
    state = _reserved(base_sha, numbers)
    commits = {number: _squash(index) for index, number in enumerate(merged)}
    batch_state.record_build_sources(state, BATCH_ID, merged_prs=list(merged), squash_commits=commits)
    return state


class FakePrGh:
    """Minimal gh stand-in for batch_pr.ensure."""

    def __init__(self, *, head_sha: str) -> None:
        self.head_sha = head_sha
        self.pulls: dict[int, dict[str, Any]] = {}
        self.create_fields: list[dict[str, str]] = []
        self.next_number = BATCH_PR
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> str:
        self.calls.append(tuple(args))
        if args[0] == "api" and "-X" in args and "POST" in args:
            endpoint = args[args.index("POST") + 1]
            assert endpoint == f"repos/{REPO}/pulls"
            fields: dict[str, str] = {}
            rest = list(args)
            for index, token in enumerate(rest):
                if token == "-f" and index + 1 < len(rest):
                    key, _, value = rest[index + 1].partition("=")
                    fields[key] = value
            self.create_fields.append(fields)
            number = self.next_number
            self.next_number += 1
            self.pulls[number] = {
                "number": number,
                "state": "open",
                "author_login": batch_state.BATCH_PR_AUTHOR_LOGIN,
                "head_ref": fields["head"],
                "head_sha": self.head_sha,
                "base_ref": fields["base"],
                "body": fields.get("body", ""),
            }
            return json.dumps({"number": number})
        endpoint = next(token for token in args if token.startswith("repos/"))
        if endpoint.startswith(f"repos/{REPO}/pulls?"):
            branch = endpoint.split("head=owner:", 1)[1]
            matches = [pull for pull in self.pulls.values() if pull["state"] == "open" and pull["head_ref"] == branch]
            return json.dumps([{"number": pull["number"], "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]}} for pull in matches])
        prefix = f"repos/{REPO}/pulls/"
        assert endpoint.startswith(prefix)
        number = int(endpoint.removeprefix(prefix))
        pull = self.pulls[number]
        return json.dumps(
            {
                "number": number,
                "state": pull["state"],
                "user": {"login": pull["author_login"]},
                "head": {"ref": pull["head_ref"], "sha": pull["head_sha"]},
                "base": {"ref": pull["base_ref"]},
                "body": pull["body"],
            }
        )


class FakeReconcileGh:
    """Minimal gh stand-in for batch_reconcile delivery reconciliation."""

    def __init__(self) -> None:
        self.pulls: dict[int, dict[str, Any]] = {}
        self.labels: dict[int, set[str]] = {}
        self.comments: dict[int, list[str]] = {}
        self.repo_labels: set[str] = set()
        self.calls: list[tuple[str, ...]] = []

    def add_pull(self, number: int, *, state: str = "open", head_sha: str, title: str = "", body: str = "", merged: bool = False, merge_commit_sha: str | None = None) -> None:
        self.pulls[number] = {
            "number": number,
            "state": state,
            "merged": merged,
            "merge_commit_sha": merge_commit_sha,
            "head": {"sha": head_sha},
            "title": title,
            "body": body,
        }
        self.labels.setdefault(number, set())

    def __call__(self, *args: str) -> str:
        self.calls.append(tuple(args))
        if args[0] == "pr" and args[1] == "close":
            number = int(args[2])
            if self.pulls[number]["state"] == "open":
                self.pulls[number]["state"] = "closed"
            return ""
        if args[0] != "api":
            raise AssertionError(f"unexpected gh call: {args!r}")
        method = args[args.index("--method") + 1] if "--method" in args else "GET"
        fields: dict[str, str] = {}
        for index, token in enumerate(args):
            if token == "-f" and index + 1 < len(args):
                key, _, value = args[index + 1].partition("=")
                fields[key] = value
        endpoint = next(token for token in args if token.startswith("repos/"))
        rest = endpoint.removeprefix(f"repos/{REPO}/")
        if rest.startswith("pulls/"):
            number = int(rest.removeprefix("pulls/").split("?", 1)[0])
            pull = self.pulls[number]
            return json.dumps(
                {
                    "number": number,
                    "state": pull["state"],
                    "merged": pull["merged"],
                    "merge_commit_sha": pull["merge_commit_sha"],
                    "head": {"sha": pull["head"]["sha"]},
                    "title": pull["title"],
                    "body": pull["body"],
                }
            )
        if rest.startswith("issues/"):
            parts = rest.split("/")
            number = int(parts[1].split("?", 1)[0])
            if len(parts) >= 3 and parts[2].startswith("labels"):
                if method == "POST":
                    label = fields["labels[]"]
                    self.labels.setdefault(number, set()).add(label)
                    return json.dumps([{"name": label}])
                return json.dumps([{"name": name} for name in sorted(self.labels.get(number, set()))])
            if len(parts) >= 3 and parts[2].startswith("comments"):
                if method == "POST":
                    body = fields["body"]
                    self.comments.setdefault(number, []).append(body)
                    return json.dumps({"id": len(self.comments[number])})
                return json.dumps([{"body": body} for body in self.comments.get(number, [])])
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


# --- record-build exclusion semantics ---------------------------------------


def test_record_build_excludes_source_and_clears_any_recorded_squash() -> None:
    state = _reserved(BASE, (101, 102))
    batch_state.record_squash_commits(state, BATCH_ID, {101: SQUASH1, 102: SQUASH2})
    result = batch_state.record_build_sources(
        state,
        BATCH_ID,
        merged_prs=[101],
        squash_commits={101: SQUASH1},
    )
    assert result["changed"] is True
    assert result["excluded"] == [102]
    sources = {source["number"]: source for source in state["batches"][BATCH_ID]["sources"]}
    assert sources[101]["state"] == batch_state.SOURCE_RESERVED
    assert sources[101]["squash_commit"] == SQUASH1
    assert sources[102]["state"] == batch_state.SOURCE_RELEASED
    assert sources[102]["squash_commit"] is None
    batch_state.validate_manifest(state)


def test_record_build_rejects_unknown_duplicate_malformed_and_extra_commits() -> None:
    state = _reserved(BASE, (101, 102))
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[101, 101], squash_commits={101: SQUASH1})
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[101, 999], squash_commits={101: SQUASH1, 999: SQUASH2})
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[101], squash_commits={})
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[101], squash_commits={101: SQUASH1, 102: SQUASH2})
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[], squash_commits={})
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs="101", squash_commits={101: SQUASH1})  # type: ignore[arg-type]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_build_sources(state, BATCH_ID, merged_prs=[True], squash_commits={101: SQUASH1})
    assert all(source["state"] == batch_state.SOURCE_RESERVED for source in state["batches"][BATCH_ID]["sources"])
    batch_state.validate_manifest(state)


def test_no_changes_exclusion_marks_released_and_allows_re_reservation() -> None:
    state = _reserved(BASE, (101, 102))
    batch_state.record_build_sources(state, BATCH_ID, merged_prs=[101], squash_commits={101: SQUASH1})
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    sources = {source["number"]: source for source in state["batches"][BATCH_ID]["sources"]}
    assert sources[101]["state"] == batch_state.SOURCE_VALIDATING
    assert sources[102]["state"] == batch_state.SOURCE_RELEASED
    assert batch_state.exclusion_reason(state, number=102, head_sha=S2) is None
    assert batch_state.exclusion_reason(state, number=101, head_sha=S1) is not None
    assert batch_state.has_unresolved_batches(state) is True
    result = batch_state.reserve_sources(state, "batch-next", base_sha=BASE, sources=[{"number": 102, "head_sha": S2}])
    assert result["changed"] is True


# --- status schema and landing / partial landing ----------------------------


def test_active_and_landed_validators_accept_only_released_exclusions() -> None:
    active = _built_with_exclusion(BASE)
    batch_state.validate_manifest(active)
    batch = active["batches"][BATCH_ID]
    assert {source["number"]: source["state"] for source in batch["sources"]} == {
        101: batch_state.SOURCE_RESERVED,
        102: batch_state.SOURCE_RESERVED,
        103: batch_state.SOURCE_RELEASED,
    }

    all_released = _built_with_exclusion(BASE)
    all_released["batches"][BATCH_ID]["sources"][0]["state"] = batch_state.SOURCE_RELEASED
    all_released["batches"][BATCH_ID]["sources"][0]["squash_commit"] = None
    all_released["batches"][BATCH_ID]["sources"][1]["state"] = batch_state.SOURCE_RELEASED
    all_released["batches"][BATCH_ID]["sources"][1]["squash_commit"] = None
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(all_released)

    active_with_landed = _built_with_exclusion(BASE)
    active_with_landed["batches"][BATCH_ID]["sources"][0]["state"] = batch_state.SOURCE_LANDED
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(active_with_landed)

    active_released_with_squash = _built_with_exclusion(BASE)
    active_released_with_squash["batches"][BATCH_ID]["sources"][2]["squash_commit"] = SQUASH3
    with pytest.raises(batch_state.ManifestInvalidError, match="must not carry a squash_commit"):
        batch_state.validate_manifest(active_released_with_squash)

    landed = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(landed, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_landing(landed, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    states = {source["number"]: source["state"] for source in landed["batches"][BATCH_ID]["sources"]}
    assert states == {
        101: batch_state.SOURCE_LANDED,
        102: batch_state.SOURCE_LANDED,
        103: batch_state.SOURCE_RELEASED,
    }
    assert landed["batches"][BATCH_ID]["status"] == batch_state.BATCH_LANDED
    batch_state.validate_manifest(landed)

    landed_all_released = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(landed_all_released, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_landing(landed_all_released, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    for source in landed_all_released["batches"][BATCH_ID]["sources"]:
        source["state"] = batch_state.SOURCE_RELEASED
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.validate_manifest(landed_all_released)


def test_partial_landing_missing_set_ignores_already_released_excluded_source() -> None:
    state = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    result = batch_state.record_partial_landing(
        state,
        BATCH_ID,
        landing_commit=LANDING,
        merged_prs=[101],
        approver="merge-queue",
    )
    assert state["batches"][BATCH_ID]["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert result["landed_prs"] == [101]
    assert result["released_prs"] == [102]
    sources = {source["number"]: source["state"] for source in state["batches"][BATCH_ID]["sources"]}
    assert sources == {
        101: batch_state.SOURCE_LANDED,
        102: batch_state.SOURCE_RELEASED,
        103: batch_state.SOURCE_RELEASED,
    }
    assert "103" not in state["batches"][BATCH_ID]["reason"]
    batch_state.validate_manifest(state)

    all_included = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(all_included, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    result = batch_state.record_partial_landing(
        all_included,
        BATCH_ID,
        landing_commit=LANDING,
        merged_prs=[101, 102],
        approver="merge-queue",
    )
    assert result["status"] == batch_state.BATCH_LANDED
    assert all_included["batches"][BATCH_ID]["status"] == batch_state.BATCH_LANDED
    assert {source["number"]: source["state"] for source in all_included["batches"][BATCH_ID]["sources"]} == {
        101: batch_state.SOURCE_LANDED,
        102: batch_state.SOURCE_LANDED,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(all_included)

    rejects = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(rejects, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    with pytest.raises(batch_state.BatchStateError, match="excluded"):
        batch_state.record_partial_landing(rejects, BATCH_ID, landing_commit=LANDING, merged_prs=[101, 102, 103], approver="merge-queue")
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_partial_landing(rejects, BATCH_ID, landing_commit=LANDING, merged_prs=[101, 101], approver="merge-queue")


def test_delivery_manifest_for_landed_batch_records_only_landed_sources() -> None:
    state = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(state, BATCH_ID, "run-7-attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_landing(state, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    delivery = {
        "batch_pr_number": BATCH_PR,
        "source_prs": [
            {"number": 101, "reviewed_commit": S1, "squash_commit": SQUASH1, "delivered_revision": S1, "status": batch_state.DELIVERY_DELIVERED},
            {"number": 102, "reviewed_commit": S2, "squash_commit": SQUASH2, "delivered_revision": S2, "status": batch_state.DELIVERY_DELIVERED},
        ],
        "reviewed_commits": [S1, S2],
        "squash_commits": [SQUASH1, SQUASH2],
        "validation_run": "run-7-attempt-1",
        "landing_commit": LANDING,
        "reconciled_at": "2026-12-19T12:30:00Z",
        "changelog_labels": [],
        "github_issue_references": [],
        "linear_ticket_ids": [],
    }
    result = batch_state.record_delivery(state, BATCH_ID, delivery)
    assert result["changed"] is True
    stored = state["batches"][BATCH_ID]["delivery"]
    assert [entry["number"] for entry in stored["source_prs"]] == [101, 102]
    with_excluded = json.loads(json.dumps(delivery))
    with_excluded["source_prs"].append({"number": 103, "reviewed_commit": S3, "squash_commit": None, "delivered_revision": S3, "status": batch_state.DELIVERY_DELIVERED})
    with_excluded["reviewed_commits"] = [S1, S2, S3]
    with_excluded["squash_commits"] = [SQUASH1, SQUASH2, None]
    with pytest.raises(batch_state.ManifestInvalidError):
        batch_state.record_delivery(state, BATCH_ID, with_excluded)


# --- record-build CLI: eight admitted, seven merged, one excluded -----------


def test_cli_record_build_eight_admitted_seven_merged_one_migration_collision_excluded(tmp_path: Path) -> None:
    repo, _remote, base = _repo_with_remote(tmp_path)
    numbers = (101, 102, 103, 104, 105, 106, 107, 108)
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(
        state,
        BATCH_ID,
        base_sha=base,
        sources=[{"number": number, "head_sha": _head(index)} for index, number in enumerate(numbers)],
    )
    _seed_state(repo, state)

    _git(repo, "checkout", "-q", "-B", BRANCH, base)
    squash_by_number: dict[int, str] = {}
    for number in numbers[:-1]:
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"squash! Merge PR #{number}")
        squash_by_number[number] = _git(repo, "rev-parse", "HEAD")
    batch_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    train_state = tmp_path / "train_state.json"
    train_state.write_text(
        json.dumps(
            {
                "merged_prs": list(numbers[:-1]),
                "excluded_prs": [{"number": numbers[-1], "reason": "migration collision (would produce multiple Alembic heads)"}],
                "no_changes_prs": [],
            }
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    common = [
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
    ]
    assert batch_state.main(["fetch", *common]) == 0
    code = batch_state.main(
        [
            "record-build",
            *common,
            "--batch-id",
            BATCH_ID,
            "--branch-ref",
            BRANCH,
            "--attempt-key",
            "run-50627858298-attempt-1",
            "--train-state",
            str(train_state),
        ]
    )
    assert code == 0
    after = batch_state.load_manifest(state_path)["batches"][BATCH_ID]
    assert after["status"] == batch_state.BATCH_ACTIVE
    assert after["batch_head"] == batch_head
    sources = {source["number"]: source for source in after["sources"]}
    for number in numbers[:-1]:
        assert sources[number]["state"] == batch_state.SOURCE_VALIDATING
        assert sources[number]["squash_commit"] == squash_by_number[number]
    assert sources[108]["state"] == batch_state.SOURCE_RELEASED
    assert sources[108]["squash_commit"] is None
    assert after["validation_attempts"][-1] == {
        "attempt_key": "run-50627858298-attempt-1",
        "head_sha": batch_head,
        "outcome": batch_state.ATTEMPT_STARTED,
    }
    assert batch_state.exclusion_reason(batch_state.load_manifest(state_path), number=108, head_sha=_head(7)) is None
    assert batch_state.exclusion_reason(batch_state.load_manifest(state_path), number=101, head_sha=S1) is not None

    fake = FakePrGh(head_sha=batch_head)
    original_gh = batch_pr._gh
    batch_pr._gh = fake
    try:
        ensured = batch_pr.ensure_batch_pr(
            repo=REPO,
            batch_id=BATCH_ID,
            branch_ref=BRANCH,
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo,
            remote="origin",
            state_branch="merge-train-state",
            path_in_branch="batch_state.json",
        )
    finally:
        batch_pr._gh = original_gh
    assert ensured["created"] is True
    assert ensured["pr_number"] == BATCH_PR
    assert len(fake.create_fields) == 1
    assert "#108" not in fake.create_fields[0]["body"]
    assert "#101" in fake.create_fields[0]["body"]
    manifest = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")[0]
    assert manifest["artefacts"][str(BATCH_PR)]["batch_id"] == BATCH_ID

    # Land the seven included sources: the excluded source remains released.
    _git(repo, "commit", "-q", "--allow-empty", "-m", "land validated batch")
    landing = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    code = batch_state.main(
        [
            "record-landing",
            *common,
            "--batch-id",
            BATCH_ID,
            "--landing-commit",
            landing,
            "--approver",
            "merge-queue",
            "--merged-prs",
            " ".join(str(number) for number in numbers[:-1]),
        ]
    )
    assert code == 0
    landed = batch_state.load_manifest(state_path)["batches"][BATCH_ID]
    assert landed["status"] == batch_state.BATCH_LANDED
    landed_sources = {source["number"]: source for source in landed["sources"]}
    assert all(landed_sources[number]["state"] == batch_state.SOURCE_LANDED for number in numbers[:-1])
    assert landed_sources[108]["state"] == batch_state.SOURCE_RELEASED
    assert landed_sources[108]["squash_commit"] is None

    # Delivery reconciliation records and closes only the landed sources and
    # leaves the build-excluded source PR open and untouched.
    reconcile_fake = FakeReconcileGh()
    reconcile_fake.add_pull(
        BATCH_PR,
        state="closed",
        head_sha=batch_head,
        merged=True,
        merge_commit_sha=landing,
        title="Merge train batch",
    )
    for index, number in enumerate(numbers[:-1]):
        reconcile_fake.add_pull(number, state="open", head_sha=_head(index))
    reconcile_fake.add_pull(108, state="open", head_sha=_head(7))
    original_reconcile_gh = batch_reconcile._gh
    batch_reconcile._gh = reconcile_fake
    try:
        report = batch_reconcile.reconcile(
            repo=REPO,
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo,
            remote="origin",
            state_branch="merge-train-state",
            path_in_branch="batch_state.json",
            batch_id=BATCH_ID,
        )
    finally:
        batch_reconcile._gh = original_reconcile_gh
    assert report["changed"] is True
    [reconciled] = report["reconciled_batches"]
    assert reconciled["closed_source_prs"] == list(numbers[:-1])
    assert not reconciled["preserved_source_prs"]
    stored_delivery = reconciled["delivery"]
    assert [entry["number"] for entry in stored_delivery["source_prs"]] == list(numbers[:-1])
    assert stored_delivery["reviewed_commits"] == [_head(index) for index in range(7)]
    assert stored_delivery["squash_commits"] == [squash_by_number[number] for number in numbers[:-1]]
    assert reconcile_fake.pulls[108]["state"] == "open"
    assert reconcile_fake.labels.get(108, set()) == set()
    assert 108 not in reconcile_fake.comments
    assert not any("pulls/108" in str(call) or "issues/108" in str(call) for call in reconcile_fake.calls)
    final_manifest = batch_state.fetch_state_from_git(repo, remote="origin", branch="merge-train-state")[0]
    assert final_manifest["batches"][BATCH_ID]["delivery"]["source_prs"][0]["number"] == 101
    assert all(entry["number"] != 108 for entry in final_manifest["batches"][BATCH_ID]["delivery"]["source_prs"])


def test_cli_record_build_rejects_unknown_and_duplicate_train_state_merged_prs(tmp_path: Path) -> None:
    repo, _remote, base = _repo_with_remote(tmp_path)
    state = _reserved(base, (101, 102))
    _seed_state(repo, state)
    _git(repo, "checkout", "-q", "-B", BRANCH, base)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "squash! Merge PR #101")
    _git(repo, "checkout", "-q", "main")
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    common = [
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
    ]
    assert batch_state.main(["fetch", *common]) == 0
    for payload in ({"merged_prs": [101, 999]}, {"merged_prs": [101, 101]}, {"merged_prs": []}, {"merged_prs": ["101"]}):
        train_state = tmp_path / f"train-{len(payload['merged_prs'])}-{len(str(payload))}.json"
        train_state.write_text(json.dumps(payload), encoding="utf-8")
        assert (
            batch_state.main(
                [
                    "record-build",
                    *common,
                    "--batch-id",
                    BATCH_ID,
                    "--branch-ref",
                    BRANCH,
                    "--attempt-key",
                    "run-bad-attempt-1",
                    "--train-state",
                    str(train_state),
                ]
            )
            == 1
        )
        unchanged = batch_state.load_manifest(state_path)["batches"][BATCH_ID]
        assert unchanged["status"] == batch_state.BATCH_ACTIVE
        assert all(source["state"] == batch_state.SOURCE_RESERVED for source in unchanged["sources"])
        assert not unchanged["validation_attempts"]


def test_cli_record_build_rejects_missing_squash_commit_for_merged_source(tmp_path: Path) -> None:
    repo, _remote, base = _repo_with_remote(tmp_path)
    state = _reserved(base, (101, 102))
    _seed_state(repo, state)
    _git(repo, "checkout", "-q", "-B", BRANCH, base)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "squash! Merge PR #101")
    _git(repo, "checkout", "-q", "main")
    train_state = tmp_path / "train_state.json"
    train_state.write_text(json.dumps({"merged_prs": [101, 102]}), encoding="utf-8")
    state_path = tmp_path / "state.json"
    ref_path = tmp_path / "state.ref"
    common = [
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
    ]
    assert batch_state.main(["fetch", *common]) == 0
    assert (
        batch_state.main(
            [
                "record-build",
                *common,
                "--batch-id",
                BATCH_ID,
                "--branch-ref",
                BRANCH,
                "--attempt-key",
                "run-missing-attempt-1",
                "--train-state",
                str(train_state),
            ]
        )
        == 1
    )


# --- batch PR composition guarantee -----------------------------------------


def test_batch_pr_composition_requires_exactly_one_commit_per_included_source(tmp_path: Path) -> None:
    repo, _remote, base = _repo_with_remote(tmp_path)
    state = _built_with_exclusion(base)
    batch = state["batches"][BATCH_ID]
    assert batch_state.included_source_numbers(batch) == [101, 102]

    def _branch_with(numbers: tuple[int, ...]) -> None:
        _git(repo, "checkout", "-q", "-B", BRANCH, base)
        for number in numbers:
            _git(repo, "commit", "-q", "--allow-empty", "-m", f"squash! Merge PR #{number}")
        _git(repo, "checkout", "-q", "main")

    _branch_with((101, 102))
    head, numbers, base_sha = batch_pr._validate_composed_branch(repo, batch, BRANCH, None)
    assert numbers == [101, 102]
    assert base_sha == base
    assert len(head) == 40

    _branch_with((101, 102, 103))
    with pytest.raises(batch_pr.BatchPrError) as extra:
        batch_pr._validate_composed_branch(repo, batch, BRANCH, None)
    assert "composition is invalid" in str(extra.value)
    assert "included source" in str(extra.value)

    _branch_with((101,))
    with pytest.raises(batch_pr.BatchPrError) as missing:
        batch_pr._validate_composed_branch(repo, batch, BRANCH, None)
    assert "composition is invalid" in str(missing.value)


# --- promotion / source closure ignore excluded released sources ------------


def test_promotion_eligibility_and_transfer_only_cover_included_sources() -> None:
    state = _built_with_exclusion(BASE)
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
    closed = {
        **observed,
        102: {**observed[102], "state": "closed"},
    }
    problems = batch_promotion.source_eligibility_problems(batch, closed, freeze_verdict="open")
    assert any("PR #102" in problem for problem in problems)
    assert not any("PR #103" in problem for problem in problems)

    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(state, BATCH_ID, batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    transfer = state["batches"][BATCH_ID]["authority_transfer"]
    assert transfer["sources"] == [{"number": 101, "head_sha": S1}, {"number": 102, "head_sha": S2}]
    batch_state.validate_manifest(state)


def test_reconcile_delivery_excludes_released_source_from_candidates_and_keeps_open() -> None:
    state = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_landing(state, BATCH_ID, landing_commit=LANDING, approver="merge-queue")
    landed_sources = list(batch_reconcile._landed_sources(state["batches"][BATCH_ID]))
    assert [source["number"] for source in landed_sources] == [101, 102]
    delivery = batch_reconcile._build_delivery(
        batch=state["batches"][BATCH_ID],
        batch_pr=BATCH_PR,
        source_results=[
            {
                "number": source["number"],
                "reviewed_commit": source["head_sha"],
                "squash_commit": source["squash_commit"],
                "delivered_revision": source["head_sha"],
                "status": batch_state.DELIVERY_DELIVERED,
            }
            for source in landed_sources
        ],
        validation_run="attempt-1",
        changelog_labels=[],
        issue_numbers=[],
        linear_ids=[],
    )
    assert [entry["number"] for entry in delivery["source_prs"]] == [101, 102]
    assert delivery["reviewed_commits"] == [S1, S2]


# --- repair review / isolation only consider included sources ---------------


def _repaired_excluded_state() -> dict[str, Any]:
    state = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=CANDIDATE)
    batch_state.record_repair_publication(
        state,
        BATCH_ID,
        composition_fingerprint="d" * 64,
        base_sha=BASE,
        candidate_sha=CANDIDATE,
        repair_commit=REPAIRED,
        repaired_head=REPAIRED,
        patch_sha256="f" * 64,
        files=["backend/src/farna/example.py"],
        published_by=batch_repair_publication.TRUSTED_PUBLISHER,
        applied_at="2026-12-19T12:00:00Z",
    )
    return state


def test_repair_review_decision_covers_only_included_sources() -> None:
    state = _repaired_excluded_state()
    batch = state["batches"][BATCH_ID]
    assert [source["state"] for source in batch["sources"]] == [
        batch_state.SOURCE_REPAIRED,
        batch_state.SOURCE_REPAIRED,
        batch_state.SOURCE_RELEASED,
    ]
    problems = batch_repair_review._source_and_diff_problems(
        source_prs=[101, 102],
        diff_raw="e" * 64,
        batch=batch,
        combined_diff_sha256="e" * 64,
    )
    assert not problems
    with_excluded = batch_repair_review._source_and_diff_problems(
        source_prs=[101, 102, 103],
        diff_raw="e" * 64,
        batch=batch,
        combined_diff_sha256="e" * 64,
    )
    assert any("[101, 102]" in problem for problem in with_excluded)

    result = batch_state.record_reviewer_decision(
        state,
        BATCH_ID,
        batch_head=REPAIRED,
        repair_commit=REPAIRED,
        composition_fingerprint="d" * 64,
        candidate_sha=CANDIDATE,
        reviewer="farna-reviewbot",
        decision="approved",
        source_prs=[101, 102],
        combined_diff_sha256="e" * 64,
        decided_at="2026-12-19T12:30:00Z",
    )
    assert result["changed"] is True
    batch_state.validate_manifest(state)
    with pytest.raises(batch_state.BatchStateError, match="original source PR"):
        batch_state.record_reviewer_decision(
            _repaired_excluded_state(),
            BATCH_ID,
            batch_head=REPAIRED,
            repair_commit=REPAIRED,
            composition_fingerprint="d" * 64,
            candidate_sha=CANDIDATE,
            reviewer="farna-reviewbot",
            decision="approved",
            source_prs=[101, 102, 103],
            combined_diff_sha256="e" * 64,
            decided_at="2026-12-19T12:30:00Z",
        )


def test_isolation_over_included_sources_keeps_excluded_released() -> None:
    def result_for(outcomes: dict[str, str]) -> dict[str, Any]:
        return {
            "session_id": "iso-1",
            "base_sha": BASE,
            "batch_head": BATCH_HEAD,
            "composition_fingerprint": "f" * 64,
            "failing_files": ["backend/tests/unit/test_example.py"],
            "attempts": [
                {
                    "attempt_key": "split-1",
                    "subset": [101],
                    "outcome": "failed",
                    "tests": ["backend/tests/unit/test_example.py"],
                    "detail": "",
                }
            ],
            "classification": "isolated_broken",
            "member_outcomes": outcomes,
            "reason": "isolated broken and interacting source revisions",
        }

    partitioned = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(partitioned, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    transition = batch_state.record_batch_isolation(
        partitioned,
        BATCH_ID,
        isolation=result_for({"101": "broken", "102": "healthy"}),
    )
    assert transition["status"] == batch_state.BATCH_PARTITIONED
    assert {source["number"]: source["state"] for source in partitioned["batches"][BATCH_ID]["sources"]} == {
        101: batch_state.SOURCE_PARKED,
        102: batch_state.SOURCE_RELEASED,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(partitioned)
    assert (
        batch_state.record_batch_isolation(
            partitioned,
            BATCH_ID,
            isolation=result_for({"101": "broken", "102": "healthy"}),
        )["changed"]
        is False
    )

    parked = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(parked, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    transition = batch_state.record_batch_isolation(
        parked,
        BATCH_ID,
        isolation=result_for({"101": "broken", "102": "interaction"}),
    )
    assert transition["status"] == batch_state.BATCH_PARKED
    assert {source["number"]: source["state"] for source in parked["batches"][BATCH_ID]["sources"]} == {
        101: batch_state.SOURCE_PARKED,
        102: batch_state.SOURCE_PARKED,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(parked)
    assert batch_state.exclusion_reason(parked, number=103, head_sha=S3) is None
    assert "parked" in str(batch_state.exclusion_reason(parked, number=101, head_sha=S1))


def test_reconcile_state_lands_or_partially_lands_included_sources_and_keeps_excluded_released() -> None:
    partial = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(partial, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(partial, BATCH_ID, batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    result = batch_state.reconcile_state(partial, landed_commits={SQUASH1: LANDING})
    assert result["landed"] == [BATCH_ID]
    batch = partial["batches"][BATCH_ID]
    assert batch["status"] == batch_state.BATCH_PARTIALLY_LANDED
    assert {source["number"]: source["state"] for source in batch["sources"]} == {
        101: batch_state.SOURCE_LANDED,
        102: batch_state.SOURCE_RELEASED,
        103: batch_state.SOURCE_RELEASED,
    }
    assert "102" in batch["reason"]
    assert "103" not in batch["reason"]
    batch_state.validate_manifest(partial)

    full = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(full, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(full, BATCH_ID, batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    result = batch_state.reconcile_state(full, landed_commits={SQUASH1: LANDING, SQUASH2: LANDING})
    assert result["landed"] == [BATCH_ID]
    full_batch = full["batches"][BATCH_ID]
    assert full_batch["status"] == batch_state.BATCH_LANDED
    assert {source["number"]: source["state"] for source in full_batch["sources"]} == {
        101: batch_state.SOURCE_LANDED,
        102: batch_state.SOURCE_LANDED,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(full)

    excluded_only = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(excluded_only, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    result = batch_state.reconcile_state(excluded_only, landed_commits={S3: LANDING}, live_batch_ids=[])
    assert result["uncertain"] == [BATCH_ID]
    assert excluded_only["batches"][BATCH_ID]["status"] == batch_state.BATCH_UNCERTAIN
    assert {source["number"]: source["state"] for source in excluded_only["batches"][BATCH_ID]["sources"]} == {
        101: batch_state.SOURCE_VALIDATING,
        102: batch_state.SOURCE_VALIDATING,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(excluded_only)


def test_record_build_refuses_to_change_composition_after_authority_transfer() -> None:
    state = _reserved(BASE, (101, 102, 103))
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.record_authority_transfer(state, BATCH_ID, batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    with pytest.raises(batch_state.BatchStateError, match="authority has already transferred"):
        batch_state.record_build_sources(
            state,
            BATCH_ID,
            merged_prs=[101, 102],
            squash_commits={101: SQUASH1, 102: SQUASH2},
        )
    assert all(source["state"] == batch_state.SOURCE_VALIDATING for source in state["batches"][BATCH_ID]["sources"])


def test_mark_parked_preserves_released_excluded_source() -> None:
    state = _built_with_exclusion(BASE)
    batch_state.record_validation_attempt(state, BATCH_ID, "attempt-1", outcome=batch_state.ATTEMPT_STARTED, head_sha=BATCH_HEAD)
    batch_state.mark_parked(state, BATCH_ID, reason="inconclusive failure")
    batch = state["batches"][BATCH_ID]
    assert batch["status"] == batch_state.BATCH_PARKED
    assert {source["number"]: source["state"] for source in batch["sources"]} == {
        101: batch_state.SOURCE_PARKED,
        102: batch_state.SOURCE_PARKED,
        103: batch_state.SOURCE_RELEASED,
    }
    batch_state.validate_manifest(state)
    assert batch_state.has_unresolved_batches(state) is True
    assert "parked" in str(batch_state.exclusion_reason(state, number=101, head_sha=S1))
    assert batch_state.exclusion_reason(state, number=103, head_sha=S3) is None
