"""Behavioural tests for the merge train's approval gate (FAR-2871).

2026-11-28: a force-push made the approval on the oldest open PR stale. The
collection step did not apply the merge step's guard, so with the then
``BATCH_LIMIT=1`` the PR took the only slot every pass and nothing merged for
over three hours.

The guard now lives in ``.github/scripts/merge_train_admit.py::approval_covers_head``,
which the train's ``admit`` step calls from ``evaluate``. It requires an APPROVED
review but does NOT clear that approval when a fix is pushed after it (the
owner's directive; a later CHANGES_REQUESTED is caught by the separate
``reviewDecision == "APPROVED"`` gate). These tests drive that function
directly: the module loads its sibling ``merge-queue-approve-guard.py`` by path,
so it is imported here the same way ``test_merge_train_admit.py`` imports it.
"""

from __future__ import annotations

import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

STALE_PR = 3648
FRESH_PR = 3650
HEAD = "a" * 40

APPROVED_AT = "2026-11-28T07:51:11Z"
BEFORE_APPROVAL = "2026-11-28T07:00:00Z"
AFTER_APPROVAL = "2026-11-28T09:11:43Z"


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


def _fake_run(monkeypatch, *, commit_date: str, reviews: str | None = None) -> None:
    """Serve the reviews/commits paginate reads ``approval_covers_head`` makes.

    ``commit_date`` is the head commit's committer date; ``reviews`` overrides the
    reviews payload (to model a PR with no APPROVED review).
    """
    review_payload = reviews if reviews is not None else json.dumps([{"state": "APPROVED", "submitted_at": APPROVED_AT, "commit_id": HEAD}])
    commit_payload = json.dumps([{"sha": HEAD, "parents": [{"sha": "p"}], "commit": {"committer": {"date": commit_date}}}])

    def fake_run(argv, **_kwargs):
        return review_payload if "/reviews?" in argv[-1] else commit_payload

    monkeypatch.setattr(admit, "_run", fake_run)


def test_a_fix_after_the_approval_still_covers_the_head(monkeypatch) -> None:
    """A fix committed after the approval does NOT clear it, so the PR is admitted."""
    _fake_run(monkeypatch, commit_date=AFTER_APPROVAL)

    covered, reason = admit.approval_covers_head("farnalabs/farna-control", STALE_PR)

    assert covered is True
    assert "approval" in reason.lower()


def test_a_fresh_approval_covers_the_head(monkeypatch) -> None:
    """A commit before the approval, with the approval pinned to it, is admitted."""
    _fake_run(monkeypatch, commit_date=BEFORE_APPROVAL)

    covered, reason = admit.approval_covers_head("farnalabs/farna-control", FRESH_PR)

    assert covered is True
    assert "approval" in reason.lower()


def test_an_unreadable_pr_fails_closed(monkeypatch) -> None:
    """A read failure must skip the PR, never admit it on an unverifiable approval."""

    def boom(*_args, **_kwargs):
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_run", boom)

    covered, reason = admit.approval_covers_head("farnalabs/farna-control", STALE_PR)

    assert covered is False
    assert "could not verify" in reason


def test_a_pr_without_an_approval_fails_closed(monkeypatch) -> None:
    """No APPROVED review is treated as not-approved, never as silently covered."""
    _fake_run(monkeypatch, commit_date=BEFORE_APPROVAL, reviews="[]")

    covered, reason = admit.approval_covers_head("farnalabs/farna-control", FRESH_PR)

    assert covered is False
    assert "APPROVED" in reason
