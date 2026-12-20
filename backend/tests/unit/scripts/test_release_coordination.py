"""Unit tests for .github/scripts/release_coordination.py (FAR-3477).

Covers the durable exclusive lock and ambiguous-operation recovery, freeze-vs-
merge serialisation, no lock held across a promote PR wait, promote-only
standalone landing, explicit cancellation restoring the freeze, watchdog/startup
reconciliation never authorising/resuming/publishing/thawing, and unknown or
stale state blocking.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest


def _load() -> Any:
    for parent in Path(__file__).resolve().parents:
        path = parent / ".github" / "scripts" / "release_coordination.py"
        if path.exists():
            break
    else:
        raise RuntimeError("Could not find .github/scripts/release_coordination.py")
    spec = importlib.util.spec_from_file_location("release_coordination", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rc = _load()

BASE = "b" * 40
TARGET = "c" * 40
PROMOTE_HEAD = "d" * 40
PROMOTE_PR = 42
NOW = "2026-01-01T00:00:00Z"


def _locked(operation: str = rc.OPERATION_MERGE, *, owner: str = "runner-1") -> tuple[dict[str, Any], str]:
    state = rc.acquire_in_state(rc.initial_state(), owner=owner, operation=operation, now=NOW)
    return state, state["lock"]["token"]


def _pending_promotion() -> tuple[dict[str, Any], str]:
    state, token = _locked(rc.OPERATION_PROMOTE)
    state = rc.begin_publication_in_state(
        state,
        token=token,
        version="0.2.0",
        target_sha=TARGET,
        promote_pr=PROMOTE_PR,
        promote_head=PROMOTE_HEAD,
    )
    return state, token


# --- freeze-vs-merge serialisation -----------------------------------------


def test_freeze_mutation_and_merge_share_one_exclusive_lock() -> None:
    merge_state, merge_token = _locked(rc.OPERATION_MERGE)
    with pytest.raises(rc.CoordinationError, match="coordination lock held"):
        rc.acquire_in_state(merge_state, owner="release-runner", operation=rc.OPERATION_MARKER, now=NOW)

    freeze_state, freeze_token = _locked(rc.OPERATION_MARKER)
    with pytest.raises(rc.CoordinationError, match="coordination lock held"):
        rc.acquire_in_state(freeze_state, owner="merge-runner", operation=rc.OPERATION_MERGE, now=NOW)

    released = rc.release_in_state(merge_state, token=merge_token, outcome="success")
    assert released["lock"] is None
    acquired = rc.acquire_in_state(released, owner="release-runner", operation=rc.OPERATION_MARKER, now=NOW)
    assert acquired["lock"]["operation"] == rc.OPERATION_MARKER
    assert freeze_token != acquired["lock"]["token"]


def test_local_store_serialises_concurrent_acquire(tmp_path: Path) -> None:
    store = rc.LocalFileStore(tmp_path / "state.json")
    first = rc.acquire_lock(store, owner="merge", operation=rc.OPERATION_MERGE)
    assert first["operation"] == rc.OPERATION_MERGE
    with pytest.raises(rc.CoordinationError, match="coordination lock held"):
        rc.acquire_lock(store, owner="freeze", operation=rc.OPERATION_MARKER)
    rc.release_lock(store, token=first["token"], outcome="success")
    second = rc.acquire_lock(store, owner="freeze", operation=rc.OPERATION_MARKER)
    assert second["owner"] == "freeze"


# --- ambiguous-operation recovery ------------------------------------------


def test_ambiguous_operation_keeps_lock_until_recovery() -> None:
    state, token = _locked(rc.OPERATION_MERGE)
    ambiguous = rc.mark_ambiguous_in_state(state, token=token, reason="readback unknown")
    assert ambiguous["lock"]["status"] == rc.AMBIGUOUS
    assert ambiguous["transaction"]["status"] == rc.AMBIGUOUS
    with pytest.raises(rc.CoordinationError, match="coordination lock held"):
        rc.acquire_in_state(ambiguous, owner="second", operation=rc.OPERATION_MERGE)
    with pytest.raises(rc.CoordinationError, match="no active coordination lock"):
        rc.release_in_state(ambiguous, token=token, outcome="success")


def test_local_store_ambiguous_operation_is_not_released(tmp_path: Path) -> None:
    store = rc.LocalFileStore(tmp_path / "state.json")
    lock = rc.acquire_lock(store, owner="merge", operation=rc.OPERATION_MERGE)
    rc.mark_ambiguous(store, token=lock["token"], reason="timeout")
    saved, _ref = store.read()
    assert saved["lock"]["status"] == rc.AMBIGUOUS
    with pytest.raises(rc.CoordinationError, match="coordination lock held"):
        rc.acquire_lock(store, owner="other", operation=rc.OPERATION_MARKER)


# --- promotion intent / no lock across wait ---------------------------------


def test_promotion_intent_recorded_before_thaw_and_lock_released_for_wait() -> None:
    state, token = _pending_promotion()
    assert state["publication_intent"]["status"] == rc.PENDING
    assert state["publication_intent"]["target_sha"] == TARGET
    assert state["promote_pr"] == {"number": PROMOTE_PR, "head_sha": PROMOTE_HEAD, "status": rc.PENDING}
    released = rc.release_in_state(state, token=token, outcome="success")
    # The wait for the promote PR runs with the lock released while the intent
    # and pinned PR remain durable.
    assert released["lock"] is None
    assert released["publication_intent"]["status"] == rc.PENDING
    assert released["promote_pr"]["number"] == PROMOTE_PR
    # A later independent operation (watchdog/another merge) can acquire.
    acquired = rc.acquire_in_state(released, owner="watchdog", operation=rc.OPERATION_WATCHDOG, now=NOW)
    assert acquired["lock"]["operation"] == rc.OPERATION_WATCHDOG


def test_promotion_intent_requires_promote_lock_and_is_single_shot() -> None:
    state, token = _locked(rc.OPERATION_MERGE)
    with pytest.raises(rc.CoordinationError, match="promote coordination lock"):
        rc.begin_publication_in_state(
            state,
            token=token,
            version="0.2.0",
            target_sha=TARGET,
            promote_pr=PROMOTE_PR,
            promote_head=PROMOTE_HEAD,
        )
    pending, promote_token = _pending_promotion()
    with pytest.raises(rc.CoordinationError, match="already exists"):
        rc.begin_publication_in_state(
            pending,
            token=promote_token,
            version="0.2.1",
            target_sha=TARGET,
            promote_pr=43,
            promote_head=PROMOTE_HEAD,
        )


# --- promote-only landing ---------------------------------------------------


def test_only_pinned_promote_pr_head_may_land_standalone() -> None:
    state, token = _pending_promotion()
    released = rc.release_in_state(state, token=token, outcome="success")
    rc.authorize_standalone_landing(released, pr_number=PROMOTE_PR, head_sha=PROMOTE_HEAD)
    with pytest.raises(rc.CoordinationError, match="not the pinned promote PR"):
        rc.authorize_standalone_landing(released, pr_number=43, head_sha=PROMOTE_HEAD)
    with pytest.raises(rc.CoordinationError, match="not the pinned promote head"):
        rc.authorize_standalone_landing(released, pr_number=PROMOTE_PR, head_sha="e" * 40)


def test_standalone_landing_refused_without_active_intent() -> None:
    with pytest.raises(rc.CoordinationError, match="no active release publication intent"):
        rc.authorize_standalone_landing(rc.initial_state(), pr_number=PROMOTE_PR, head_sha=PROMOTE_HEAD)
    cancel_state = _cancel_locked()
    cancelled = rc.cancel_in_state(
        cancel_state,
        token=cancel_state["lock"]["token"],
        reason="operator cancelled",
    )
    with pytest.raises(rc.CoordinationError, match="no active release publication intent"):
        rc.authorize_standalone_landing(cancelled, pr_number=PROMOTE_PR, head_sha=PROMOTE_HEAD)


def test_merge_batch_validation_refuses_mixed_promote_batch() -> None:
    state, token = _pending_promotion()
    released = rc.release_in_state(state, token=token, outcome="success")
    result = rc.validate_merge_batch(
        released,
        pr_numbers=[PROMOTE_PR],
        source_heads={PROMOTE_PR: PROMOTE_HEAD},
    )
    assert result["standalone_promote_pr"] == PROMOTE_PR
    assert rc.validate_merge_batch(released, pr_numbers=[7, 8])["standalone_promote_pr"] is None
    with pytest.raises(rc.CoordinationError, match="mixed"):
        rc.validate_merge_batch(released, pr_numbers=[7, PROMOTE_PR], source_heads={7: "f" * 40})
    with pytest.raises(rc.CoordinationError, match="pinned promote head"):
        rc.validate_merge_batch(
            released,
            pr_numbers=[PROMOTE_PR],
            source_heads={PROMOTE_PR: "e" * 40},
        )


def test_mark_publication_landed_only_for_standalone_pinned_promote() -> None:
    state, token = _pending_promotion()
    landed = rc.mark_publication_landed_in_state(
        state,
        token=token,
        pr_numbers=[PROMOTE_PR],
        landing_commit=BASE,
    )
    assert landed["publication_intent"]["status"] == rc.LANDED
    assert landed["promote_pr"]["status"] == rc.LANDED
    assert landed["publication_intent"]["landing_commit"] == BASE
    with pytest.raises(rc.CoordinationError, match="mixed"):
        rc.mark_publication_landed_in_state(
            state,
            token=token,
            pr_numbers=[7, PROMOTE_PR],
            landing_commit=BASE,
        )


# --- explicit cancellation restoring the freeze -----------------------------


def _cancel_locked() -> dict[str, Any]:
    state, token = _pending_promotion()
    released = rc.release_in_state(state, token=token, outcome="success")
    return cast(
        "dict[str, Any]",
        rc.acquire_in_state(
            released,
            owner="operator",
            operation=rc.OPERATION_CANCEL,
            now=NOW,
        ),
    )


def test_explicit_cancel_restores_freeze_and_clears_promotion() -> None:
    state = _cancel_locked()
    token = state["lock"]["token"]
    cancelled = rc.cancel_in_state(state, token=token, reason="abandon promotion", restore_sha=TARGET)
    assert cancelled["lock"] is None
    assert cancelled["transaction"]["status"] == rc.RELEASED
    assert cancelled["transaction"]["outcome"] == "cancelled"
    assert cancelled["publication_intent"]["status"] == rc.CANCELLED
    assert cancelled["promote_pr"]["status"] == rc.CANCELLED
    assert cancelled["freeze"] == {"status": "present", "sha": TARGET}
    with pytest.raises(rc.CoordinationError, match="no active release publication intent"):
        rc.authorize_standalone_landing(cancelled, pr_number=PROMOTE_PR, head_sha=PROMOTE_HEAD)


def test_cancel_requires_cancel_lock_and_reason() -> None:
    state, token = _pending_promotion()
    with pytest.raises(rc.CoordinationError, match="cancel lock"):
        rc.cancel_in_state(state, token=token, reason="nope")
    cancel_state = _cancel_locked()
    with pytest.raises(rc.CoordinationError, match="requires a reason"):
        rc.cancel_in_state(cancel_state, token=cancel_state["lock"]["token"], reason=" ")


# --- watchdog/startup reconcile never authorises ----------------------------


def test_watchdog_reconcile_restores_freeze_and_blocks_without_authorising() -> None:
    state, token = _pending_promotion()
    ambiguous = rc.mark_ambiguous_in_state(state, token=token, reason="promotion interrupted")
    reconciled, action = rc.reconcile_in_state(
        ambiguous,
        observed_freeze="absent",
        mode=rc.OPERATION_WATCHDOG,
        now="2026-01-01T00:05:00Z",
    )
    assert action == "restore-freeze-and-alert"
    assert reconciled["freeze"] == {"status": "present", "sha": TARGET}
    # The intent is blocked, never authorised/resumed/published/thawed.
    assert reconciled["publication_intent"]["status"] == rc.BLOCKED
    assert reconciled["promote_pr"]["status"] == rc.BLOCKED
    assert reconciled["lock"] is None
    with pytest.raises(rc.CoordinationError, match="no active release publication intent"):
        rc.authorize_standalone_landing(reconciled, pr_number=PROMOTE_PR, head_sha=PROMOTE_HEAD)


def test_reconcile_result_explicitly_never_authorizes_resumes_publishes_or_thaws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELEASE_COORDINATION_AUTHORIZED", "1")
    store = rc.LocalFileStore(tmp_path / "state.json")
    state, token = _pending_promotion()
    store.write(rc.mark_ambiguous_in_state(state, token=token, reason="interrupted"), "")
    result = rc.reconcile(store, mode=rc.OPERATION_STARTUP, observed_freeze="absent")
    assert result == {
        "action": "restore-freeze-and-alert",
        "restored_sha": TARGET,
        "state_ref": "local",
        "authorized": False,
        "resumed": False,
        "published": False,
        "thawed": False,
        "blocked": False,
    }


def test_reconcile_with_present_freeze_alerts_but_never_resumes() -> None:
    state, token = _pending_promotion()
    ambiguous = rc.mark_ambiguous_in_state(state, token=token, reason="interrupted")
    reconciled, action = rc.reconcile_in_state(ambiguous, observed_freeze="present", mode=rc.OPERATION_WATCHDOG)
    assert action == "alert"
    assert reconciled["publication_intent"]["status"] == rc.BLOCKED
    assert reconciled["lock"] is None


def test_reconcile_rejects_non_watchdog_modes() -> None:
    state, _token = _pending_promotion()
    with pytest.raises(rc.CoordinationError, match="watchdog or startup"):
        rc.reconcile_in_state(state, observed_freeze="absent", mode=rc.OPERATION_PROMOTE)


# --- interruption / stale / unknown states block ----------------------------


def test_unknown_freeze_state_blocks_reconciliation() -> None:
    state, token = _pending_promotion()
    ambiguous = rc.mark_ambiguous_in_state(state, token=token, reason="unknown")
    blocked_state, action = rc.reconcile_in_state(ambiguous, observed_freeze="unknown", mode=rc.OPERATION_WATCHDOG)
    assert action == rc.BLOCKED
    assert blocked_state["lock"]["status"] == rc.AMBIGUOUS
    assert blocked_state["last_recovery"]["reason"] == "unknown-freeze-state"


def test_stale_interrupted_lock_blocks_instead_of_authorising() -> None:
    state, _token = _locked(rc.OPERATION_PROMOTE, owner="crashed")
    blocked_state, action = rc.reconcile_in_state(
        state,
        observed_freeze="absent",
        mode=rc.OPERATION_STARTUP,
        now="2026-01-01T02:00:00Z",
        max_lock_seconds=600,
    )
    assert action == rc.BLOCKED
    assert blocked_state["lock"]["status"] == rc.ACTIVE
    assert blocked_state["publication_intent"] is None


def test_stale_active_lock_with_pending_intent_restores_freeze_and_blocks_intent() -> None:
    state, _token = _pending_promotion()
    assert state["lock"]["status"] == rc.ACTIVE
    reconciled, action = rc.reconcile_in_state(
        state,
        observed_freeze="absent",
        mode=rc.OPERATION_WATCHDOG,
        now="2026-02-01T02:00:00Z",
        max_lock_seconds=600,
    )
    assert action == "restore-freeze-and-alert"
    assert reconciled["freeze"] == {"status": "present", "sha": TARGET}
    assert reconciled["publication_intent"]["status"] == rc.BLOCKED
    assert reconciled["promote_pr"]["status"] == rc.BLOCKED
    assert reconciled["lock"] is None
    assert reconciled["last_recovery"]["action"] == "restore-freeze-and-alert"


def test_stale_active_lock_with_pending_intent_blocks_on_unknown_freeze() -> None:
    state, _token = _pending_promotion()
    blocked, action = rc.reconcile_in_state(
        state,
        observed_freeze="unknown",
        mode=rc.OPERATION_WATCHDOG,
        now="2026-02-01T02:00:00Z",
        max_lock_seconds=600,
    )
    assert action == rc.BLOCKED
    assert blocked["lock"]["status"] == rc.ACTIVE
    assert blocked["publication_intent"]["status"] == rc.PENDING
    assert blocked["last_recovery"]["reason"] == "unknown-freeze-state"


def test_fresh_active_lock_is_busy_not_stale() -> None:
    state, _token = _locked(rc.OPERATION_MERGE)
    unchanged, action = rc.reconcile_in_state(
        state,
        observed_freeze="absent",
        mode=rc.OPERATION_WATCHDOG,
        now="2026-01-01T00:01:00Z",
        max_lock_seconds=600,
    )
    assert action == "busy"
    assert unchanged == state


def test_ambiguous_lock_without_pending_intent_cannot_clear_absent_freeze() -> None:
    state, token = _locked(rc.OPERATION_MARKER)
    ambiguous = rc.mark_ambiguous_in_state(state, token=token, reason="freeze write unknown")
    blocked_state, action = rc.reconcile_in_state(ambiguous, observed_freeze="absent", mode=rc.OPERATION_WATCHDOG)
    assert action == rc.BLOCKED
    assert blocked_state["lock"]["status"] == rc.AMBIGUOUS


def test_unknown_state_shape_blocks_validation() -> None:
    bad = {**rc.initial_state(), "lock": {"status": "weird"}}
    with pytest.raises(rc.CoordinationError, match="unknown coordination lock status"):
        rc.acquire_in_state(bad, owner="x", operation=rc.OPERATION_MERGE)
    bad_intent = {**rc.initial_state(), "publication_intent": {"status": "resumed"}}
    with pytest.raises(rc.CoordinationError, match="unknown publication intent status"):
        rc.authorize_standalone_landing(bad_intent, pr_number=1, head_sha=BASE)


def test_reconcile_restore_marker_fetches_missing_commit_from_shallow_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    shallow = tmp_path / "shallow"
    remote.mkdir()
    seed.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(seed, "init", "-q")
    (seed / "old.txt").write_text("old\n", encoding="utf-8")
    _git(seed, "add", "old.txt")
    _git(seed, "commit", "-q", "-m", "old")
    old_sha = _git(seed, "rev-parse", "HEAD")
    (seed / "new.txt").write_text("new\n", encoding="utf-8")
    _git(seed, "add", "new.txt")
    _git(seed, "commit", "-q", "-m", "new")
    _git(seed, "push", "-q", "-u", str(remote), "HEAD:main")
    remote_uri = remote.as_uri()
    _git(tmp_path, "clone", "-q", "--depth", "1", remote_uri, str(shallow))
    assert not rc._commit_available_locally(shallow, old_sha)
    monkeypatch.setenv("RELEASE_COORDINATION_AUTHORIZED", "1")
    monkeypatch.setenv("RELEASE_MARKER_REMOTE", remote_uri)
    monkeypatch.setenv("RELEASE_MARKER_TOKEN", "test-token")

    rc.reconcile_restore_marker(shallow, restore_sha=old_sha)

    assert rc._commit_available_locally(shallow, old_sha)
    remote_head = subprocess.run(
        ["git", "rev-parse", "refs/heads/release-freeze"],  # noqa: S607 - git from PATH in test
        cwd=str(remote),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    assert remote_head == old_sha


def test_marker_git_service_normalises_uninjected_https_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELEASE_COORDINATION_AUTHORIZED", "1")
    monkeypatch.setenv("RELEASE_MARKER_REMOTE", "https://github.com/owner/repo.git")
    monkeypatch.setenv("RELEASE_MARKER_TOKEN", "secret-token")
    store = rc.LocalFileStore(tmp_path / "state.json")
    recorded: dict[str, Any] = {}

    def fake_marker_git(_repo_root: Any, args: Any, *, input_bytes: Any = None) -> subprocess.CompletedProcess[bytes]:
        recorded["args"] = list(args)
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    monkeypatch.setattr(rc, "_marker_git", fake_marker_git)
    monkeypatch.setattr(rc, "_remote_ref_sha", lambda *_args, **_kwargs: None)
    result = rc.marker_git_service(
        store,
        repo_root=tmp_path,
        argv=["push", "https://github.com/owner/repo.git", "--delete", "refs/heads/release-freeze"],
        owner="test",
    )
    assert result["ref"] == "release-freeze"
    assert result["sha"] is None
    args = cast("list[str]", recorded["args"])
    assert "https://x-access-token:secret-token@github.com/owner/repo.git" in args
    state, _ref = store.read()
    assert state["freeze"] == {"status": "absent", "sha": None}
    assert state["lock"] is None
    with pytest.raises(rc.CoordinationError, match="does not match the authorised release marker remote"):
        rc.marker_git_service(
            store,
            repo_root=tmp_path,
            argv=["push", "https://evil.example/owner/repo.git", "--delete", "refs/heads/release-freeze"],
            owner="test",
        )


# --- authorised marker gate and git-backed state store ----------------------


def test_marker_cli_refuses_unauthorised_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("RELEASE_COORDINATION_AUTHORIZED", raising=False)
    monkeypatch.setenv("RELEASE_COORDINATION_STATE_FILE", str(tmp_path / "state.json"))
    code = rc.main(
        [
            "marker",
            "git",
            "--repo-root",
            str(tmp_path),
            "--remote",
            "origin",
            "--",
            "push",
            "file:///never",
            "--delete",
            "refs/heads/release-freeze",
        ]
    )
    assert code == 1
    assert "authorised release-coordination service operation" in capsys.readouterr().err


def test_marker_git_refuses_non_release_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELEASE_COORDINATION_AUTHORIZED", "1")
    monkeypatch.setenv("RELEASE_COORDINATION_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("RELEASE_MARKER_REMOTE", "file:///repo.git")
    monkeypatch.setenv("RELEASE_MARKER_TOKEN", "t")
    store = rc.LocalFileStore(tmp_path / "state.json")
    with pytest.raises(rc.CoordinationError, match="refusing to mutate non-release marker ref"):
        rc.marker_git_service(
            store,
            repo_root=tmp_path,
            argv=["push", "file:///repo.git", "refs/heads/main:refs/heads/main"],
            owner="test",
        )


def test_git_state_store_cas_round_trip_and_contention(tmp_path: Path) -> None:
    git = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False, timeout=30)  # noqa: S607 - resolve git from PATH in test
    if git.returncode != 0:
        pytest.skip("git is required for the durable state store test")
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")

    store = rc.GitStateStore(repo, remote="origin", branch=rc.STATE_BRANCH, path_in_branch=rc.STATE_PATH)
    state, ref = store.read()
    assert state == rc.initial_state()
    assert ref == ""
    locked = rc.acquire_in_state(state, owner="merge", operation=rc.OPERATION_MERGE, now=NOW)
    new_ref = store.write(locked, ref)
    assert new_ref != ""
    state2, ref2 = store.read()
    assert state2["lock"]["owner"] == "merge"
    assert ref2 == new_ref
    with pytest.raises(rc.LockContentionError, match="compare-and-swap rejected"):
        store.write(rc.release_in_state(state2, token=state2["lock"]["token"], outcome="success"), "")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],  # noqa: S607 - git from PATH
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout.strip()
