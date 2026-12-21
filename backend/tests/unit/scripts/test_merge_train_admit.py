"""Unit tests for .github/scripts/merge_train_admit.py.

Focus: the two security validators the Sonar pythonsecurity rules flagged (repo
slug validation for the command-argument path, path confinement for the manifest
output), plus the `fast_tier_state` head-narrowing behaviour. No network, no git:
`_gh_json` is monkeypatched where a call would otherwise shell out.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest


def _load(script_name: str):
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


admit = _load("merge_train_admit.py")


def test_validate_repo_accepts_owner_name_slugs() -> None:
    assert admit.validate_repo("farnalabs/farna-control") == "farnalabs/farna-control"
    assert admit.validate_repo("owner/repo.with.dots_and-dashes") == "owner/repo.with.dots_and-dashes"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "farnalabs",
        "farnalabs/",
        "/repo",
        "a/b/c",
        "owner/name extra",
        "owner/na;me",
        "owner/$(id)",
    ],
    ids=[
        "empty",
        "no-slash",
        "trailing-slash",
        "leading-slash",
        "two-slashes",
        "space-in-name",
        "semicolon",
        "shell-substitution",
    ],
)
def test_validate_repo_rejects_bad_slug(bad: str) -> None:
    with pytest.raises(SystemExit):
        admit.validate_repo(bad)


def test_resolve_within_accepts_path_inside_base(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    accepted = base / "train_manifest.json"
    resolved = admit.resolve_within(str(accepted), (base,))
    assert resolved == accepted
    assert resolved.is_relative_to(base)


def test_resolve_within_rejects_parent_escape(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    escape = base / ".." / "escape.json"
    with pytest.raises(SystemExit):
        admit.resolve_within(str(escape), (base,))


def test_main_rejects_bad_repo_before_doing_anything(monkeypatch, tmp_path: Path) -> None:
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner name"])
    with pytest.raises(SystemExit):
        admit.main()


def test_main_fails_loud_when_listing_open_prs_errors(monkeypatch, tmp_path: Path, capsys) -> None:
    out = tmp_path / "manifest.json"

    def explode(_args):
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_gh_json", explode)
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner/name"])
    assert admit.main() == 1
    assert "could not list open PRs" in capsys.readouterr().err


def test_main_treats_a_non_list_pr_response_as_empty(monkeypatch, tmp_path: Path) -> None:
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(admit, "_gh_json", lambda _args: {"unexpected": True})
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner/name"])
    assert admit.main() == 0
    assert not json.loads(out.read_text(encoding="utf-8"))["admitted"]


def test_fast_tier_state_green_when_head_matches(monkeypatch) -> None:
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: [{"headSha": "abc123", "conclusion": "success", "status": "completed"}],
    )
    state, _detail = admit.fast_tier_state("feature", "abc123")
    assert state == "green"


def test_fast_tier_state_waits_when_only_an_older_head_ran(monkeypatch) -> None:
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: [{"headSha": "oldsha", "conclusion": "success", "status": "completed"}],
    )
    state, detail = admit.fast_tier_state("feature", "newsha")
    assert state == "waiting"
    assert "newsha" in detail


def test_fast_tier_state_failed_on_red_conclusion(monkeypatch) -> None:
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: [{"headSha": "abc123", "conclusion": "failure", "status": "completed"}],
    )
    state, _detail = admit.fast_tier_state("feature", "abc123")
    assert state == "failed"


def test_fast_tier_state_waits_when_no_runs_object(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_gh_json", lambda _args: None)
    state, _detail = admit.fast_tier_state("feature", "abc123")
    assert state == "waiting"


def _evaluate_approved_pr(
    monkeypatch,
    *,
    commit_date: str,
    api_error: bool = False,
    labels: list[dict] | None = None,
    nominated: list[int] | None = None,
    fast_tier: tuple[str, str] = ("green", ""),
    dropped: tuple[bool, str] = (False, ""),
    halved: tuple[bool, str] = (False, ""),
    reviews: list[dict] | None = None,
) -> tuple[str, str]:
    """Run ``evaluate`` for an approved PR whose head was committed at ``commit_date``.

    ``reviews`` overrides the reviews payload served to ``approval_covers_head``
    (default: one APPROVED review) so a test can model a PR with no approval.
    """
    review_payload = reviews if reviews is not None else [{"state": "APPROVED", "submitted_at": "2026-11-28T07:51:11Z", "commit_id": "abc123"}]
    commits = [{"sha": "abc123", "parents": [{"sha": "p"}], "commit": {"committer": {"date": commit_date}}}]

    def fake_run(argv, **_kwargs):
        if api_error:
            raise RuntimeError("HTTP 502")
        return json.dumps(review_payload if "/reviews?" in argv[-1] else commits)

    detail = {"reviewDecision": "APPROVED", "headRefOid": "abc123", "reviews": [{"state": "APPROVED", "author": {"login": "farna-reviewbot"}}]}
    monkeypatch.setattr(admit, "_run", fake_run)
    monkeypatch.setattr(admit, "_gh_json", lambda _args: detail)
    monkeypatch.setattr(admit, "same_repo_ok", lambda _repo, _number: (True, ""))
    monkeypatch.setattr(admit, "dropped_within_hour", lambda _repo, _number, _now: dropped)
    monkeypatch.setattr(admit, "deferred_by_halve", lambda _repo, _number, _now: halved)
    monkeypatch.setattr(admit, "fast_tier_state", lambda _branch, _sha: fast_tier)
    pr = {"number": 3648, "baseRefName": "main", "labels": labels or []}
    return admit.evaluate("owner/name", pr, admit._utc_now(), nominated=nominated)


def test_evaluate_admits_a_covering_approval(monkeypatch) -> None:
    state, _detail = _evaluate_approved_pr(monkeypatch, commit_date="2026-11-28T07:00:00Z")
    assert state == "admit"


def test_evaluate_skips_a_held_pr_before_any_network_read(monkeypatch) -> None:
    """A hold label must block admission even when every other gate would admit.

    The eligibility gate only asks whether ANY PR is worth a train, so a held PR
    could otherwise be admitted on a tick another PR made eligible. This also
    asserts the check short-circuits before the per-PR ``gh`` reads.
    """

    def _explode(*_args, **_kwargs):
        raise AssertionError("a held PR must not reach same_repo/gh reads")

    monkeypatch.setattr(admit, "same_repo_ok", _explode)
    monkeypatch.setattr(admit, "_gh_json", _explode)
    state, detail = admit.evaluate(
        "owner/name",
        {"number": 1, "baseRefName": "main", "labels": [{"name": "manual-delivery"}]},
        admit._utc_now(),
    )
    assert state == "skip"
    assert "hold label" in detail


def test_evaluate_admits_when_a_fix_lands_after_the_approval(monkeypatch, capsys) -> None:
    """A fix pushed after approval does not clear it, so the PR is admitted.

    The merge step no longer refuses a post-approval commit, so admission must
    not skip one either (the owner's directive: a new push must not clear the
    approval).
    """
    state, _detail = _evaluate_approved_pr(monkeypatch, commit_date="2026-11-28T09:11:43Z")
    assert state == "admit"
    assert "::warning::PR #3648 is NOT admitted" not in capsys.readouterr().out


def test_evaluate_fails_closed_when_the_approval_cannot_be_verified(monkeypatch) -> None:
    state, detail = _evaluate_approved_pr(monkeypatch, commit_date="2026-11-28T07:00:00Z", api_error=True)
    assert state == "skip"
    assert "could not verify" in detail


# --- the merge-queue-failed hold is keyed on the failed head revision ---------

#: Fixed clock: every event below is expressed relative to this instant.
_NOW = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)
_HEAD_FAILED = "a" * 40
_HEAD_NEW = "b" * 40
_HEAD_ANOTHER = "c" * 40


def _set_label_state(monkeypatch, *, labels: set[str], head: str | None, markers: list[str] | None) -> None:
    """Wire the admission probes to a fake PR label/head/marker state."""
    monkeypatch.setattr(admit, "_pr_label_names", lambda _repo, _number: set(labels))
    if head is not None:
        monkeypatch.setattr(admit, "_pr_head_sha", lambda _repo, _number: head)
    if markers is not None:
        monkeypatch.setattr(admit, "_failed_head_marker_events", lambda _repo, _number: list(markers))


def test_failed_label_removed_releases_the_pr_immediately(monkeypatch) -> None:
    """Removing the label is the explicit operator release."""
    monkeypatch.setattr(admit, "_pr_label_names", lambda _repo, _number: set())

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("a removed label must not need the head or marker reads")

    monkeypatch.setattr(admit, "_pr_head_sha", _unexpected)
    monkeypatch.setattr(admit, "_failed_head_marker_events", _unexpected)
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is False
    assert "eligible immediately" in note


def test_unchanged_failed_head_is_held_beyond_one_hour(monkeypatch) -> None:
    """Time alone never releases a failed revision: the marker still matches the head."""
    _set_label_state(monkeypatch, labels={admit.FAILED_LABEL}, head=_HEAD_FAILED, markers=[_HEAD_FAILED])
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "holds failed head" in note
    assert "new head" in note


def test_new_head_is_eligible_even_with_the_failed_label_present(monkeypatch) -> None:
    """A different current head is a new revision, so a stale failed marker does not hold it."""
    _set_label_state(monkeypatch, labels={admit.FAILED_LABEL}, head=_HEAD_NEW, markers=[_HEAD_FAILED])
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is False
    assert "head changed" in note


def test_legacy_label_without_marker_is_held_fail_closed(monkeypatch) -> None:
    """A label from before the marker mechanism is held, never failed open into a loop."""
    _set_label_state(monkeypatch, labels={admit.FAILED_LABEL}, head=_HEAD_FAILED, markers=[])
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "legacy label" in note
    assert "fail-closed" in note


def test_duplicate_markers_use_the_latest_recorded_head(monkeypatch) -> None:
    """The latest marker wins: an older marker for the current head cannot override a newer one."""
    _set_label_state(monkeypatch, labels={admit.FAILED_LABEL}, head=_HEAD_ANOTHER, markers=[_HEAD_ANOTHER, _HEAD_NEW])
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is False
    assert "head changed" in note
    assert _HEAD_NEW[:12] in note

    _set_label_state(monkeypatch, labels={admit.FAILED_LABEL}, head=_HEAD_NEW, markers=[_HEAD_ANOTHER, _HEAD_ANOTHER, _HEAD_NEW])
    held, held_note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert held is True
    assert "holds failed head" in held_note


def test_failed_head_markers_are_ordered_by_comment_time(monkeypatch) -> None:
    """Reader returns markers oldest-first, ignoring non-marker comments, so last is latest."""
    comments = [
        {
            "body": f"newer\n{admit.format_failed_head_marker(_HEAD_NEW)}",
            "created_at": "2026-11-30T11:55:00Z",
        },
        {"body": "no marker here", "created_at": "2026-11-30T11:50:00Z"},
        {
            "body": f"older\n{admit.format_failed_head_marker(_HEAD_FAILED)}",
            "created_at": "2026-11-30T11:00:00Z",
        },
    ]
    monkeypatch.setattr(admit, "_pr_bot_comments", lambda _repo, _number: comments)
    assert admit._failed_head_marker_events("owner/name", 7) == [_HEAD_FAILED, _HEAD_NEW]


def _raise_read_error(_repo: str, _number: int) -> set[str]:
    raise RuntimeError("HTTP 502")


def _raise_head_error(_repo: str, _number: int) -> str:
    raise RuntimeError("HTTP 502")


def _raise_marker_error(_repo: str, _number: int) -> list[str]:
    raise RuntimeError("HTTP 502")


def test_hold_fails_closed_when_the_label_read_errors(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_pr_label_names", _raise_read_error)
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "fail-closed" in note


def test_hold_fails_closed_when_the_head_read_errors(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_pr_label_names", lambda _repo, _number: {admit.FAILED_LABEL})
    monkeypatch.setattr(admit, "_failed_head_marker_events", lambda _repo, _number: [_HEAD_FAILED])
    monkeypatch.setattr(admit, "_pr_head_sha", _raise_head_error)
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "fail-closed" in note


def test_hold_fails_closed_when_the_marker_read_errors(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_pr_label_names", lambda _repo, _number: {admit.FAILED_LABEL})
    monkeypatch.setattr(admit, "_pr_head_sha", lambda _repo, _number: _HEAD_FAILED)
    monkeypatch.setattr(admit, "_failed_head_marker_events", _raise_marker_error)
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "fail-closed" in note


def test_pr_label_names_reads_the_current_labels(monkeypatch) -> None:
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: {"labels": [{"name": "hotfix"}, {"name": admit.FAILED_LABEL}]},
    )
    assert admit._pr_label_names("owner/name", 7) == {"hotfix", admit.FAILED_LABEL}


def test_pr_label_names_raises_on_an_unreadable_response(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_gh_json", lambda _args: None)
    with pytest.raises(RuntimeError):
        admit._pr_label_names("owner/name", 7)


def test_pr_head_sha_reads_the_current_head(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_gh_json", lambda _args: {"headRefOid": _HEAD_FAILED})
    assert admit._pr_head_sha("owner/name", 7) == _HEAD_FAILED


@pytest.mark.parametrize("payload", [None, {}, {"headRefOid": ""}, {"headRefOid": "bad sha"}], ids=["none", "empty-map", "blank", "invalid"])
def test_pr_head_sha_raises_on_an_unreadable_response(monkeypatch, payload: object) -> None:
    monkeypatch.setattr(admit, "_gh_json", lambda _args: payload)
    with pytest.raises(RuntimeError):
        admit._pr_head_sha("owner/name", 7)


def test_hold_does_not_read_head_or_markers_when_the_label_is_absent(monkeypatch) -> None:
    """The presence check answers the common case, so the head/marker reads are skipped."""
    monkeypatch.setattr(admit, "_gh_json", lambda _args: {"labels": []})

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("head and marker reads must not run when the label is absent")

    monkeypatch.setattr(admit, "_run", _unexpected)
    monkeypatch.setattr(admit, "_pr_head_sha", _unexpected)
    monkeypatch.setattr(admit, "_failed_head_marker_events", _unexpected)
    dropped, _note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is False


def test_hold_reads_the_marker_end_to_end_through_real_probes(monkeypatch) -> None:
    """Label present + bot marker matching the current head -> held."""
    canned_comments = json.dumps(
        [
            [
                {
                    "user": {"login": "github-actions[bot]"},
                    "body": admit.format_failed_head_marker(_HEAD_FAILED),
                    "created_at": "2026-11-30T11:45:00Z",
                }
            ]
        ]
    )

    def fake_gh_json(args):
        if "headRefOid" in args:
            return {"headRefOid": _HEAD_FAILED}
        return {"labels": [{"name": admit.FAILED_LABEL}]}

    monkeypatch.setattr(admit, "_gh_json", fake_gh_json)
    monkeypatch.setattr(admit, "_run", lambda _argv, **_kwargs: canned_comments)
    dropped, note = admit.dropped_within_hour("owner/name", 7, _NOW)
    assert dropped is True
    assert "holds failed head" in note


def test_record_failed_head_marker_writes_the_head_and_no_secret(monkeypatch) -> None:
    """The record helper posts the marker for the exact head and never leaks a token."""
    calls: list[list[str]] = []
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_SECRET_SENTINEL")

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return ""

    monkeypatch.setattr(admit, "_run", fake_run)
    resolved = admit.record_failed_head_marker("owner/name", 7, _HEAD_FAILED)
    assert resolved == _HEAD_FAILED
    assert len(calls) == 1
    assert calls[0][:4] == ["gh", "pr", "comment", "7"]
    body = calls[0][calls[0].index("--body") + 1]
    assert admit.format_failed_head_marker(_HEAD_FAILED) in body
    assert _HEAD_FAILED in body
    assert "ghp_SECRET_SENTINEL" not in body


def test_record_failed_head_marker_reads_current_head_when_omitted(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(admit, "_pr_head_sha", lambda _repo, _number: _HEAD_NEW)
    monkeypatch.setattr(admit, "_run", lambda argv, **_kwargs: calls.append(list(argv)) or "")
    resolved = admit.record_failed_head_marker("owner/name", 7)
    assert resolved == _HEAD_NEW
    body = calls[0][calls[0].index("--body") + 1]
    assert admit.format_failed_head_marker(_HEAD_NEW) in body


@pytest.mark.parametrize("bad", ["", "bad sha", "x-->\nmore", "a" * 101], ids=["empty", "space", "markup", "too-long"])
def test_record_failed_head_marker_rejects_an_unsafe_head(monkeypatch, bad: str) -> None:
    def _unexpected(*_args, **_kwargs):
        raise AssertionError("an invalid head must not be posted")

    monkeypatch.setattr(admit, "_run", _unexpected)
    with pytest.raises(ValueError, match="head SHA"):
        admit.record_failed_head_marker("owner/name", 7, bad)


def test_main_record_failed_head_subcommand_records_the_marker(monkeypatch, capsys) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(admit, "_run", lambda argv, **_kwargs: calls.append(list(argv)) or "")
    monkeypatch.setattr(
        sys,
        "argv",
        ["merge_train_admit.py", "record-failed-head", "--repo", "owner/name", "--pr", "7", "--head-sha", _HEAD_FAILED],
    )
    assert admit.main() == 0
    body = calls[0][calls[0].index("--body") + 1]
    assert admit.format_failed_head_marker(_HEAD_FAILED) in body
    captured = capsys.readouterr().out
    assert "recorded the merge-queue-failed failed-head marker" in captured


def test_main_record_failed_head_subcommand_rejects_a_bad_repo(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "record-failed-head", "--repo", "bad repo", "--pr", "7"])
    with pytest.raises(SystemExit):
        admit.main()


def test_main_record_failed_head_subcommand_warns_on_record_failure(monkeypatch, capsys) -> None:
    def _boom(_argv, **_kwargs):
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_run", _boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["merge_train_admit.py", "record-failed-head", "--repo", "owner/name", "--pr", "7", "--head-sha", _HEAD_FAILED],
    )
    assert admit.main() == 1
    assert "could not record the merge-queue-failed failed-head marker" in capsys.readouterr().err


# --- a batch of four per run (FAR-2949) ---------------------------------------


def _record(number: int, detail: str = "approved and fast-tier green at head") -> dict:
    return {"number": number, "title": f"PR {number}", "head_ref": f"branch-{number}", "detail": detail}


def test_compose_manifest_admits_the_oldest_four_by_default() -> None:
    """The oldest four eligible PRs are admitted, oldest first."""
    eligible = [_record(number) for number in (10, 11, 12, 13, 14)]
    manifest = admit.compose_manifest("owner/name", eligible, [], [])

    assert [pr["number"] for pr in manifest["admitted"]] == [10, 11, 12, 13]
    assert manifest["batch_size"] == 4
    assert manifest["eligible_count"] == 5
    assert manifest["deferred_count"] == 1


def test_compose_manifest_reports_the_fifth_eligible_pr_as_waiting() -> None:
    """A PR beyond the batch is deferred to the next run, not admitted or dropped."""
    eligible = [_record(number) for number in (10, 11, 12, 13, 14)]
    manifest = admit.compose_manifest("owner/name", eligible, [], [])

    waiting_numbers = [pr["number"] for pr in manifest["waiting"]]
    assert waiting_numbers == [14]
    deferred = manifest["waiting"][0]
    assert deferred["detail"].startswith("eligible; waiting for the next run")
    assert "batch of 4" in deferred["detail"]


def test_compose_manifest_records_the_batch_size() -> None:
    """The manifest exposes the effective batch size for the caller/audit."""
    manifest = admit.compose_manifest("owner/name", [_record(1)], [], [], batch_size=2)

    assert manifest["batch_size"] == 2
    assert [pr["number"] for pr in manifest["admitted"]] == [1]


def test_compose_manifest_with_no_eligible_pr_admits_nothing() -> None:
    """An empty admission keeps the waiting/skipped records and reports zero deferred."""
    manifest = admit.compose_manifest("owner/name", [], [{"number": 3}], [{"number": 4}])

    assert not manifest["admitted"]
    assert manifest["deferred_count"] == 0
    assert manifest["waiting"] == [{"number": 3}]
    assert manifest["skipped"] == [{"number": 4}]


def test_compose_manifest_has_no_multi_knob_config() -> None:
    """Sizing is ONE knob: the target/ceiling/window knobs stay gone."""
    manifest = admit.compose_manifest("owner/name", [_record(1)], [], [])

    assert "train_target" not in manifest
    assert "train_max" not in manifest
    assert "window_minutes" not in manifest
    assert "cap" not in manifest
    assert manifest["batch_size"] == admit.DEFAULT_BATCH_SIZE


# --- batch size resolution ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 4),
        ("", 4),
        ("   ", 4),
        ("2", 2),
        ("8", 8),
        ("0", 4),
        ("-3", 4),
        ("four", 4),
    ],
    ids=["unset", "empty", "blank", "two", "eight", "zero", "negative", "not-a-number"],
)
def test_resolve_batch_size_defaults_to_four(raw, expected: int) -> None:
    """TRAIN_BATCH_SIZE is optional; anything invalid falls back to 4."""
    assert admit.resolve_batch_size(raw) == expected


# --- the batch-halve deferral -------------------------------------------------


def test_halve_marker_defers_a_pr_within_the_window(monkeypatch) -> None:
    """A PR carrying a recent `merge-train-halve` comment is deferred one hour."""
    monkeypatch.setattr(admit, "_halve_marker_events", lambda _repo, _number: ["2026-11-30T11:30:00Z"])
    deferred, note = admit.deferred_by_halve("owner/name", 7, _NOW)
    assert deferred is True
    assert "within the 1h window" in note


def test_halve_marker_releases_a_pr_outside_the_window(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_halve_marker_events", lambda _repo, _number: ["2026-11-30T10:00:00Z"])
    deferred, note = admit.deferred_by_halve("owner/name", 7, _NOW)
    assert deferred is False
    assert "outside the 1h window" in note


def test_halve_marker_absent_does_not_defer(monkeypatch) -> None:
    monkeypatch.setattr(admit, "_halve_marker_events", lambda _repo, _number: [])
    deferred, note = admit.deferred_by_halve("owner/name", 7, _NOW)
    assert deferred is False
    assert "no batch-halve marker" in note


def test_halve_marker_read_error_fails_open(monkeypatch) -> None:
    def _raise(_repo: str, _number: int) -> list[str]:
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_halve_marker_events", _raise)
    deferred, note = admit.deferred_by_halve("owner/name", 7, _NOW)
    assert deferred is False
    assert "fail open" in note


def test_evaluate_skips_a_pr_carrying_the_halve_marker(monkeypatch) -> None:
    """End-to-end: the halve deferral is one of `evaluate`'s admission gates."""
    monkeypatch.setattr(admit, "same_repo_ok", lambda _repo, _number: (True, ""))
    monkeypatch.setattr(admit, "dropped_within_hour", lambda _repo, _number, _now: (False, ""))
    monkeypatch.setattr(admit, "deferred_by_halve", lambda _repo, _number, _now: (True, "deferred by the previous batch halve"))
    monkeypatch.setattr(admit, "fast_tier_state", lambda _branch, _sha: ("green", ""))
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: {"reviewDecision": "APPROVED", "headRefOid": "abc", "reviews": [{"state": "APPROVED", "author": {"login": "farna-reviewbot"}}]},
    )
    monkeypatch.setattr(admit, "approval_covers_head", lambda _repo, _number: (True, ""))
    state, detail = admit.evaluate("owner/name", {"number": 7, "baseRefName": "main", "labels": []}, _NOW)
    assert state == "skip"
    assert "halve" in detail


# --- the OPT-IN nominated PR set (FAR-3024) -----------------------------------


@pytest.mark.parametrize("raw", [None, "", "   ", ","], ids=["none", "empty", "blank", "commas-only"])
def test_parse_nominated_prs_empty_means_auto_selection(raw) -> None:
    """Empty or absent nomination is auto-selection, exactly today's behaviour."""
    assert not admit.parse_nominated_prs(raw)


def test_parse_nominated_prs_parses_ordered_numbers() -> None:
    assert admit.parse_nominated_prs(" 12, 3 ,7 ") == [12, 3, 7]


def test_parse_nominated_prs_de_duplicates_preserving_first_order() -> None:
    """A repeated PR must not be admitted (and squash-merged) twice."""
    assert admit.parse_nominated_prs("10,11,10,12,11") == [10, 11, 12]
    assert admit.parse_nominated_prs("7,7,7") == [7]


@pytest.mark.parametrize("raw", ["1,two", "1, 2.5", "1,,abc"], ids=["word", "float", "mixed"])
def test_parse_nominated_prs_rejects_a_non_numeric_token(raw) -> None:
    """A malformed nomination fails loud; it must never silently drop a token."""
    with pytest.raises(SystemExit):
        admit.parse_nominated_prs(raw)


@pytest.mark.parametrize("raw", ["0", "-1", "1,0"], ids=["zero", "negative", "mixed"])
def test_parse_nominated_prs_rejects_a_non_positive_number(raw) -> None:
    with pytest.raises(SystemExit):
        admit.parse_nominated_prs(raw)


def test_nominated_selection_preserves_the_nominated_order() -> None:
    eligible = [_record(number) for number in (10, 11, 12)]
    manifest = admit.compose_manifest("owner/name", eligible, [], [], nominated=[12, 10])
    assert [pr["number"] for pr in manifest["admitted"]] == [12, 10]
    assert manifest["nominated"] == [12, 10]


def test_nominated_admits_only_admissible_prs() -> None:
    """A nominated PR that admission did not mark eligible is not admitted."""
    eligible = [_record(10), _record(12)]
    waiting = [_record(11, "fast tier pending")]
    skipped = [_record(13, "not approved")]
    manifest = admit.compose_manifest("owner/name", eligible, waiting, skipped, nominated=[11, 10, 13])

    assert [pr["number"] for pr in manifest["admitted"]] == [10]
    # The open-but-inadmissible PRs stay reported once (in waiting/skipped), not duplicated.
    assert [pr["number"] for pr in manifest["waiting"]] == [11]
    assert [pr["number"] for pr in manifest["skipped"]] == [13]


def test_nominated_unmatched_pr_is_reported_not_admitted() -> None:
    """A nominated number that is not an open PR is reported, never admitted."""
    eligible = [_record(10)]
    manifest = admit.compose_manifest("owner/name", eligible, [], [], nominated=[10, 999])

    assert [pr["number"] for pr in manifest["admitted"]] == [10]
    assert any(pr["number"] == 999 for pr in manifest["skipped"])


def test_nominated_set_is_capped_at_batch_size_with_deferral() -> None:
    """A nomination larger than the batch admits the first N and defers the rest."""
    eligible = [_record(number) for number in (10, 11, 12, 13, 14)]
    manifest = admit.compose_manifest("owner/name", eligible, [], [], batch_size=4, nominated=[10, 11, 12, 13, 14])

    assert [pr["number"] for pr in manifest["admitted"]] == [10, 11, 12, 13]
    assert manifest["deferred_count"] == 1
    assert [pr["number"] for pr in manifest["waiting"]] == [14]
    assert manifest["waiting"][0]["detail"].startswith("nominated; waiting for the next run")


def test_empty_nomination_equals_todays_selection() -> None:
    """Regression: an empty/absent nomination is byte-for-byte today's manifest."""
    eligible = [_record(number) for number in (10, 11, 12, 13, 14)]
    baseline = admit.compose_manifest("owner/name", eligible, [], [])

    assert admit.compose_manifest("owner/name", eligible, [], [], nominated=None) == baseline
    assert admit.compose_manifest("owner/name", eligible, [], [], nominated=[]) == baseline


def test_main_fails_loud_when_no_nominated_pr_is_admissible(monkeypatch, tmp_path: Path, capsys) -> None:
    """A nomination with zero admissible PRs fails loud; it never auto-selects."""
    monkeypatch.setenv(admit.NOMINATED_PRS_ENV, "999")
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: [{"number": 1, "title": "t", "headRefName": "b", "baseRefName": "main", "createdAt": "2026-01-01", "labels": []}],
    )
    monkeypatch.setattr(admit, "evaluate", lambda *_args, **_kwargs: ("skip", "not approved"))
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner/name"])

    assert admit.main() == 1
    captured = capsys.readouterr()
    assert "::error::" in captured.err
    assert "refusing to fall back to auto-selection" in captured.err
    # The manifest is still written so the artifact records what happened.
    assert out.exists()


def test_main_reports_the_nominated_count_not_the_eligible_count(monkeypatch, tmp_path: Path, capsys) -> None:
    """A nominated run's operator message counts the nominated set, not eligibility."""
    monkeypatch.setenv(admit.NOMINATED_PRS_ENV, "10,11")
    monkeypatch.setattr(
        admit,
        "_gh_json",
        lambda _args: [{"number": n, "title": "t", "headRefName": "b", "baseRefName": "main", "createdAt": "2026-01-01", "labels": []} for n in (10, 11, 12)],
    )
    monkeypatch.setattr(admit, "evaluate", lambda *_args, **_kwargs: ("admit", "approved and fast-tier green at head"))
    out = tmp_path / "manifest.json"
    monkeypatch.setattr(sys, "argv", ["merge_train_admit.py", "--out", str(out), "--repo", "owner/name"])

    assert admit.main() == 0
    printed = capsys.readouterr().out
    assert "of 2 nominated" in printed
    assert "of 3 eligible" not in printed


# --- FAR-3032: the nominated escape hatch for held / hotfix PRs ---------------


def test_nominated_override_returns_the_skip_labels_for_a_nominated_pr() -> None:
    labels = {"manual-delivery", "hotfix", "changelog: none"}
    assert admit._nominated_override(12, labels, [12]) == ["hotfix", "manual-delivery"]


def test_nominated_override_is_empty_for_an_unnominated_pr() -> None:
    assert not admit._nominated_override(12, {"hotfix"}, [99])
    assert not admit._nominated_override(12, {"hotfix"}, None)


def test_evaluate_admits_a_nominated_manual_delivery_pr(monkeypatch) -> None:
    """The escape hatch: a nominated held PR is admitted instead of skipped."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "manual-delivery"}],
        nominated=[3648],
    )
    assert state == "admit"
    assert detail == "approved and fast-tier green at head"


def test_evaluate_admits_a_nominated_hotfix_pr(monkeypatch) -> None:
    state, _detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "hotfix"}],
        nominated=[3648],
    )
    assert state == "admit"


@pytest.mark.parametrize("held_label", sorted(admit.eligibility.HELD_LABELS))
def test_evaluate_admits_a_nominated_held_pr(monkeypatch, held_label: str) -> None:
    """Every hold label is overridden by a nomination (the escape hatch)."""
    state, _detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": held_label}],
        nominated=[3648],
    )
    assert state == "admit"


def test_evaluate_skips_a_held_pr_whose_number_was_not_nominated(monkeypatch) -> None:
    """The override is scoped to the named PRs, not the whole run."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "manual-delivery"}],
        nominated=[999],
    )
    assert state == "skip"
    assert "hold label" in detail


def test_evaluate_skips_a_hotfix_pr_when_nothing_is_nominated(monkeypatch) -> None:
    """Regression: the default (no nomination) still skips a hotfix PR."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "hotfix"}],
    )
    assert state == "skip"
    assert "hotfix label" in detail


def test_nominated_held_pr_still_requires_a_covering_approval(monkeypatch) -> None:
    """The override covers the label gate only - a PR with no approval still skips."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T09:11:43Z",
        labels=[{"name": "manual-delivery"}],
        nominated=[3648],
        reviews=[],
    )
    assert state == "skip"
    assert "approval does not cover the head" in detail


def test_nominated_hotfix_pr_still_requires_a_green_fast_tier(monkeypatch) -> None:
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "hotfix"}],
        nominated=[3648],
        fast_tier=("failed", "fast tier conclusion failure"),
    )
    assert state == "skip"
    assert "fast tier" in detail


def test_nominated_pr_bypasses_the_failed_revision_hold(monkeypatch) -> None:
    """FAR-3035: a nominated PR inside the failed-revision hold is admitted, not skipped.

    This replaces the earlier FAR-3032 expectation that a nomination covered only
    the hold/hotfix label gate; the hold is a SELECTION deferral,
    so the same escape hatch now overrides it - while every validation gate below
    still applies.
    """
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        nominated=[3648],
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
    )
    assert state == "admit"
    assert detail == "approved and fast-tier green at head"


def test_nominated_pr_bypasses_the_hold_even_when_it_is_also_held(monkeypatch) -> None:
    """The two overrides compose: held + failed-revision hold, nominated, still admitted."""
    state, _detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        labels=[{"name": "manual-delivery"}],
        nominated=[3648],
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
    )
    assert state == "admit"


def test_non_nominated_pr_is_still_deferred_by_the_hold(monkeypatch) -> None:
    """Default with no nomination is unchanged: the full hold still defers."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
    )
    assert state == "skip"
    assert "hold" in detail


def test_pr_nominated_under_another_number_is_still_deferred_by_the_hold(monkeypatch) -> None:
    """The hold override is scoped to the named PR, never the whole run."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        nominated=[999],
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
    )
    assert state == "skip"
    assert "hold" in detail


def test_nominated_pr_bypasses_the_batch_halve_deferral(monkeypatch) -> None:
    """FAR-3035: the halve deferral is the same transient class and is overridden too."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        nominated=[3648],
        halved=(True, "deferred by the previous batch halve 5m ago (within the 1h window)"),
    )
    assert state == "admit"
    assert detail == "approved and fast-tier green at head"


def test_non_nominated_pr_is_still_deferred_by_the_batch_halve(monkeypatch) -> None:
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        halved=(True, "deferred by the previous batch halve 5m ago (within the 1h window)"),
    )
    assert state == "skip"
    assert "batch halve" in detail


def test_nominated_pr_bypassing_the_hold_still_requires_a_green_fast_tier(monkeypatch) -> None:
    """Nomination overrides SELECTION, never VALIDATION: a red fast tier still skips."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T07:00:00Z",
        nominated=[3648],
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
        fast_tier=("failed", "fast tier conclusion failure"),
    )
    assert state == "skip"
    assert "fast tier" in detail


def test_nominated_failed_revision_hold_pr_still_requires_a_covering_approval(monkeypatch) -> None:
    """The hold override does not relax the approval gate: no approval skips."""
    state, detail = _evaluate_approved_pr(
        monkeypatch,
        commit_date="2026-11-28T09:11:43Z",
        nominated=[3648],
        dropped=(True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"),
        reviews=[],
    )
    assert state == "skip"
    assert "approval does not cover the head" in detail


def test_nominated_hold_override_is_recorded_for_audit(monkeypatch) -> None:
    """A hold override must be visible: the accumulator names the deferral."""
    overrides: list[str] = []
    reviews = [{"state": "APPROVED", "submitted_at": "2026-11-28T07:51:11Z", "commit_id": "abc123"}]
    commits = [{"sha": "abc123", "parents": [{"sha": "p"}], "commit": {"committer": {"date": "2026-11-28T07:00:00Z"}}}]

    def fake_run(argv, **_kwargs):
        return json.dumps(reviews if "/reviews?" in argv[-1] else commits)

    detail_json = {"reviewDecision": "APPROVED", "headRefOid": "abc123", "reviews": [{"state": "APPROVED", "author": {"login": "farna-reviewbot"}}]}
    monkeypatch.setattr(admit, "_run", fake_run)
    monkeypatch.setattr(admit, "_gh_json", lambda _args: detail_json)
    monkeypatch.setattr(admit, "same_repo_ok", lambda _repo, _number: (True, ""))
    monkeypatch.setattr(admit, "dropped_within_hour", lambda _repo, _number, _now: (True, "merge-queue-failed hold: failed head aaaaaaaaaaaa"))
    monkeypatch.setattr(admit, "deferred_by_halve", lambda _repo, _number, _now: (False, ""))
    monkeypatch.setattr(admit, "fast_tier_state", lambda _branch, _sha: ("green", ""))
    pr = {"number": 3648, "baseRefName": "main", "labels": []}
    state, _detail = admit.evaluate("owner/name", pr, admit._utc_now(), nominated=[3648], overrides=overrides)
    assert state == "admit"
    assert len(overrides) == 1
    assert "merge-queue-failed hold" in overrides[0]


def _collect_one(monkeypatch, *, labels: list[dict], nominated: list[int] | None, deferral_override: str | None = None) -> dict:
    def _fake_evaluate(_repo, _pr, _now, *, nominated=None, overrides=None):
        if deferral_override is not None and overrides is not None:
            overrides.append(deferral_override)
        return "admit", "approved and fast-tier green at head"

    monkeypatch.setattr(admit, "evaluate", _fake_evaluate)
    prs = [
        {
            "number": 12,
            "title": "PR 12",
            "headRefName": "branch-12",
            "headRefOid": "head12",
            "baseRefName": "main",
            "labels": labels,
        }
    ]
    eligible, _waiting, _skipped = admit._collect_records("owner/name", prs, _NOW, nominated)
    return eligible[0]


def test_collect_records_marks_a_nominated_override_and_its_labels(monkeypatch) -> None:
    record = _collect_one(monkeypatch, labels=[{"name": "manual-delivery"}], nominated=[12])
    assert record["nominated_override"] is True
    assert record["override_labels"] == ["manual-delivery"]
    assert record["head_sha"] == "head12"
    assert record["detail"].startswith("nominated override of manual-delivery")


def test_collect_records_records_a_deferral_override_for_audit(monkeypatch) -> None:
    """A hold override with no label override still marks the record."""
    record = _collect_one(
        monkeypatch,
        labels=[],
        nominated=[12],
        deferral_override="the merge-queue-failed hold (failed head aaaaaaaaaaaa)",
    )
    assert record["nominated_override"] is True
    assert not record["override_labels"]
    assert record["override_deferrals"] == ["the merge-queue-failed hold (failed head aaaaaaaaaaaa)"]
    assert record["detail"].startswith("nominated override of the merge-queue-failed hold")
    assert record["head_sha"] == "head12"


def test_collect_records_does_not_mark_an_ordinary_admission(monkeypatch) -> None:
    record = _collect_one(monkeypatch, labels=[], nominated=None)
    assert "nominated_override" not in record
    assert record["head_sha"] == "head12"


def test_post_nominated_override_audit_comments_and_writes_the_run_note(monkeypatch, tmp_path: Path) -> None:
    """The override is auditable on the PR and in the run, never silent."""
    calls: list[list[str]] = []

    def _fake_run(argv, **_kwargs):
        calls.append(argv)
        return ""

    summary = tmp_path / "summary.md"
    monkeypatch.setattr(admit, "_run", _fake_run)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/name")
    monkeypatch.setenv("GITHUB_RUN_ID", "1234")
    admitted = [
        {"number": 12, "nominated_override": True, "override_labels": ["hotfix"]},
        {"number": 13},
    ]

    overridden = admit.post_nominated_override_audit("owner/name", admitted)

    assert overridden == [12]
    assert len(calls) == 1
    assert calls[0][:4] == ["gh", "pr", "comment", "12"]
    body = calls[0][calls[0].index("--body") + 1]
    assert admit.NOMINATED_OVERRIDE_MARKER in body
    assert "hotfix" in body
    assert "/actions/runs/1234" in body
    written = summary.read_text(encoding="utf-8")
    assert "nominated override" in written
    assert "#12" in written


def test_post_nominated_override_audit_names_a_deferral_override(monkeypatch) -> None:
    """FAR-3035: a hold override with no labels is still called out by name."""
    calls: list[list[str]] = []

    def _fake_run(argv, **_kwargs):
        calls.append(argv)
        return ""

    monkeypatch.setattr(admit, "_run", _fake_run)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    admitted = [
        {
            "number": 12,
            "nominated_override": True,
            "override_labels": [],
            "override_deferrals": ["the merge-queue-failed hold (failed head aaaaaaaaaaaa)"],
        }
    ]

    overridden = admit.post_nominated_override_audit("owner/name", admitted)

    assert overridden == [12]
    body = calls[0][calls[0].index("--body") + 1]
    assert admit.NOMINATED_OVERRIDE_MARKER in body
    assert "merge-queue-failed hold" in body
    assert "failed head aaaaaaaaaaaa" in body


def test_post_nominated_override_audit_is_silent_without_an_override(monkeypatch, tmp_path: Path) -> None:
    def _unexpected(_argv, **_kwargs):
        raise AssertionError("no comment must be posted when nothing was overridden")

    monkeypatch.setattr(admit, "_run", _unexpected)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    assert not admit.post_nominated_override_audit("owner/name", [{"number": 13}])
    assert not (tmp_path / "summary.md").exists()


def test_post_nominated_override_audit_never_fails_on_a_comment_error(monkeypatch, capsys) -> None:
    """A comment API blip is loud, but it must not fail admission."""

    def _boom(_argv, **_kwargs):
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_run", _boom)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    overridden = admit.post_nominated_override_audit("owner/name", [{"number": 12, "nominated_override": True, "override_labels": ["hotfix"]}])
    assert overridden == [12]
    assert "could not post the nominated-override audit comment" in capsys.readouterr().out
