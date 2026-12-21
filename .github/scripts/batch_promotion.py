#!/usr/bin/env python3
"""Single protected batch promotion with final authority transfer (FAR-3472).

ADR 074 keeps the locked ``merge-queue`` workflow as the sole merger and makes
the validated batch the single unit that lands. This module owns the promotion
decision and the one merge call:

* **Authority transfer.** Before authorisation, every included source PR is
  re-checked (open, base ``main``, head unchanged at its pinned reviewed commit,
  approved by the repository's trusted approvers, release freeze open). Passing
  that check records an explicit authority transfer in the durable batch state
  bound to the combined batch head and the pinned source revisions. After the
  transfer, later source-branch changes cannot alter or veto the batch; they are
  audited against the transfer timeline and recorded as late events with
  explicit alerts.
* **Authorisation.** Promotion requires a fresh independent approval binding the
  exact combined batch head (the reviewer identity differs from every source PR
  author, the repair-commit authors and the batch PR author), the required
  checks (``merge-gate/verified`` posted on that exact head and
  ``Prove the fix marker`` passing), strict up-to-date ``main`` (``main`` equals
  the recorded batch base), a verified batch PR/branch at the recorded head and
  an acceptable mergeability state. Because the batch PR is opened with
  GITHUB_TOKEN (no ``pull_request`` workflow events), the merge train's build
  job explicitly dispatches the real producers for those gates: prove-the-fix
  against the batch branch/head (the batch body carries ``Proves:`` references
  derived by ``batch_pr.py`` from the reserved source PRs) and the independent
  review pipeline via repository_dispatch type ``batch-review``. Promotion waits
  (bounded) for the Prove the fix marker check on the batch head and fails
  closed when either producer has not produced a passing result.
* **One merge call.** The batch PR is landed with a single protected squash
  merge carrying the expected batch-head SHA precondition
  (``--match-head-commit``) so a branch push between the check and the merge is
  refused. No administrator bypass flag is used anywhere. Unknown, malformed,
  uncertain or conflicting state fails closed and never merges.

* **Post-landing source closure.** ``close_landed_source_prs`` closes the exact
  landed source PRs and deletes their merged branches from the durable manifest
  (the batch PR carries no closing keywords; a source with newer commits stays
  open and its branch is preserved; a partial landing closes only its landed
  sources; stacked-PR base branches are kept). Idempotent; the future delivery
  record reconciliation extends this closure instead of replacing it.

The module is standard-library only and loads the sibling ``batch_state`` and
``merge-queue-approve-guard`` modules directly, so its pure decision helpers are
unit-testable without GitHub or a network.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BRANCH_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

MERGE_GATE_CONTEXT = "merge-gate/verified"
PROVE_FIX_CHECK_NAME = "Prove the fix marker"
REQUIRED_CHECKS: tuple[str, ...] = (MERGE_GATE_CONTEXT, PROVE_FIX_CHECK_NAME)
TRUSTED_SOURCE_APPROVERS = frozenset({"farnalabs", "farna-reviewbot"})
DECISIVE_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
PASSING_CHECK_STATES = frozenset({"success"})

MERGE_ATTEMPTS = 5
MERGE_RETRY_SLEEP_SECONDS = 5
# GitHub briefly reports UNKNOWN or MERGEABLE/BLOCKED after validation,
# approval and the merge-gate status post while it recomputes mergeability.
# Re-read that transient state for a bounded window, never indefinitely.
MERGEABILITY_POLL_ATTEMPTS = 8
MERGEABILITY_POLL_SLEEP_SECONDS = 5
MERGEABILITY_POLL_MAX_SECONDS = 40.0
PROVE_CHECK_WAIT_ATTEMPTS = 30
PROVE_CHECK_WAIT_SLEEP_SECONDS = 10
CHECK_PENDING_STATES = frozenset({"", "pending", "queued", "in_progress", "waiting", "requested", "expected"})
ACCEPTABLE_MERGE_STATES = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE"})
CONFLICTING_MERGE_STATES = frozenset({"DIRTY"})
TRANSIENT_MERGE_REFUSAL_RE = re.compile(r"base branch policy prohibits the merge|not mergeable", re.IGNORECASE)
SOURCE_NUMBER_FIELD = "source.number"
BATCH_HEAD_FIELD = "batch.batch_head"


class BatchPromotionError(Exception):
    """A batch promotion operation could not be completed safely (fail closed)."""


class PromotionBlockedError(BatchPromotionError):
    """A promotion precondition is not met; the batch must not merge."""


def _load_sibling(script_name: str, module_name: str) -> Any:
    path = Path(__file__).with_name(script_name)
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    if spec is None or spec.loader is None:
        raise BatchPromotionError(f"cannot load sibling module {script_name} from {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


batch_state = _load_sibling("batch_state.py", "batch_state_for_promotion")
approve_guard = _load_sibling("merge-queue-approve-guard.py", "merge_queue_approve_guard_for_promotion")
repair_review = _load_sibling("batch_repair_review.py", "batch_repair_review_for_promotion")


# ---------------------------------------------------------------------------
# Small process / validation helpers
# ---------------------------------------------------------------------------


def _run(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            env=None if env is None else dict(env),
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BatchPromotionError(f"could not run {argv[0]}: {exc}") from exc


def _run_text(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    proc = _run(argv, cwd=cwd, env=env)
    if proc.returncode != 0:
        lines = [line for line in ((proc.stderr or proc.stdout or "").splitlines()) if line.strip()]
        detail = lines[-1].strip() if lines else ""
        raise BatchPromotionError(f"{' '.join(str(part) for part in argv[:3])} exited {proc.returncode}: {detail[:500]}")
    return proc.stdout


def _gh(*args: str, env_extra: Mapping[str, str] | None = None) -> str:
    env: dict[str, str] | None = None
    if env_extra:
        env = dict(os.environ)
        env.update(env_extra)
    return _run_text(["gh", *args], env=env)


def _git(repo_root: str | Path, *args: str) -> str:
    return _run_text(["git", *args], cwd=repo_root)


def validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or not REPO_SLUG_RE.match(repo):
        raise BatchPromotionError(f"invalid repo {repo!r}: expected 'owner/name'")
    return repo


def _validate_remote(remote: object) -> str:
    if not isinstance(remote, str) or not REMOTE_RE.match(remote) or remote.startswith("-"):
        raise BatchPromotionError(f"invalid git remote name {remote!r}")
    return remote


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise BatchPromotionError(f"{field} must be a lowercase hex commit SHA")
    return value


def _validate_pr_number(value: object, field: str = "number") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 2_147_483_647:
        raise BatchPromotionError(f"{field} must be a positive 32-bit integer PR number")
    return value


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalised = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalised)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _monotonic() -> float:
    return time.monotonic()


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


# ---------------------------------------------------------------------------
# Pure decision helpers
# ---------------------------------------------------------------------------


def _normalise_review_item(index: int, item: object, field: str) -> dict[str, str]:
    if not isinstance(item, Mapping):
        raise BatchPromotionError(f"{field}[{index}] must be an object")
    reviewer = item.get("reviewer")
    state = item.get("state")
    commit_id = item.get("commit_id", "")
    submitted_at = item.get("submitted_at")
    if not isinstance(reviewer, str) or not reviewer:
        raise BatchPromotionError(f"{field}[{index}].reviewer must be a non-empty string")
    if not isinstance(state, str) or not state:
        raise BatchPromotionError(f"{field}[{index}].state must be a non-empty string")
    if commit_id is None:
        commit_id = ""
    if not isinstance(commit_id, str):
        raise BatchPromotionError(f"{field}[{index}].commit_id must be a string")
    if not isinstance(submitted_at, str) or _parse_iso(submitted_at) is None:
        raise BatchPromotionError(f"{field}[{index}].submitted_at must be an ISO-8601 timestamp with timezone")
    return {
        "reviewer": reviewer,
        "state": state.upper(),
        "commit_id": commit_id,
        "submitted_at": submitted_at,
    }


def _normalise_reviews(reviews: object, field: str = "reviews") -> list[dict[str, str]]:
    if not isinstance(reviews, list):
        raise BatchPromotionError(f"{field} must be a list")
    return [_normalise_review_item(index, item, field) for index, item in enumerate(reviews)]


def _review_timeline(reviews: object) -> dict[str, dict[str, str]]:
    """Latest decisive review per reviewer (case-insensitive login key)."""
    timeline: dict[str, dict[str, str]] = {}
    for review in _normalise_reviews(reviews):
        if review["state"] not in DECISIVE_REVIEW_STATES:
            continue
        key = review["reviewer"].lower()
        existing = timeline.get(key)
        if existing is None:
            timeline[key] = review
            continue
        existing_at = _parse_iso(existing["submitted_at"])
        incoming_at = _parse_iso(review["submitted_at"])
        if existing_at is not None and incoming_at is not None and incoming_at >= existing_at:
            timeline[key] = review
    return timeline


def approved_reviewers(reviews: object) -> set[str]:
    """Reviewer logins whose latest decisive review is APPROVED."""
    timeline = _review_timeline(reviews)
    return {entry["reviewer"] for entry in timeline.values() if entry["state"] == "APPROVED"}


def _trusted_approver_problems(number: int, reviews: object) -> list[str]:
    try:
        approvers = approved_reviewers(reviews)
    except BatchPromotionError as exc:
        return [f"PR #{number}: {exc}"]
    if not ({name.lower() for name in approvers} & TRUSTED_SOURCE_APPROVERS):
        return [f"PR #{number} has no APPROVED review from a trusted repository approver"]
    return []


def _source_observation_problems(number: int, pinned: str, observed: object) -> list[str]:
    if not isinstance(observed, Mapping):
        return [f"PR #{number}: no observation is available (fail closed)"]
    problems: list[str] = []
    if observed.get("number") != number:
        problems.append(f"PR #{number}: observation number does not match")
    state = observed.get("state")
    if state != "open":
        problems.append(f"PR #{number} is {state!r}, not open")
    if observed.get("base_ref") != "main":
        problems.append(f"PR #{number} base is {observed.get('base_ref')!r}, not 'main'")
    head = observed.get("head_sha")
    if not isinstance(head, str) or head != pinned:
        problems.append(f"PR #{number} head is {head!r}, not the pinned reviewed commit {pinned}")
    review_decision = observed.get("review_decision")
    if review_decision != "APPROVED":
        problems.append(f"PR #{number} reviewDecision is {review_decision!r}, not APPROVED")
    author = observed.get("author_login")
    if not isinstance(author, str) or not author:
        problems.append(f"PR #{number} author is unknown")
    problems.extend(_trusted_approver_problems(number, observed.get("reviews")))
    return problems


def source_eligibility_problems(
    batch: Mapping[str, Any],
    observed_sources: object,
    *,
    freeze_verdict: object,
) -> list[str]:
    """Return why any reserved source PR is no longer eligible, or [] when all pass.

    Checks every source for: open state, base ``main``, head unchanged at the
    pinned reviewed commit, APPROVED review decision with an APPROVED review
    from a trusted repository approver, and an open release freeze.
    """
    problems: list[str] = []
    if freeze_verdict != "open":
        problems.append(f"release freeze verdict is {freeze_verdict!r}, not 'open'")
    if not isinstance(observed_sources, Mapping):
        raise BatchPromotionError("observed source PR data must be a mapping keyed by PR number")
    sources = batch.get("sources")
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes)):
        raise BatchPromotionError("batch sources are malformed")
    for source in sources:
        if not isinstance(source, Mapping):
            raise BatchPromotionError("batch source entry is malformed")
    # A source the build excluded (released, outside the composition) is not
    # part of the validated batch and must stay open/untouched: only the
    # included sources are re-checked for eligibility.
    included = batch_state.included_sources(batch)
    if not included:
        problems.append("batch has no included source PRs to re-check (fail closed)")
    for source in included:
        number = _validate_pr_number(source.get("number"), SOURCE_NUMBER_FIELD)
        pinned = _validate_sha(source.get("head_sha"), f"source #{number}.head_sha")
        problems.extend(_source_observation_problems(number, pinned, observed_sources.get(number)))
    return problems


def _approval_candidates(
    timeline: Mapping[str, dict[str, str]],
    head: str,
    forbidden: set[str],
) -> tuple[list[dict[str, str]], list[str]]:
    candidates: list[dict[str, str]] = []
    ignored_reasons: list[str] = []
    for key, entry in timeline.items():
        if entry["state"] != "APPROVED":
            continue
        if entry["commit_id"] != head:
            ignored_reasons.append(f"approval by {entry['reviewer']} binds commit {entry['commit_id'] or 'unknown'}, not the combined batch head {head}")
            continue
        if key in forbidden:
            ignored_reasons.append(f"approver {entry['reviewer']} is not independent of the source, repair or batch authors")
            continue
        candidates.append(entry)
    return candidates, ignored_reasons


def _failed_independent_approval(
    timeline: Mapping[str, Mapping[str, str]],
    head: str,
    ignored_reasons: Sequence[str],
    problems: list[str],
) -> dict[str, Any]:
    if not any(entry["state"] == "APPROVED" for entry in timeline.values()):
        problems.append("no APPROVED review exists on the batch PR")
    elif not any(entry["state"] == "APPROVED" and entry["commit_id"] == head for entry in timeline.values()):
        problems.append("no fresh APPROVED review binds the exact combined batch head")
    problems.extend(ignored_reasons)
    return {"ok": False, "approver": None, "submitted_at": None, "problems": _dedupe(problems)}


def evaluate_independent_approval(
    *,
    batch_head: str,
    reviews: object,
    review_decision: object,
    batch_author: object,
    source_authors: Sequence[object],
    repair_authors: Sequence[object],
) -> dict[str, Any]:
    """Evaluate a fresh independent approval binding the exact combined batch head.

    The approval must be an APPROVED review whose ``commit_id`` is the exact
    combined batch head, not superseded by a later decisive review from the same
    reviewer, from a login that is none of the source PR authors, repair-commit
    authors or the batch PR author. ``review_decision`` must be ``APPROVED``.
    """
    head = _validate_sha(batch_head, "batch_head")
    problems: list[str] = []
    if review_decision != "APPROVED":
        problems.append(f"batch PR reviewDecision is {review_decision!r}, not APPROVED")
    if not isinstance(batch_author, str) or not batch_author:
        raise BatchPromotionError("batch PR author is unknown")
    source_list = [str(value) for value in source_authors if isinstance(value, str) and value]
    if not source_list:
        problems.append("source PR authors are unknown; cannot establish reviewer independence")
    repair_list = [str(value) for value in repair_authors if isinstance(value, str) and value]
    forbidden = {batch_author.lower(), *(value.lower() for value in source_list), *(value.lower() for value in repair_list)}
    timeline = _review_timeline(reviews)
    candidates, ignored_reasons = _approval_candidates(timeline, head, forbidden)
    if review_decision != "APPROVED":
        problems.extend(ignored_reasons)
    if not candidates:
        return _failed_independent_approval(timeline, head, ignored_reasons, problems)
    candidates.sort(key=lambda entry: str(entry["submitted_at"]))
    best = candidates[-1]
    return {
        "ok": not problems,
        "approver": best["reviewer"],
        "submitted_at": best["submitted_at"],
        "problems": _dedupe(problems),
    }


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def required_check_problems(
    checks: object,
    *,
    required: Sequence[str] = REQUIRED_CHECKS,
) -> list[str]:
    """Return why required checks are missing or not successful."""
    if not isinstance(checks, Mapping):
        raise BatchPromotionError("check states must be a mapping of check name to state")
    problems: list[str] = []
    for name in required:
        raw = checks.get(name)
        state = "" if raw is None else str(raw).strip().lower()
        if not state:
            problems.append(f"required check {name!r} is missing")
        elif state not in PASSING_CHECK_STATES:
            problems.append(f"required check {name!r} is {state!r}, not success")
    return problems


def pre_gate_check_problems(checks: object) -> list[str]:
    """Checks required before the queue posts its own ``merge-gate/verified``.

    ``Prove the fix marker`` must already be successful, and any pre-existing
    ``merge-gate/verified`` status must not be a failure/pending value.
    """
    if not isinstance(checks, Mapping):
        raise BatchPromotionError("check states must be a mapping of check name to state")
    problems: list[str] = []
    prove_raw = checks.get(PROVE_FIX_CHECK_NAME)
    prove_state = "" if prove_raw is None else str(prove_raw).strip().lower()
    if not prove_state:
        problems.append(f"required check {PROVE_FIX_CHECK_NAME!r} is missing")
    elif prove_state not in PASSING_CHECK_STATES:
        problems.append(f"required check {PROVE_FIX_CHECK_NAME!r} is {prove_state!r}, not success")
    gate_raw = checks.get(MERGE_GATE_CONTEXT)
    if gate_raw is not None:
        gate_state = str(gate_raw).strip().lower()
        if gate_state not in PASSING_CHECK_STATES:
            problems.append(f"existing required check {MERGE_GATE_CONTEXT!r} is {gate_state!r}, not success")
    return problems


def validate_up_to_date_main(*, base_sha: str, current_main_sha: str) -> list[str]:
    """Strict up-to-date main: the validated batch base must still be main's head."""
    base = _validate_sha(base_sha, "base_sha")
    current = _validate_sha(current_main_sha, "current_main_sha")
    if base != current:
        return [f"main moved: batch base is {base}, current main is {current}"]
    return []


def build_merge_command(*, repo: str, pr_number: int, batch_head: str) -> list[str]:
    """The single protected squash-merge command, bound to the expected batch head."""
    repo = validate_repo(repo)
    number = _validate_pr_number(pr_number)
    head = _validate_sha(batch_head, "batch_head")
    return ["pr", "merge", "--squash", "--match-head-commit", head, "--repo", repo, str(number)]


def _mergeability_acceptable(observation: Mapping[str, str]) -> bool:
    return observation.get("mergeable") == "MERGEABLE" and observation.get("merge_state_status") in ACCEPTABLE_MERGE_STATES


def _mergeability_conflicting(observation: Mapping[str, str]) -> bool:
    return observation.get("mergeable") == "CONFLICTING" or observation.get("merge_state_status") in CONFLICTING_MERGE_STATES


def _mergeability_transient(observation: Mapping[str, str]) -> bool:
    """Transient mergeability worth re-reading: UNKNOWN, or MERGEABLE with a non-acceptable state (BLOCKED/UNKNOWN/...)."""
    return not _mergeability_acceptable(observation) and not _mergeability_conflicting(observation)


def _parse_transfer_window(authority_transfer: Mapping[str, Any], observed_at: str) -> tuple[datetime, list[Any]]:
    if not isinstance(authority_transfer, Mapping):
        raise BatchPromotionError("authority transfer record is malformed")
    _validate_sha(authority_transfer.get("batch_head"), "authority_transfer.batch_head")
    transferred_at_raw = authority_transfer.get("transferred_at")
    transferred_at = _parse_iso(transferred_at_raw)
    if transferred_at is None:
        raise BatchPromotionError("authority transfer timestamp is malformed")
    if _parse_iso(observed_at) is None:
        raise BatchPromotionError("observation timestamp is malformed")
    snapshots = authority_transfer.get("sources")
    if not isinstance(snapshots, list) or not snapshots:
        raise BatchPromotionError("authority transfer sources are malformed")
    return transferred_at, snapshots


def _source_head_late_events(number: int, pinned: str, observed: Mapping[str, Any], observed_at: str) -> list[dict[str, str]]:
    head = observed.get("head_sha")
    if not isinstance(head, str) or not SHA_RE.match(head):
        raise BatchPromotionError(f"source PR #{number} observation head_sha is missing or malformed")
    if head == pinned:
        return []
    return [
        {
            "kind": "source_change",
            "source": f"PR #{number}",
            "detail": f"source head changed from {pinned} to {head} after authority transfer",
            "observed_at": observed_at,
        }
    ]


def _source_review_late_events(number: int, observed: Mapping[str, Any], transferred_at: datetime) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    reviews = _normalise_reviews(observed.get("reviews"), f"source PR #{number} reviews")
    for review in reviews:
        submitted_at = _parse_iso(review["submitted_at"])
        if submitted_at is None:
            raise BatchPromotionError(f"source PR #{number} review timestamp is malformed")
        if submitted_at > transferred_at:
            events.append(
                {
                    "kind": "review",
                    "source": f"PR #{number}",
                    "detail": f"{review['state']} review by {review['reviewer']} at {review['submitted_at']}",
                    "observed_at": review["submitted_at"],
                }
            )
    return events


def _source_state_late_events(
    number: int,
    observed: Mapping[str, Any],
    transferred_at: datetime,
    observed_at: str,
) -> list[dict[str, str]]:
    state = observed.get("state")
    if not isinstance(state, str) or not state:
        raise BatchPromotionError(f"source PR #{number} observation state is missing")
    if state == "open":
        return []
    closed_at = observed.get("closed_at")
    closed_ts = _parse_iso(closed_at)
    if closed_ts is not None and closed_ts > transferred_at:
        return [
            {
                "kind": "closure",
                "source": f"PR #{number}",
                "detail": f"source PR became {state} at {closed_at} after authority transfer",
                "observed_at": str(closed_at),
            }
        ]
    if closed_ts is not None:
        raise BatchPromotionError(f"source PR #{number} was {state} at {closed_at}, before or at the authority transfer; inconsistent state")
    return [
        {
            "kind": "closure",
            "source": f"PR #{number}",
            "detail": f"source PR is {state} after authority transfer (closure timestamp unknown)",
            "observed_at": observed_at,
        }
    ]


def _source_snapshot_late_events(
    snapshot: object,
    observed_sources: Mapping[int, Mapping[str, Any]],
    transferred_at: datetime,
    observed_at: str,
) -> list[dict[str, str]]:
    if not isinstance(snapshot, Mapping):
        raise BatchPromotionError("authority transfer source snapshot is malformed")
    number = _validate_pr_number(snapshot.get("number"), "authority_transfer source.number")
    pinned = _validate_sha(snapshot.get("head_sha"), f"authority_transfer source #{number}.head_sha")
    observed = observed_sources.get(number)
    if not isinstance(observed, Mapping):
        raise BatchPromotionError(f"source PR #{number} observation is missing or malformed")
    events = _source_head_late_events(number, pinned, observed, observed_at)
    events.extend(_source_review_late_events(number, observed, transferred_at))
    events.extend(_source_state_late_events(number, observed, transferred_at, observed_at))
    return events


def _freeze_late_events(
    freeze_observation: Mapping[str, Any],
    transferred_at: datetime,
    observed_at: str,
) -> list[dict[str, str]]:
    verdict = freeze_observation.get("verdict")
    if not isinstance(verdict, str) or not verdict:
        raise BatchPromotionError("release freeze observation verdict is missing")
    if verdict == "open":
        return []
    marker_at = freeze_observation.get("marker_at")
    marker_ts = _parse_iso(marker_at)
    marker_sha = freeze_observation.get("marker_sha") or "unknown"
    if marker_ts is not None and marker_ts > transferred_at:
        return [
            {
                "kind": "freeze",
                "source": "release-freeze",
                "detail": f"release freeze active from marker {marker_sha} at {marker_at}",
                "observed_at": str(marker_at),
            }
        ]
    return [
        {
            "kind": "freeze",
            "source": "release-freeze",
            "detail": f"release freeze is {verdict} after authority transfer",
            "observed_at": observed_at,
        }
    ]


def audit_late_events(
    *,
    authority_transfer: Mapping[str, Any],
    observed_sources: Mapping[int, Mapping[str, Any]],
    freeze_observation: Mapping[str, Any],
    observed_at: str,
) -> list[dict[str, str]]:
    """Audit review, closure, freeze and source-head timelines after transfer.

    Events after the recorded ``transferred_at`` timestamp are returned as
    durable late-event records (sorted and de-duplicated). They never alter the
    authority transfer or the batch head; callers record them and alert.
    """
    transferred_at, snapshots = _parse_transfer_window(authority_transfer, observed_at)
    events: list[dict[str, str]] = []
    for snapshot in snapshots:
        events.extend(_source_snapshot_late_events(snapshot, observed_sources, transferred_at, observed_at))
    events.extend(_freeze_late_events(freeze_observation, transferred_at, observed_at))
    unique: dict[tuple[str, str, str, str], dict[str, str]] = {}
    for event in events:
        unique[(event["kind"], event["source"], event["detail"], event["observed_at"])] = event
    return [unique[key] for key in sorted(unique)]


def format_late_event_alert(event: Mapping[str, str]) -> str:
    return f"late {event['kind']} event after authority transfer: {event['source']}: {event['detail']} (observed_at={event['observed_at']})"


# ---------------------------------------------------------------------------
# GitHub / git observations
# ---------------------------------------------------------------------------


def _parse_json_stream(text: str) -> list[Any]:
    try:
        return cast(list[Any], approve_guard.parse_concatenated(text))
    except Exception as exc:
        raise BatchPromotionError(f"could not parse GitHub API JSON response: {exc}") from exc


def _parse_json_object(text: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BatchPromotionError(f"could not parse {label} JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchPromotionError(f"{label} response is not an object")
    return data


def _string_field(obj: Mapping[str, Any], key: str, field: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise BatchPromotionError(f"{field} is missing or not a string")
    return value


def get_pull(repo: str, number: int) -> dict[str, Any]:
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    data = _parse_json_object(_gh("api", f"repos/{repo}/pulls/{number}"), f"pull request #{number}")
    returned_number = data.get("number")
    if not isinstance(returned_number, int) or isinstance(returned_number, bool) or returned_number != number:
        raise BatchPromotionError(f"pull request response number {returned_number!r} does not match #{number}")
    head = data.get("head")
    base = data.get("base")
    user = data.get("user")
    if not isinstance(head, dict) or not isinstance(base, dict) or not isinstance(user, dict):
        raise BatchPromotionError(f"pull request #{number} response is missing head/base/user")
    closed_at_raw = data.get("closed_at")
    closed_at = closed_at_raw if isinstance(closed_at_raw, str) and closed_at_raw else None
    return {
        "number": number,
        "state": _string_field(data, "state", f"pull #{number}.state"),
        "author_login": _string_field(user, "login", f"pull #{number}.user.login"),
        "head_ref": _string_field(head, "ref", f"pull #{number}.head.ref"),
        "head_sha": _validate_sha(head.get("sha"), f"pull #{number}.head.sha"),
        "base_ref": _string_field(base, "ref", f"pull #{number}.base.ref"),
        "closed_at": closed_at,
    }


def _api_review_record(number: int, index: int, item: object) -> dict[str, str]:
    if not isinstance(item, Mapping):
        raise BatchPromotionError(f"pull request #{number} reviews[{index}] is not an object")
    user = item.get("user")
    login = user.get("login") if isinstance(user, Mapping) else None
    state = item.get("state")
    commit_id = item.get("commit_id")
    submitted_at = item.get("submitted_at")
    if not isinstance(login, str) or not login:
        raise BatchPromotionError(f"pull request #{number} reviews[{index}] is missing a reviewer login")
    if not isinstance(state, str) or not state:
        raise BatchPromotionError(f"pull request #{number} reviews[{index}] is missing a state")
    if commit_id is None:
        commit_id = ""
    if not isinstance(commit_id, str):
        raise BatchPromotionError(f"pull request #{number} reviews[{index}] commit_id is malformed")
    if not isinstance(submitted_at, str) or _parse_iso(submitted_at) is None:
        raise BatchPromotionError(f"pull request #{number} reviews[{index}] submitted_at is malformed")
    return {"reviewer": login, "state": state.upper(), "commit_id": commit_id, "submitted_at": submitted_at}


def get_reviews(repo: str, number: int) -> list[dict[str, str]]:
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    raw = _gh("api", "--paginate", f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    items = _parse_json_stream(raw)
    return [_api_review_record(number, index, item) for index, item in enumerate(items)]


def get_review_decision(repo: str, number: int) -> str:
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    data = _parse_json_object(_gh("pr", "view", str(number), "--repo", repo, "--json", "reviewDecision"), f"pull request #{number} reviewDecision")
    value = data.get("reviewDecision")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BatchPromotionError(f"pull request #{number} reviewDecision is malformed")
    return value


def get_mergeability(repo: str, number: int) -> dict[str, str]:
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    data = _parse_json_object(
        _gh("pr", "view", str(number), "--repo", repo, "--json", "mergeable,mergeStateStatus"),
        f"pull request #{number} mergeability",
    )
    mergeable = data.get("mergeable")
    state = data.get("mergeStateStatus")
    if not isinstance(mergeable, str) or not isinstance(state, str):
        raise BatchPromotionError(f"pull request #{number} mergeability response is malformed")
    return {"mergeable": mergeable.upper(), "merge_state_status": state.upper()}


def observe_source_pr(repo: str, number: int) -> dict[str, Any]:
    pull = get_pull(repo, number)
    return {
        "number": number,
        "state": pull["state"],
        "base_ref": pull["base_ref"],
        "head_sha": pull["head_sha"],
        "author_login": pull["author_login"],
        "review_decision": get_review_decision(repo, number),
        "reviews": get_reviews(repo, number),
        "closed_at": pull["closed_at"],
    }


def observe_release_freeze(repo: str) -> dict[str, Any]:
    repo = validate_repo(repo)
    script = Path(__file__).with_name("release-freeze-check.py")
    env = dict(os.environ)
    env["GITHUB_REPOSITORY"] = repo
    proc = _run([sys.executable, str(script)], env=env)
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    verdict = lines[0].split("|", 1)[0].strip() if lines else "fail-closed"
    if verdict not in {"open", "frozen"}:
        verdict = "fail-closed"
    observation: dict[str, Any] = {"verdict": verdict, "marker_sha": None, "marker_at": None}
    if verdict == "frozen":
        try:
            raw = _gh("api", f"repos/{repo}/branches/release-freeze", "--jq", "[.commit.sha, .commit.commit.committer.date] | @tsv")
            parts = raw.strip().split("\t")
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                observation["marker_sha"] = parts[0].strip()
                observation["marker_at"] = parts[1].strip()
        except BatchPromotionError:
            observation["marker_detail_error"] = "release-freeze marker timeline unavailable"
    return observation


def _status_context_states(repo: str, sha: str) -> dict[str, str]:
    states: dict[str, str] = {}
    status_raw = _gh("api", f"repos/{repo}/commits/{sha}/status?per_page=100")
    status_data = _parse_json_object(status_raw, f"commit {sha} status")
    status_entries = status_data.get("statuses")
    if not isinstance(status_entries, list):
        raise BatchPromotionError(f"commit {sha} status response has no statuses list")
    ordered = [entry for entry in status_entries if isinstance(entry, Mapping)]
    if len(ordered) != len(status_entries):
        raise BatchPromotionError(f"commit {sha} status response contains a malformed entry")
    ordered.sort(key=lambda entry: str(entry.get("created_at") or ""))
    for entry in ordered:
        context = entry.get("context")
        state = entry.get("state")
        if not isinstance(context, str) or not context or not isinstance(state, str) or not state:
            raise BatchPromotionError(f"commit {sha} status entry is malformed")
        states[context] = state.lower()
    return states


def _flatten_check_run_pages(documents: Sequence[Any]) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for document in documents:
        if isinstance(document, dict):
            page_runs = document.get("check_runs")
            if isinstance(page_runs, list):
                runs.extend(entry for entry in page_runs if isinstance(entry, dict))
        elif isinstance(document, list):
            runs.extend(entry for entry in document if isinstance(entry, dict))
    return runs


def _check_run_sort_key(run: Mapping[str, Any]) -> tuple[str, int]:
    run_id = run.get("id")
    identifier = run_id if isinstance(run_id, int) else 0
    return (str(run.get("started_at") or ""), identifier)


def _valid_check_runs(sha: str, runs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    valid_runs: list[dict[str, Any]] = []
    for run in runs:
        head_sha = run.get("head_sha")
        if isinstance(head_sha, str) and head_sha and head_sha != sha:
            continue
        valid_runs.append(run)
    valid_runs.sort(key=_check_run_sort_key)
    return valid_runs


def _normalised_check_state(run: Mapping[str, Any]) -> str:
    status = str(run.get("status") or "").upper()
    conclusion = str(run.get("conclusion") or "").lower()
    if status == "COMPLETED" and conclusion:
        return conclusion
    return "pending" if status != "COMPLETED" else "unknown"


def _apply_check_runs(sha: str, valid_runs: Sequence[dict[str, Any]], states: dict[str, str]) -> None:
    for run in valid_runs:
        name = run.get("name")
        if not isinstance(name, str) or not name:
            raise BatchPromotionError(f"commit {sha} check run is missing a name")
        states[name] = _normalised_check_state(run)


def read_required_check_states(repo: str, sha: str) -> dict[str, str]:
    """Read status contexts and check runs on the exact commit, normalised by name."""
    repo = validate_repo(repo)
    sha = _validate_sha(sha, "check commit sha")
    states = _status_context_states(repo, sha)
    check_raw = _gh("api", "--paginate", f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
    documents = _parse_json_stream(check_raw)
    runs = _valid_check_runs(sha, _flatten_check_run_pages(documents))
    _apply_check_runs(sha, runs, states)
    return states


def _remote_branch_head(repo_root: str | Path, remote: str, branch_ref: str) -> str | None:
    root = Path(repo_root).resolve()
    output = _git(root, "ls-remote", "--heads", remote, f"refs/heads/{branch_ref}")
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    if len(lines) != 1:
        raise BatchPromotionError(f"git ls-remote returned multiple refs for batch branch {branch_ref!r}")
    parts = lines[0].split()
    if len(parts) < 2 or parts[1] != f"refs/heads/{branch_ref}":
        raise BatchPromotionError(f"git ls-remote returned a malformed line for batch branch {branch_ref!r}")
    return _validate_sha(parts[0], "remote batch branch head")


def _current_main_sha(repo_root: str | Path, remote: str = "origin") -> str:
    root = Path(repo_root).resolve()
    _git(root, "fetch", "--no-tags", remote, "main")
    return _validate_sha(_git(root, "rev-parse", f"{remote}/main").strip(), "current main SHA")


def _batch_changes_workflows(repo: str, pr_number: int) -> bool:
    raw = _gh("api", "--paginate", f"repos/{repo}/pulls/{pr_number}/files?per_page=100")
    items = _parse_json_stream(raw)
    if not items:
        raise BatchPromotionError(f"batch PR #{pr_number} reported no changed files; refusing to guess its workflow scope")
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise BatchPromotionError(f"batch PR #{pr_number} files[{index}] is malformed")
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            raise BatchPromotionError(f"batch PR #{pr_number} files[{index}] has no filename")
        if filename.startswith(".github/workflows/"):
            return True
    return False


def _actor_logins(data: Mapping[str, Any]) -> list[str]:
    logins: list[str] = []
    for key in ("author", "committer"):
        actor = data.get(key)
        if isinstance(actor, Mapping):
            login = actor.get("login")
            if isinstance(login, str) and login:
                logins.append(login)
    return logins


def _person_identities(person: object) -> list[str]:
    if not isinstance(person, Mapping):
        return []
    identities: list[str] = []
    for field in ("name", "email"):
        value = person.get(field)
        if isinstance(value, str) and value:
            identities.append(value)
    return identities


def _commit_person_identities(data: Mapping[str, Any]) -> list[str]:
    commit = data.get("commit")
    if not isinstance(commit, Mapping):
        return []
    identities: list[str] = []
    for role in ("author", "committer"):
        identities.extend(_person_identities(commit.get(role)))
    return identities


def _repair_commit_authors(repo: str, commit_sha: str) -> list[str]:
    sha = _validate_sha(commit_sha, "repair_commit")
    data = _parse_json_object(_gh("api", f"repos/{repo}/commits/{sha}"), f"repair commit {sha}")
    identities = _actor_logins(data) + _commit_person_identities(data)
    if not identities:
        raise BatchPromotionError(f"could not determine any author identity for repair commit {sha}; reviewer independence cannot be verified")
    return _dedupe(identities)


def _verify_batch_pr(
    *,
    manifest: Mapping[str, Any],
    batch: Mapping[str, Any],
    repo: str,
    repo_root: str | Path,
    remote: str,
) -> dict[str, Any]:
    batch_id = _string_field(batch, "batch_id", "batch.batch_id")
    batch_head = batch.get("batch_head")
    if batch_head is None:
        raise PromotionBlockedError(f"batch {batch_id!r} has no recorded combined batch head")
    batch_head = _validate_sha(batch_head, BATCH_HEAD_FIELD)
    artefacts = [artefact for artefact in manifest.get("artefacts", {}).values() if isinstance(artefact, Mapping) and artefact.get("batch_id") == batch_id and artefact.get("status") == batch_state.ARTEFACT_ACTIVE]
    if len(artefacts) != 1:
        raise PromotionBlockedError(f"batch {batch_id!r} has {len(artefacts)} active batch artefacts; exactly one reserved batch PR is required")
    artefact = artefacts[0]
    pr_number = _validate_pr_number(artefact.get("number"), "batch artefact PR number")
    recorded_head = artefact.get("head_sha")
    if recorded_head != batch_head:
        raise PromotionBlockedError(f"batch artefact PR #{pr_number} records head {recorded_head!r}, not the combined batch head {batch_head}")
    pull = get_pull(repo, pr_number)
    problem = batch_state.batch_artefact_problem(
        manifest,
        number=pr_number,
        head_sha=batch_head,
        head_ref=pull["head_ref"],
        author_login=pull["author_login"],
        base_ref=pull["base_ref"],
    )
    if problem is not None:
        raise PromotionBlockedError(f"batch PR #{pr_number} failed verification: {problem}")
    expected_branch = batch_state.batch_branch_name(batch_id)
    if pull["head_ref"] != expected_branch:
        raise PromotionBlockedError(f"batch PR #{pr_number} head ref {pull['head_ref']!r} does not match batch branch {expected_branch!r}")
    if pull["state"] != "open":
        raise PromotionBlockedError(f"batch PR #{pr_number} is in state {pull['state']!r}, not open")
    if pull["head_sha"] != batch_head:
        raise PromotionBlockedError(f"outdated batch head: batch PR #{pr_number} head is {pull['head_sha']}, recorded combined batch head is {batch_head}")
    remote_head = _remote_branch_head(repo_root, remote, expected_branch)
    if remote_head is None:
        raise PromotionBlockedError(f"batch branch {expected_branch!r} does not exist on remote {remote!r}")
    if remote_head != batch_head:
        raise PromotionBlockedError(f"outdated batch branch head: {expected_branch!r} is at {remote_head}, recorded combined batch head is {batch_head}")
    return pull


def _observe_mergeability(repo: str, number: int) -> dict[str, str]:
    last: dict[str, str] = {"mergeable": "UNKNOWN", "merge_state_status": "UNKNOWN"}
    started = _monotonic()
    for attempt in range(1, MERGEABILITY_POLL_ATTEMPTS + 1):
        last = get_mergeability(repo, number)
        if not _mergeability_transient(last):
            return last
        if attempt >= MERGEABILITY_POLL_ATTEMPTS:
            break
        remaining = MERGEABILITY_POLL_MAX_SECONDS - (_monotonic() - started)
        if remaining < MERGEABILITY_POLL_SLEEP_SECONDS:
            break
        _sleep(MERGEABILITY_POLL_SLEEP_SECONDS)
    return last


def _post_commit_status(repo: str, sha: str, context: str, state: str, description: str) -> None:
    _gh(
        "api",
        "--method",
        "POST",
        f"repos/{repo}/statuses/{sha}",
        "-f",
        f"state={state}",
        "-f",
        f"context={context}",
        "-f",
        f"description={description}",
    )


def execute_merge(*, repo: str, pr_number: int, batch_head: str, token: str | None = None) -> dict[str, Any]:
    """Run the single protected merge command with bounded transient retry."""
    command = build_merge_command(repo=repo, pr_number=pr_number, batch_head=batch_head)
    env_extra = {"GH_TOKEN": token} if token else None
    last_error = ""
    for attempt in range(1, MERGE_ATTEMPTS + 1):
        try:
            _gh(*command, env_extra=env_extra)
            return {"merged": True, "attempts": attempt}
        except BatchPromotionError as exc:
            last_error = str(exc)
            if TRANSIENT_MERGE_REFUSAL_RE.search(last_error) and attempt < MERGE_ATTEMPTS:
                _sleep(MERGE_RETRY_SLEEP_SECONDS)
                continue
            raise BatchPromotionError(f"batch merge refused after {attempt} attempt(s): {last_error}") from exc
    raise BatchPromotionError(f"batch merge exhausted {MERGE_ATTEMPTS} attempt(s): {last_error}")


# ---------------------------------------------------------------------------
# Durable-state orchestration
# ---------------------------------------------------------------------------


def _load_state(
    *,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
) -> tuple[dict[str, Any], str]:
    manifest, state_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    return cast("tuple[dict[str, Any], str]", (manifest, state_ref))


def _apply_transition(
    *,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
    operation: Any,
    message: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    result = batch_state.apply_state_transition(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=message,
    )
    return cast("tuple[dict[str, Any], dict[str, Any], str]", result)


def transfer_authority(
    *,
    repo: str,
    batch_id: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = batch_state.STATE_BRANCH_NAME,
    path_in_branch: str = batch_state.STATE_BRANCH_FILE,
) -> dict[str, Any]:
    """Re-check every source PR and record the explicit authority transfer."""
    repo = validate_repo(repo)
    remote = _validate_remote(remote)
    batch_id = batch_state._validate_batch_id(batch_id, "batch_id")
    manifest, state_ref = _load_state(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise PromotionBlockedError(f"unknown batch {batch_id!r}: no authority may transfer")
    if batch["status"] != batch_state.BATCH_ACTIVE:
        raise PromotionBlockedError(f"batch {batch_id!r} is in status {batch['status']!r}; only an active batch can transfer authority")
    batch_head = batch["batch_head"]
    if batch_head is None:
        raise PromotionBlockedError(f"batch {batch_id!r} has no recorded combined batch head")
    batch_head = _validate_sha(batch_head, BATCH_HEAD_FIELD)
    existing = batch.get("authority_transfer")
    if existing is not None:
        if existing["batch_head"] != batch_head:
            raise PromotionBlockedError(f"batch {batch_id!r} carries an authority transfer bound to {existing['batch_head']}, not {batch_head}")
        return {
            "batch_id": batch_id,
            "batch_head": batch_head,
            "transferred": False,
            "transferred_at": existing["transferred_at"],
            "state_ref": state_ref,
        }
    _verify_batch_pr(manifest=manifest, batch=batch, repo=repo, repo_root=repo_root, remote=remote)
    freeze_observation = observe_release_freeze(repo)
    observed_sources = _observe_batch_sources(batch, repo)
    problems = source_eligibility_problems(batch, observed_sources, freeze_verdict=freeze_observation.get("verdict"))
    if problems:
        raise PromotionBlockedError("source eligibility re-check failed before authority transfer: " + "; ".join(problems))
    transferred_at = _now_iso()

    def operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            batch_state.record_authority_transfer(state, batch_id, batch_head=batch_head, transferred_at=transferred_at),
        )

    manifest, result, new_ref = _apply_transition(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=f"batch_state: record authority transfer for {batch_id}",
    )
    transfer = result["authority_transfer"]
    return {
        "batch_id": batch_id,
        "batch_head": batch_head,
        "transferred": bool(result.get("changed")),
        "transferred_at": transfer["transferred_at"],
        "state_ref": new_ref,
    }


def _record_late_events(
    *,
    batch_id: str,
    events: Sequence[Mapping[str, str]],
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
) -> tuple[dict[str, Any], str]:
    if not events:
        return {}, ""

    def operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(dict[str, Any], batch_state.record_late_events(state, batch_id, list(events)))

    manifest, _result, new_ref = _apply_transition(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=f"batch_state: record {len(events)} late event(s) after authority transfer for {batch_id}",
    )
    return manifest, new_ref


def _observe_batch_sources(batch: Mapping[str, Any], repo: str) -> dict[int, dict[str, Any]]:
    observed_sources: dict[int, dict[str, Any]] = {}
    for source in batch_state.included_sources(batch):
        number = _validate_pr_number(source["number"], SOURCE_NUMBER_FIELD)
        observed_sources[number] = observe_source_pr(repo, number)
    return observed_sources


def _promotable_batch_head(batch_id: str, batch: Mapping[str, Any]) -> str:
    batch_head = batch["batch_head"]
    if batch_head is None:
        raise PromotionBlockedError(f"batch {batch_id!r} has no recorded combined batch head")
    return _validate_sha(batch_head, BATCH_HEAD_FIELD)


def _transfer_for_head(batch_id: str, batch: Mapping[str, Any], batch_head: str) -> Mapping[str, Any]:
    transfer = batch.get("authority_transfer")
    if not isinstance(transfer, Mapping):
        raise PromotionBlockedError(f"batch {batch_id!r} has no recorded authority transfer; refusing to promote")
    if transfer.get("batch_head") != batch_head:
        raise PromotionBlockedError(f"recorded authority transfer binds {transfer.get('batch_head')!r}, not the combined batch head {batch_head}")
    return transfer


def _handle_late_events(
    *,
    batch_id: str,
    transfer: Mapping[str, Any],
    observed_sources: Mapping[int, Mapping[str, Any]],
    freeze_observation: Mapping[str, Any],
    observed_at: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
    state_ref: str,
) -> tuple[list[dict[str, str]], list[str], str]:
    late_events = audit_late_events(
        authority_transfer=transfer,
        observed_sources=observed_sources,
        freeze_observation=freeze_observation,
        observed_at=observed_at,
    )
    alerts = [format_late_event_alert(event) for event in late_events]
    for alert in alerts:
        print(f"::warning::batch_promotion: {alert}")
    if late_events:
        _manifest, state_ref = _record_late_events(
            batch_id=batch_id,
            events=late_events,
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo_root,
            remote=remote,
            state_branch=state_branch,
            path_in_branch=path_in_branch,
        )
    return late_events, alerts, state_ref


def _record_batch_approval(
    *,
    batch_id: str,
    batch_head: str,
    approver: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
) -> str:
    def approval_operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            batch_state.record_approval(state, batch_id, batch_head=batch_head, approver=approver),
        )

    _manifest, _approval_result, state_ref = _apply_transition(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        operation=approval_operation,
        message=f"batch_state: record independent approval by {approver} for {batch_id}",
    )
    return state_ref


def _require_pre_merge_checks(repo: str, batch_pr: int, batch_head: str, workflow_pat: str) -> bool:
    checks = read_required_check_states(repo, batch_head)
    pre_problems = pre_gate_check_problems(checks)
    if pre_problems:
        raise PromotionBlockedError("required checks gate failed before merge-gate post: " + "; ".join(pre_problems))
    workflows_changed = _batch_changes_workflows(repo, batch_pr)
    if workflows_changed and not workflow_pat.strip():
        raise PromotionBlockedError("batch changes .github/workflows/* but the workflow-scoped PAT is missing; refusing to merge")
    return workflows_changed


def wait_for_prove_fix_check(repo: str, batch_head: str) -> dict[str, Any]:
    """Wait (bounded) for the Prove the fix marker check run on the batch head.

    The batch PR is opened with GITHUB_TOKEN so no pull_request workflow fires;
    the merge train dispatches ``prove-the-fix.yml`` for the batch head after
    opening it. The check may still be queued/running when promotion starts, so
    poll its state a bounded number of times and return the last observed state;
    the caller's required-checks gate then fails closed unless it is success.
    """
    last_state = ""
    for attempt in range(1, PROVE_CHECK_WAIT_ATTEMPTS + 1):
        checks = read_required_check_states(repo, batch_head)
        raw_state = checks.get(PROVE_FIX_CHECK_NAME)
        last_state = "" if raw_state is None else str(raw_state).strip().lower()
        if last_state not in CHECK_PENDING_STATES:
            return {"state": last_state, "attempts": attempt}
        if attempt < PROVE_CHECK_WAIT_ATTEMPTS:
            _sleep(PROVE_CHECK_WAIT_SLEEP_SECONDS)
    return {"state": last_state, "attempts": PROVE_CHECK_WAIT_ATTEMPTS}


def _landed_batch_result(
    batch_id: str,
    batch: Mapping[str, Any],
    source_numbers: list[int],
    state_ref: str,
) -> dict[str, Any]:
    return {
        "batch_id": batch_id,
        "batch_head": batch["batch_head"],
        "batch_pr_number": None,
        "merged_source_numbers": source_numbers,
        "landing_commit": batch["landing_commit"],
        "approver": None,
        "late_events": list(batch.get("late_events", [])),
        "alerts": [],
        "merge_attempts": 0,
        "already_landed": True,
        "state_ref": state_ref,
    }


def _promotion_repair_authors(
    *,
    repo: str,
    batch: Mapping[str, Any],
    batch_head: str,
    source_authors: list[str],
    batch_author: object,
) -> list[str]:
    repair_commit = batch.get("repair_commit")
    pre_author_repair_problems = repair_review.repair_evidence_problems(batch, expected_batch_head=batch_head)
    if pre_author_repair_problems:
        raise PromotionBlockedError("repair evidence gate failed: " + "; ".join(pre_author_repair_problems))
    repair_authors = _repair_commit_authors(repo, repair_commit) if isinstance(repair_commit, str) and repair_commit else []
    repair_problems = repair_review.repair_evidence_problems(
        batch,
        expected_batch_head=batch_head,
        source_authors=source_authors,
        repair_authors=repair_authors,
        batch_author=batch_author,
    )
    if repair_problems:
        raise PromotionBlockedError("repair evidence gate failed: " + "; ".join(repair_problems))
    return repair_authors


def _execute_promotion_merge(
    *,
    repo: str,
    batch_id: str,
    batch_pr: int,
    batch_head: str,
    workflows_changed: bool,
    workflow_pat: str,
) -> dict[str, Any]:
    try:
        mergeability = _observe_mergeability(repo, batch_pr)
        if _mergeability_conflicting(mergeability):
            raise PromotionBlockedError(f"batch PR #{batch_pr} has a merge conflict (mergeable={mergeability['mergeable']}, state={mergeability['merge_state_status']}); refusing to merge")
        if not _mergeability_acceptable(mergeability):
            raise PromotionBlockedError(f"batch PR #{batch_pr} mergeability is uncertain ({mergeability['mergeable']}/{mergeability['merge_state_status']}); failing closed")
        checks = read_required_check_states(repo, batch_head)
        check_problems = required_check_problems(checks)
        if check_problems:
            raise PromotionBlockedError("required checks gate failed after merge-gate post: " + "; ".join(check_problems))
        merge_token = workflow_pat.strip() if workflows_changed else None
        return execute_merge(repo=repo, pr_number=batch_pr, batch_head=batch_head, token=merge_token)
    except BatchPromotionError:
        try:
            _post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "failure", f"Merge queue refused promotion of batch {batch_id}")
        except BatchPromotionError as revert_exc:
            print(f"::warning::batch_promotion: could not clear merge-gate/verified success on {batch_head}: {revert_exc}", file=sys.stderr)
        raise


def promote_batch(
    *,
    repo: str,
    batch_id: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = batch_state.STATE_BRANCH_NAME,
    path_in_branch: str = batch_state.STATE_BRANCH_FILE,
    workflow_pat: str = "",
) -> dict[str, Any]:
    """Authorise and execute the single protected batch promotion."""
    repo = validate_repo(repo)
    remote = _validate_remote(remote)
    batch_id = batch_state._validate_batch_id(batch_id, "batch_id")
    manifest, state_ref = _load_state(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise PromotionBlockedError(f"unknown batch {batch_id!r}: refusing promotion")
    if batch["status"] == batch_state.BATCH_LANDED:
        landed_numbers = [int(source["number"]) for source in batch["sources"] if source["state"] == batch_state.SOURCE_LANDED]
        return _landed_batch_result(batch_id, batch, landed_numbers, state_ref)
    if batch["status"] != batch_state.BATCH_ACTIVE:
        raise PromotionBlockedError(f"batch {batch_id!r} is in status {batch['status']!r}; refusing promotion")
    included_numbers = batch_state.included_source_numbers(batch)
    if not included_numbers:
        raise PromotionBlockedError(f"batch {batch_id!r} has no included sources to promote")
    batch_head = _promotable_batch_head(batch_id, batch)
    transfer = _transfer_for_head(batch_id, batch, batch_head)

    pull = _verify_batch_pr(manifest=manifest, batch=batch, repo=repo, repo_root=repo_root, remote=remote)
    batch_pr = _validate_pr_number(pull["number"], "batch PR number")

    observed_sources = _observe_batch_sources(batch, repo)
    freeze_observation = observe_release_freeze(repo)
    observed_at = _now_iso()
    late_events, alerts, state_ref = _handle_late_events(
        batch_id=batch_id,
        transfer=transfer,
        observed_sources=observed_sources,
        freeze_observation=freeze_observation,
        observed_at=observed_at,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        state_ref=state_ref,
    )
    if freeze_observation.get("verdict") != "open":
        raise PromotionBlockedError(f"release freeze verdict is {freeze_observation.get('verdict')!r}; refusing to promote")

    source_authors = [str(observation["author_login"]) for observation in observed_sources.values()]
    # FAR-3475: a repaired batch may only land on complete repair evidence -
    # trusted publication proof, an approved independent reviewer decision
    # bound to the repaired head, and a fully green validation run bound to
    # that exact repaired head. Missing or stale evidence fails closed before
    # any repair-author lookup; when evidence exists, reviewer independence is
    # also re-checked against every source/repair/batch/author identity.
    repair_authors = _promotion_repair_authors(
        repo=repo,
        batch=batch,
        batch_head=batch_head,
        source_authors=source_authors,
        batch_author=pull["author_login"],
    )
    decision = evaluate_independent_approval(
        batch_head=batch_head,
        reviews=get_reviews(repo, batch_pr),
        review_decision=get_review_decision(repo, batch_pr),
        batch_author=pull["author_login"],
        source_authors=source_authors,
        repair_authors=repair_authors,
    )
    if not decision["ok"]:
        raise PromotionBlockedError("fresh independent approval gate failed: " + "; ".join(decision["problems"]))
    state_ref = _record_batch_approval(
        batch_id=batch_id,
        batch_head=batch_head,
        approver=str(decision["approver"]),
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
    )

    main_problems = validate_up_to_date_main(base_sha=str(batch["base_sha"]), current_main_sha=_current_main_sha(repo_root, remote))
    if main_problems:
        raise PromotionBlockedError("strict up-to-date main gate failed: " + "; ".join(main_problems))

    wait_for_prove_fix_check(repo, batch_head)
    workflows_changed = _require_pre_merge_checks(repo, batch_pr, batch_head, workflow_pat)
    _post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success", f"Merge queue verified batch {batch_id}")
    merge_result = _execute_promotion_merge(
        repo=repo,
        batch_id=batch_id,
        batch_pr=batch_pr,
        batch_head=batch_head,
        workflows_changed=workflows_changed,
        workflow_pat=workflow_pat,
    )
    landing_commit = _current_main_sha(repo_root, remote)
    return {
        "batch_id": batch_id,
        "batch_head": batch_head,
        "batch_pr_number": batch_pr,
        "merged_source_numbers": included_numbers,
        "landing_commit": landing_commit,
        "approver": decision["approver"],
        "late_events": late_events,
        "alerts": alerts,
        "merge_attempts": merge_result["attempts"],
        "already_landed": False,
        "state_ref": state_ref,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", required=True, help="local durable state file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default=batch_state.STATE_BRANCH_NAME)
    parser.add_argument("--path-in-branch", default=batch_state.STATE_BRANCH_FILE)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--repo", required=True, help="GitHub repository slug owner/name")
    parser.add_argument("--github-output", default="")


def _cmd_transfer(args: argparse.Namespace) -> int:
    result = transfer_authority(
        repo=args.repo,
        batch_id=args.batch_id,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_head", str(result["batch_head"])),
            ("transferred", "true" if result["transferred"] else "false"),
            ("authority_transfer", "present"),
            ("transferred_at", str(result["transferred_at"])),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(f"batch_promotion: authority transfer batch={result['batch_id']} head={result['batch_head']} transferred={result['transferred']} at={result['transferred_at']}")
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    result = promote_batch(
        repo=args.repo,
        batch_id=args.batch_id,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
        workflow_pat=os.environ.get("WORKFLOW_PAT", ""),
    )
    merged_numbers = " ".join(str(number) for number in result["merged_source_numbers"])
    _write_github_output(
        args.github_output,
        [
            ("gh_merged_pr_nums", merged_numbers),
            ("failed_gh_merge", ""),
            ("skipped_gh_merge", ""),
            ("batch_pr_number", "" if result["batch_pr_number"] is None else str(result["batch_pr_number"])),
            ("batch_head", str(result["batch_head"])),
            ("landing_commit", "" if result["landing_commit"] is None else str(result["landing_commit"])),
            ("late_events", str(len(result["late_events"]))),
            ("already_landed", "true" if result["already_landed"] else "false"),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    if result["already_landed"]:
        print(f"batch_promotion: batch {result['batch_id']} already landed at {result['landing_commit']}; refusing a second merge")
    else:
        print(f"batch_promotion: promoted batch {result['batch_id']} via PR #{result['batch_pr_number']} head={result['batch_head']} landing={result['landing_commit']} late_events={len(result['late_events'])}")
    return 0


def _open_pull_refs(repo: str) -> list[tuple[int, str, str]]:
    """Read open pull requests as ``(number, head_ref, base_ref)`` entries."""
    raw = _gh("api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100")
    docs = _parse_json_stream(raw)
    entries: list[Mapping[str, Any]] = []
    for doc in docs:
        if isinstance(doc, list):
            entries.extend(entry for entry in doc if isinstance(entry, Mapping))
        elif isinstance(doc, Mapping):
            entries.append(doc)
    refs: list[tuple[int, str, str]] = []
    for entry in entries:
        number = _validate_pr_number(entry.get("number"), "open pull number")
        head = entry.get("head")
        base = entry.get("base")
        if not isinstance(head, Mapping) or not isinstance(base, Mapping):
            raise BatchPromotionError(f"open pull request #{number} response is missing head/base")
        head_ref = head.get("ref")
        base_ref = base.get("ref")
        if not isinstance(head_ref, str) or not isinstance(base_ref, str):
            raise BatchPromotionError(f"open pull request #{number} response has malformed head/base refs")
        refs.append((number, head_ref, base_ref))
    return refs


def _already_has_delivery_comment(repo: str, number: int, marker: str) -> bool:
    raw = _gh("api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100")
    docs = _parse_json_stream(raw)
    for doc in docs:
        items: Sequence[Any] = doc if isinstance(doc, list) else [doc]
        for item in items:
            if isinstance(item, Mapping):
                body = item.get("body")
                if isinstance(body, str) and marker in body:
                    return True
    return False


def _validate_source_branch(value: object) -> str:
    if not isinstance(value, str) or not BRANCH_REF_RE.match(value) or value.startswith(("-", batch_state.BATCH_BRANCH_PREFIX)) or ".." in value or value in ("main", batch_state.STATE_BRANCH_NAME):
        raise BatchPromotionError(f"refusing to clean up source branch {value!r}: not a safe source branch name")
    return value


def _delete_source_branch(repo_root: str | Path, remote: str, head_ref: str) -> None:
    root = Path(repo_root).resolve()
    try:
        _git(root, "push", remote, "--delete", f"refs/heads/{head_ref}")
    except BatchPromotionError:
        if _remote_branch_head(root, remote, head_ref) is not None:
            raise


def _source_delivery_marker(batch_id: str, batch_pr_number: int, landing_commit: str) -> str:
    return f"Merge-train delivery: batch {batch_id} (batch PR #{batch_pr_number}, landing commit {landing_commit})"


def _has_open_stacked_child(open_refs: Sequence[tuple[int, str, str]], head_ref: str, number: int) -> bool:
    """Return whether another open PR uses ``head_ref`` as its base branch."""
    return any(base_ref == head_ref and other_number != number for other_number, _head_ref, base_ref in open_refs)


def _closure_batch_details(manifest: Mapping[str, Any], batch_id: str) -> tuple[Mapping[str, Any], str, int, str]:
    """Validate the landed batch record and return its closure details."""
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise PromotionBlockedError(f"unknown batch {batch_id!r}: refusing source closure")
    status = batch["status"]
    if status not in (batch_state.BATCH_LANDED, batch_state.BATCH_PARTIALLY_LANDED):
        raise PromotionBlockedError(f"batch {batch_id!r} is in status {status!r}; source closure requires a landed batch")
    landing_commit = batch.get("landing_commit")
    if not isinstance(landing_commit, str) or not landing_commit:
        raise PromotionBlockedError(f"batch {batch_id!r} has no recorded landing commit; refusing source closure")
    artefacts = [artefact for artefact in manifest.get("artefacts", {}).values() if artefact.get("batch_id") == batch_id]
    if len(artefacts) != 1:
        raise PromotionBlockedError(f"batch {batch_id!r} has {len(artefacts)} recorded batch artefacts; exactly one is required for source closure")
    batch_pr_number = _validate_pr_number(artefacts[0].get("number"), "batch artefact PR number")
    marker = _source_delivery_marker(batch_id, batch_pr_number, landing_commit)
    return cast("tuple[Mapping[str, Any], str, int, str]", (batch, landing_commit, batch_pr_number, marker))


def _cleanup_source_branch(
    *,
    repo_root: str | Path,
    remote: str,
    head_ref: str,
    number: int,
    remote_head: str | None,
    pinned_head: str,
    open_refs: Sequence[tuple[int, str, str]],
    preserved: list[dict[str, Any]],
    deleted_branches: list[str],
) -> None:
    """Delete a merged source branch unless it moved, is a stacked-PR base, or is already gone."""
    if remote_head != pinned_head:
        return
    if _has_open_stacked_child(open_refs, head_ref, number):
        preserved.append({"number": number, "reason": f"branch {head_ref!r} is the base of an open stacked PR; branch kept"})
        return
    _delete_source_branch(repo_root, remote, head_ref)
    deleted_branches.append(head_ref)


def _resume_closed_source(
    *,
    repo_root: str | Path,
    remote: str,
    number: int,
    head_ref: str,
    pinned_head: str,
    remote_head: str | None,
    open_refs: Sequence[tuple[int, str, str]],
    preserved: list[dict[str, Any]],
    already_closed: list[int],
    deleted_branches: list[str],
) -> None:
    """Record an already-closed landed source and finish any remaining branch cleanup."""
    already_closed.append(number)
    # A retry after a partial run (PR already closed, branch delete did not
    # complete) still cleans up a branch whose head is the pinned landed
    # commit; never touch a branch that gained newer commits.
    _cleanup_source_branch(
        repo_root=repo_root,
        remote=remote,
        head_ref=head_ref,
        number=number,
        remote_head=remote_head,
        pinned_head=pinned_head,
        open_refs=open_refs,
        preserved=preserved,
        deleted_branches=deleted_branches,
    )


def _close_open_source(
    *,
    repo: str,
    repo_root: str | Path,
    remote: str,
    number: int,
    pull: Mapping[str, Any],
    head_ref: str,
    pinned_head: str,
    remote_head: str | None,
    open_refs: Sequence[tuple[int, str, str]],
    marker: str,
    closed: list[int],
    preserved: list[dict[str, Any]],
    deleted_branches: list[str],
) -> None:
    """Close one open landed source PR when its branch still matches the pinned commit."""
    if pull["base_ref"] != "main":
        preserved.append({"number": number, "reason": f"base is {pull['base_ref']!r}, not 'main'"})
        return
    if pull["head_sha"] != pinned_head:
        preserved.append({"number": number, "reason": f"head {pull['head_sha']} has newer commits than the landed pinned commit {pinned_head}"})
        return
    if remote_head is not None and remote_head != pinned_head:
        preserved.append({"number": number, "reason": f"branch {head_ref!r} head {remote_head} has newer commits than the landed pinned commit {pinned_head}"})
        return
    if not _already_has_delivery_comment(repo, number, marker):
        comment = f"{marker}\n\nThe merge train squash-merged this source PR's pinned reviewed commit `{pinned_head}` as part of the validated batch. The source PR is closed; newer commits on this branch, if ever pushed, are preserved separately."
        _gh("pr", "comment", str(number), "--repo", repo, "--body", comment)
    _gh("pr", "close", str(number), "--repo", repo)
    closed.append(number)
    _cleanup_source_branch(
        repo_root=repo_root,
        remote=remote,
        head_ref=head_ref,
        number=number,
        remote_head=remote_head,
        pinned_head=pinned_head,
        open_refs=open_refs,
        preserved=preserved,
        deleted_branches=deleted_branches,
    )


def _close_landed_source(
    *,
    repo: str,
    repo_root: str | Path,
    remote: str,
    source: Mapping[str, Any],
    open_refs: Sequence[tuple[int, str, str]],
    marker: str,
    closed: list[int],
    preserved: list[dict[str, Any]],
    already_closed: list[int],
    deleted_branches: list[str],
) -> None:
    """Close or preserve one manifest source, skipping sources that did not land."""
    if source["state"] != batch_state.SOURCE_LANDED:
        return
    number = _validate_pr_number(source["number"], SOURCE_NUMBER_FIELD)
    pinned_head = _validate_sha(source["head_sha"], f"source #{number}.head_sha")
    pull = get_pull(repo, number)
    head_ref = _validate_source_branch(pull["head_ref"])
    remote_head = _remote_branch_head(repo_root, remote, head_ref)
    if pull["state"] == "open":
        _close_open_source(
            repo=repo,
            repo_root=repo_root,
            remote=remote,
            number=number,
            pull=pull,
            head_ref=head_ref,
            pinned_head=pinned_head,
            remote_head=remote_head,
            open_refs=open_refs,
            marker=marker,
            closed=closed,
            preserved=preserved,
            deleted_branches=deleted_branches,
        )
        return
    _resume_closed_source(
        repo_root=repo_root,
        remote=remote,
        number=number,
        head_ref=head_ref,
        pinned_head=pinned_head,
        remote_head=remote_head,
        open_refs=open_refs,
        preserved=preserved,
        already_closed=already_closed,
        deleted_branches=deleted_branches,
    )


def close_landed_source_prs(
    *,
    repo: str,
    batch_id: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = batch_state.STATE_BRANCH_NAME,
    path_in_branch: str = batch_state.STATE_BRANCH_FILE,
) -> dict[str, Any]:
    """Close the exact landed source PRs and delete their merged branches.

    ADR 074 decision 8: the batch is the single landing unit, so a source PR is
    never merged natively and the batch PR body deliberately carries no closing
    keywords. This is the post-landing closure driven by the durable manifest:
    only a source whose recorded state is ``landed`` (a partial landing leaves
    the released sources open) is closed, only when its PR is still open with
    its head unchanged at the pinned reviewed commit and its remote branch head
    still that commit. Any newer source commits are preserved: the PR stays open
    and its branch is not deleted. A branch that is the base of another open
    stacked PR is also preserved. Idempotent: already-closed PRs are skipped,
    and the delivery comment carries a stable marker that is not duplicated.

    FAR-3473 extends the delivery record (Linear/GitHub issue reconciliation,
    release notes, reporting) on top of this durable manifest; keep this
    closure when that reconciliation lands rather than dropping it.
    """
    repo = validate_repo(repo)
    remote = _validate_remote(remote)
    batch_id = batch_state._validate_batch_id(batch_id, "batch_id")
    manifest, state_ref = _load_state(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch, landing_commit, batch_pr_number, marker = _closure_batch_details(manifest, batch_id)
    open_refs = _open_pull_refs(repo)
    closed: list[int] = []
    preserved: list[dict[str, Any]] = []
    already_closed: list[int] = []
    deleted_branches: list[str] = []
    for source in batch["sources"]:
        _close_landed_source(
            repo=repo,
            repo_root=repo_root,
            remote=remote,
            source=source,
            open_refs=open_refs,
            marker=marker,
            closed=closed,
            preserved=preserved,
            already_closed=already_closed,
            deleted_branches=deleted_branches,
        )
    return {
        "batch_id": batch_id,
        "landing_commit": landing_commit,
        "batch_pr_number": batch_pr_number,
        "closed_prs": closed,
        "preserved_prs": preserved,
        "already_closed_prs": already_closed,
        "deleted_branches": deleted_branches,
        "state_ref": state_ref,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Protected single batch promotion with final authority transfer (FAR-3472)")
    sub = parser.add_subparsers(dest="command", required=True)

    transfer_parser = sub.add_parser("transfer", help="Re-check source eligibility and record the explicit authority transfer")
    _add_state_args(transfer_parser)
    transfer_parser.set_defaults(func=_cmd_transfer)

    promote_parser = sub.add_parser("promote", help="Authorise and execute the single protected batch merge")
    _add_state_args(promote_parser)
    promote_parser.set_defaults(func=_cmd_promote)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (BatchPromotionError, batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_promotion: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
