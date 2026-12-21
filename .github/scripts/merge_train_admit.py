#!/usr/bin/env python3
"""Merge-train admission (phase 1 of the merge train).

Collection logic for the `merge train` in .github/workflows/merge-queue.yml, the
workflow's only merge path. It applies the collection gates to a train manifest:

  - same-repo author gate   (delegated to .github/scripts/same-repo-author-guard.py)
  - base branch is main
  - APPROVED by farnalabs / farna-reviewbot, and reviewDecision == APPROVED
  - an APPROVED review exists; a later push does NOT clear it (the merge step
    applies the same guard, FAR-2871)
   - fast tier ("CI: Fast Validation") green PINNED TO THE PR's CURRENT HEAD SHA
   - not a hotfix (label `hotfix` absent)
   - not held as a failed revision (the `merge-queue-failed` label is still
                               present AND the current head is recorded as the
                               failed head by its durable marker; a new head or
                               removing the label releases the PR, while time
                               alone never does)
   - not deferred by a batch halve (a `<!-- merge-train-halve -->` comment posted
                               within the last 60m; see below)

Admission is gated on the cheap/fast tier ONLY, never a full suite: the admitted
PRs are re-validated in full by the reusable `merge-validate.yml` before anything
merges.

A batch of four per run
=======================

A run admits the oldest eligible approved PRs, up to `TRAIN_BATCH_SIZE`
(default 4; one named knob, not a set of target/ceiling/window knobs). The train
builds the batch onto a branch cut from `main`, validates the combined tree, and
lands the PRs only if `origin/main^{tree}` equals the validated tree.

A failed batch is REPAIRED, not re-selected: the workflow dispatches the Branch
Fixer at the same batch and the implicated PRs so the fix is pushed onto the PR
branches, and the SAME batch is composed and validated again on the next run. A
PR is only deferred when the same batch fails a SECOND time: the triage then
marks the newer half with `<!-- merge-train-halve -->` and admission treats that
marker as a one-hour deferral, so a permanently incompatible pair cannot stall
the queue forever. (The `merge-queue-failed` hold is separate and not
time-based: it holds the failed head revision until the head changes or the
label is removed.)

Any eligible PRs beyond the batch are reported as `waiting` (and counted in
`deferred_count`) so the caller can chain the next run immediately.

Nominated PR set (FAR-3024, OPT-IN)
====================================

A caller may set ``NOMINATED_PRS`` (comma-separated PR numbers) to nominate the
exact PRs this run should consider. Empty/absent keeps the auto-selection above
exactly. Non-empty admits exactly the nominated PRs that are ADMISSIBLE, in the
nominated order, capped at ``TRAIN_BATCH_SIZE``; the remainder is deferred and
reported like any other waiting PR. Nomination changes ONLY which approved PRs
are selected - every authoritative gate (fast-tier green at head, an APPROVED
review that a later push does not clear, not held, not hotfix) still applies,
because only PRs admission already
marked eligible are selectable. If none of the nominated PRs are admissible the
run fails LOUD and never silently falls back to auto-selection.

Nominated escape hatch for held / hotfix PRs and selection deferrals (FAR-3032, FAR-3035)
=========================================================================================

A nomination is an explicit operator intent, so it also OVERRIDES the hold and
hotfix skip for the PRs it names: a nominated PR carrying a hold label
(``manual-delivery``, or the Branch Fixer escalation label) or ``hotfix`` is
admitted instead of skipped. FAR-3035 extends the same escape hatch to the
selection deferrals: a nominated PR that still carries the
``merge-queue-failed`` failed-revision hold, or a batch-halve deferral, is
admitted rather than deferred. The override is scoped to exactly the nominated
numbers - a deferred PR nobody nominated is still deferred - and it overrides
SELECTION only, never VALIDATION: the approval, fast-tier, full-validation,
head-pin and tree-equality gates all still apply.
Every override is audited: the admitted record carries ``nominated_override`` /
``override_labels`` / ``override_deferrals``, a comment is posted on the PR, and
the run emits a ``::notice::`` plus a step summary line.

A PR's head SHA is recorded on each admitted record (``head_sha``, the
``headRefOid`` read at admission) so the build can detect a head that moved
between admission and composition (FAR-3032). The build records the head it
actually validated in train-state, and that is the pin the merge job enforces.

This script never fails the run for one PR: any per-PR error skips that PR with
a warning. It exits 0 even when nothing is admitted (auto mode), so the build job
can gate on whether the manifest admitted a PR. The one exception is a nominated
run with zero admissible PRs, which exits 1 (fail loud).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, cast

FAST_TIER_WORKFLOW = "CI: Fast Validation"
APPROVER_LOGINS = {"farnalabs", "farna-reviewbot"}
FAILED_LABEL = "merge-queue-failed"

#: Environment variable carrying an OPT-IN, comma-separated nominated PR set
#: (FAR-3024). Empty or absent keeps today's behaviour exactly: the oldest
#: eligible approved PRs up to ``batch_size``. When set, admission selects
#: exactly the nominated PRs that are admissible, in the nominated order.
NOMINATED_PRS_ENV = "NOMINATED_PRS"

#: How many eligible PRs one run admits. The single sizing knob: the repository
#: variable ``TRAIN_BATCH_SIZE`` overrides it (see ``resolve_batch_size``).
DEFAULT_BATCH_SIZE = 4

#: Posted by the failure triage on the newer half of a batch that failed twice.
#: Admission treats a PR carrying it as deferred for one hour, so a permanently
#: incompatible pair cannot stall the queue.
HALVE_MARKER = "<!-- merge-train-halve -->"

#: Retry-progression markers written by the failure triage. Admission's park step
#: mirrors the same bounded progression when it skips re-validation of a parked
#: batch (FAR-3468), so halving still fires for a multi-PR batch and the queue
#: cannot stall behind a known-failing composition.
RETRY_ONE_MARKER = "<!-- merge-train-retry:1 -->"
RETRY_TWO_MARKER = "<!-- merge-train-retry:2 -->"

#: Environment variable carrying the known-failing TTL in minutes. The SAME
#: repository variable the build fingerprint guard uses, so admission and build
#: can never disagree on the bounded window.
KNOWN_FAILING_TTL_ENV = "TRAIN_FINGERPRINT_TTL_MINUTES"

#: Default known-failing TTL in minutes (no worse than the build guard's 120).
DEFAULT_KNOWN_FAILING_TTL_MINUTES = 120

#: The batch-halve deferral window, in seconds. The ``merge-queue-failed``
#: failed-revision hold is NOT time-based: a failed head stays ineligible until
#: the head changes or an operator removes the label.
DROP_WINDOW_SECONDS = 3600

#: Durable marker comment written when ``merge-queue-failed`` is applied. It
#: records the exact PR head revision the label was applied for, so admission
#: can hold that revision indefinitely and release it only on a new head or
#: explicit label removal. A legacy label with no marker is held fail-closed.
FAILED_HEAD_MARKER_PREFIX = "<!-- merge-queue-failed-head:"
FAILED_HEAD_MARKER_RE = re.compile(r"<!--\s*merge-queue-failed-head:([A-Za-z0-9][A-Za-z0-9._-]{0,99})\s*-->")

#: A safe head-revision token (a full commit SHA, or a test double). No markup,
#: whitespace, quotes or shell metacharacters may enter a marker body.
_HEAD_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

#: A GitHub repository slug is ``owner/name``; both halves are word-ish tokens.
#: Validated before the value reaches any ``gh`` argv (see ``validate_repo``).
_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _load_approve_guard() -> Any:
    """Import the sibling merge guard (its hyphenated name rules out ``import``)."""
    path = Path(__file__).with_name("merge-queue-approve-guard.py")
    spec = spec_from_file_location("merge_queue_approve_guard", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the merge guard from {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


approve_guard = _load_approve_guard()


def _load_eligibility() -> Any:
    """Import the sibling eligibility gate to share its hold-label rule."""
    path = Path(__file__).with_name("merge_train_eligibility.py")
    spec = spec_from_file_location("merge_train_eligibility", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the eligibility gate from {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


eligibility = _load_eligibility()


_batch_state_module: Any | None = None


def _load_batch_state() -> Any:
    """Import the sibling durable batch-state module (loaded once)."""
    global _batch_state_module
    if _batch_state_module is None:
        path = Path(__file__).with_name("batch_state.py")
        spec = spec_from_file_location("batch_state_admit", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load the batch state module from {path}")
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        _batch_state_module = module
    return _batch_state_module


def _load_fingerprint_helpers() -> Any:
    """Import the sibling fingerprint helpers to share the exact fingerprint key."""
    path = Path(__file__).with_name("merge_train_fingerprint.py")
    spec = spec_from_file_location("merge_train_fingerprint_shared", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the fingerprint helpers from {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_repo(repo: str) -> str:
    """Return ``repo`` only if it is a safe ``owner/name`` slug.

    The value is interpolated into ``gh`` argv (never a shell). Validating it up
    front keeps a malformed ``--repo`` / ``GITHUB_REPOSITORY`` from reaching any
    subprocess and fails loudly instead.
    """
    if not _REPO_PATTERN.fullmatch(repo):
        raise SystemExit(f"::error::invalid repo {repo!r}: expected 'owner/name' (letters, digits, '.', '_' or '-')")
    return repo


def resolve_batch_size(raw: str | None) -> int:
    """Return the batch size, defaulting to ``DEFAULT_BATCH_SIZE``.

    ``TRAIN_BATCH_SIZE`` is the ONE sizing knob. Anything that is not a positive
    integer (unset, blank, non-numeric, zero, negative) is reported and falls
    back to the default rather than failing admission.
    """
    if raw is None or not raw.strip():
        return DEFAULT_BATCH_SIZE
    try:
        value = int(raw.strip())
    except ValueError:
        print(f"::warning::TRAIN_BATCH_SIZE={raw!r} is not an integer; using the default {DEFAULT_BATCH_SIZE}.")
        return DEFAULT_BATCH_SIZE
    if value < 1:
        print(f"::warning::TRAIN_BATCH_SIZE={value} is not positive; using the default {DEFAULT_BATCH_SIZE}.")
        return DEFAULT_BATCH_SIZE
    return value


#: The nomination parser is shared with the eligibility gate so the two can never
#: drift on what counts as a nomination (FAR-3024). Re-exported under its historic
#: name so callers/tests that import it from this module keep working.
parse_nominated_prs = eligibility.parse_nominated_prs


def resolve_within(raw_path: str, bases: Sequence[Path]) -> Path:
    """Resolve ``raw_path`` and require it to sit inside one of ``bases``.

    Raises ``SystemExit`` for anything that escapes the allowed directories
    (e.g. ``../escape``), so an unexpected path cannot be read or written
    outside the workspace / process temp dir.
    """
    resolved = Path(raw_path).resolve()
    for base in bases:
        if resolved.is_relative_to(base.resolve()):
            return resolved
    allowed = ", ".join(str(base) for base in bases)
    raise SystemExit(f"::error::refusing path {raw_path!r}: outside {allowed}")


def _run(argv: list[str], *, check: bool = False, input_text: str | None = None) -> str:
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        input=input_text,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(argv)} exited {proc.returncode}: {proc.stderr.strip()[:500]}")
    return proc.stdout


def _gh_json(args: list[str]) -> object:
    out = _run(["gh", *args], check=True)
    return json.loads(out) if out.strip() else None


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _parse_ts(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _pr_label_names(repo: str, number: int) -> set[str]:
    """Return the PR's label names as they are NOW.

    Raises on a read error (or a malformed response) so the caller can fail
    closed. The failed-revision hold is keyed on the label being PRESENT plus a
    marker naming the current head, which is what lets an operator release a
    mislabelled PR by removing the label.
    """
    detail = _gh_json(["pr", "view", str(number), "--repo", repo, "--json", "labels"])
    if not isinstance(detail, dict):
        raise RuntimeError("gh pr view returned no PR object")
    raw = detail.get("labels")
    if raw is None:
        return set()
    if not isinstance(raw, list):
        raise RuntimeError("gh pr view returned malformed labels")
    return {str(lbl["name"]) for lbl in raw if isinstance(lbl, dict) and lbl.get("name")}


def _pr_head_sha(repo: str, number: int) -> str:
    """Return the PR's current head SHA as GitHub reports it now.

    Raises on a read error or a malformed response so the caller can fail
    closed (never release a failed-revision hold on unknown state).
    """
    detail = _gh_json(["pr", "view", str(number), "--repo", repo, "--json", "headRefOid"])
    if not isinstance(detail, dict):
        raise RuntimeError("gh pr view returned no PR object")
    raw = detail.get("headRefOid")
    if not isinstance(raw, str) or not _HEAD_TOKEN_RE.fullmatch(raw.strip()):
        raise RuntimeError("gh pr view returned no valid headRefOid")
    return raw.strip()


def _failed_label_events(repo: str, number: int) -> list[str]:
    """Return the ``created_at`` of every ``labeled: merge-queue-failed`` event.

    Retained for legacy-label diagnostics only: the hold is keyed on the durable
    failed-head marker, never on the label event timestamp (time alone never
    releases a failed revision). Raises on a read error.
    """
    jq_filter = f'.[] | select(.event == "labeled" and .label.name == "{FAILED_LABEL}") | .created_at'
    out = _run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/issues/{number}/timeline?per_page=100",
            "--jq",
            jq_filter,
        ],
        check=True,
    )
    return [s for s in (line.strip() for line in out.splitlines()) if s]


def _failed_head_marker_events(repo: str, number: int) -> list[str]:
    """Return the failed-head SHAs from bot marker comments, oldest first.

    Only ``github-actions[bot]`` comments are accepted (the same trust filter
    the other recorded-state readers apply), so a human cannot plant a marker.
    Comments are ordered by ``created_at`` (stable for missing/equal timestamps)
    and markers within a comment in body order, so the LAST returned entry is
    the latest recorded failed head when duplicates exist. Raises on a read
    error so the caller can fail closed.
    """
    comments = _pr_bot_comments(repo, number)
    ordered = sorted(
        enumerate(comments),
        key=lambda item: (
            _parse_ts(str(item[1].get("created_at") or "")) or dt.datetime.min.replace(tzinfo=dt.UTC),
            item[0],
        ),
    )
    markers: list[str] = []
    for _index, comment in ordered:
        body = str(comment.get("body") or "")
        for match in FAILED_HEAD_MARKER_RE.finditer(body):
            token = match.group(1).strip()
            if _HEAD_TOKEN_RE.fullmatch(token):
                markers.append(token)
    return markers


def dropped_within_hour(repo: str, number: int, now: dt.datetime) -> tuple[bool, str]:
    """Return (held, note) for the ``merge-queue-failed`` failed-revision hold.

    A failed PR revision is ineligible INDEFINITELY while the
    ``merge-queue-failed`` label is present AND the current head is known failed
    (a durable ``<!-- merge-queue-failed-head:<sha> -->`` marker identifies the
    failed head). Time alone never releases it:

    * removing the label releases the PR immediately (explicit operator release);
    * a different current head (a new commit/push) is eligible for re-admission;
    * multiple markers use the LATEST recorded marker;
    * a legacy label with no recorded marker is held fail-closed (the operator
      removes the label to release it) rather than failing open into a loop;
    * any read/parse failure also fails closed.

    ``now`` is accepted for signature compatibility; no time window is applied.
    """
    del now
    try:
        labels = _pr_label_names(repo, number)
    except Exception as exc:  # fail closed: an unread label cannot release a failed-revision hold
        return True, f"could not read the PR labels ({exc}); holding {FAILED_LABEL} fail-closed"
    if FAILED_LABEL not in labels:
        return False, f"no {FAILED_LABEL} label on the PR now; eligible immediately"
    try:
        markers = _failed_head_marker_events(repo, number)
    except Exception as exc:  # fail closed on unknown marker state
        return True, f"could not read the {FAILED_LABEL} failed-head markers ({exc}); holding fail-closed until the label is removed"
    if not markers:
        return True, (f"{FAILED_LABEL} label present with no recorded failed-head marker (legacy label); holding fail-closed until the label is removed")
    try:
        head_sha = _pr_head_sha(repo, number)
    except Exception as exc:  # fail closed on unknown current head
        return True, f"could not read the PR head ({exc}); holding {FAILED_LABEL} fail-closed"
    normalized_head = head_sha.strip().lower()
    failed_head = markers[-1].strip().lower()
    if failed_head == normalized_head:
        return True, (f"{FAILED_LABEL} label holds failed head {head_sha[:12]}; ineligible until a new head is pushed or the label is removed")
    return False, f"head changed from failed head {failed_head[:12]} to {head_sha[:12]}; eligible for re-admission"


def _validate_head_token(head_sha: str) -> str:
    """Validate and return a safe head-revision token for a marker."""
    token = head_sha.strip() if isinstance(head_sha, str) else ""
    if not _HEAD_TOKEN_RE.fullmatch(token):
        raise ValueError("head SHA must be a non-empty alphanumeric revision token")
    return token


def format_failed_head_marker(head_sha: str) -> str:
    """Return the durable ``merge-queue-failed-head`` marker for ``head_sha``."""
    token = _validate_head_token(head_sha)
    return f"{FAILED_HEAD_MARKER_PREFIX}{token} -->"


def render_failed_head_marker_body(head_sha: str) -> str:
    """Return the marker comment body tying the failed label to one head.

    Carries only the head SHA and fixed explanatory text - never a token,
    credential or other secret.
    """
    token = _validate_head_token(head_sha)
    marker = format_failed_head_marker(token)
    message = f"This PR head `{token}` is the revision held by the `{FAILED_LABEL}` label. Admission holds this exact revision while the label remains; push a new commit (a different head) or remove the label to release it."
    return "\n".join(
        [
            marker,
            f"**Merge train: `{FAILED_LABEL}` failed revision recorded**",
            "",
            message,
        ]
    )


def record_failed_head_marker(repo: str, number: int, head_sha: str | None = None) -> str:
    """Record the PR head for ``merge-queue-failed`` as a durable marker comment.

    Resolves the PR's current head when ``head_sha`` is omitted. Posts a bot
    comment carrying ``<!-- merge-queue-failed-head:<sha> -->`` and returns the
    recorded head. The body carries only the head SHA (no secrets), and posting
    uses ``gh`` argv (never a shell). Raises on any failure so the workflow can
    warn; a label applied without a marker is held fail-closed by admission.
    """
    validate_repo(repo)
    resolved = _pr_head_sha(repo, number) if head_sha is None else _validate_head_token(head_sha)
    body = render_failed_head_marker_body(resolved)
    _run(["gh", "pr", "comment", str(number), "--repo", repo, "--body", body], check=True)
    return resolved


def _halve_marker_events(repo: str, number: int) -> list[str]:
    """Return the ``created_at`` of every ``merge-train-halve`` PR comment.

    Raises on a read error so the caller can fail open.
    """
    jq_filter = f'.[] | select(.body | contains("{HALVE_MARKER}")) | .created_at'
    out = _run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/issues/{number}/comments?per_page=100",
            "--jq",
            jq_filter,
        ],
        check=True,
    )
    return [s for s in (line.strip() for line in out.splitlines()) if s]


def deferred_by_halve(repo: str, number: int, now: dt.datetime) -> tuple[bool, str]:
    """Return (deferred, note) for the batch-halve one-hour deferral.

    The failure triage posts ``HALVE_MARKER`` on the newer half of a batch that
    failed twice. While that comment is less than an hour old the PR is deferred,
    exactly like the hold label, so the older half validates on its own. After the
    window it is eligible again.

    Fails OPEN (returns False) on any read error: the worst case is a redundant
    validation, never a stuck PR.
    """
    try:
        stamps = _halve_marker_events(repo, number)
    except Exception as exc:  # fail open by design
        return False, f"could not read the PR comments ({exc}); admitting (fail open)"
    parsed = [t for t in (_parse_ts(s) for s in stamps) if t is not None]
    if not parsed:
        return False, "no batch-halve marker on the PR"
    latest = max(parsed)
    age = (now - latest).total_seconds()
    if age < DROP_WINDOW_SECONDS:
        return True, f"deferred by the previous batch halve {int(age // 60)}m ago (within the 1h window)"
    return False, f"batch-halve marker is {int(age // 60)}m old (outside the 1h window)"


def resolve_known_failing_ttl_minutes(raw: str | None) -> int:
    """Return the known-failing TTL in minutes (default 120).

    Reads the same ``TRAIN_FINGERPRINT_TTL_MINUTES`` repository variable the build
    guard uses. Anything not a positive integer (unset, blank, non-numeric, zero,
    negative) is reported and falls back to the default rather than failing
    admission - the TTL is the bounded liveness escape, never a reason to stall.
    """
    if raw is None or not raw.strip():
        return DEFAULT_KNOWN_FAILING_TTL_MINUTES
    try:
        value = int(raw.strip())
    except ValueError:
        print(f"::warning::{KNOWN_FAILING_TTL_ENV}={raw!r} is not an integer; using the default {DEFAULT_KNOWN_FAILING_TTL_MINUTES}.")
        return DEFAULT_KNOWN_FAILING_TTL_MINUTES
    if value < 1:
        print(f"::warning::{KNOWN_FAILING_TTL_ENV}={value} is not positive; using the default {DEFAULT_KNOWN_FAILING_TTL_MINUTES}.")
        return DEFAULT_KNOWN_FAILING_TTL_MINUTES
    return value


def resolve_base_sha(repo_root: Path) -> str:
    """Resolve main's SHA the way the build records ``base_sha``.

    Prefers ``origin/main`` (what ``merge_train_build.py`` records) and falls
    back to ``HEAD`` (the main checkout). Raises when neither resolves, so the
    caller can fail open rather than key a composition on an invented base.
    """
    for ref in ("origin/main", "HEAD"):
        proc = subprocess.run(
            ["git", "rev-parse", ref],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise RuntimeError("could not resolve origin/main or HEAD")


def _bot_comment(comment: Any) -> dict[str, Any] | None:
    """Return a workflow-bot comment as ``{body, created_at}``, else None."""
    if not isinstance(comment, dict):
        return None
    user = comment.get("user")
    if not isinstance(user, dict) or user.get("login") != "github-actions[bot]":
        return None
    return {"body": comment.get("body"), "created_at": comment.get("created_at")}


def _pr_bot_comments(repo: str, number: int) -> list[dict[str, Any]]:
    """Return the workflow-bot comments on a PR as ``{body, created_at}``.

    Only ``github-actions[bot]`` comments are accepted as recorded state, the
    same filter the build guard applies: a human comment can never plant a
    recorded failure. Raises on any read/parse failure so the caller can fail
    open (a redundant validation, never an invented block).
    """
    out = _run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/issues/{number}/comments?per_page=100",
        ],
        check=True,
    )
    if not out.strip():
        raise RuntimeError("gh api returned an empty response")
    pages = json.loads(out)
    if not isinstance(pages, list):
        raise RuntimeError("gh api returned no comment pages")
    comments: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, list):
            raise RuntimeError("gh api returned a malformed comment page")
        for comment in page:
            bot_comment = _bot_comment(comment)
            if bot_comment is not None:
                comments.append(bot_comment)
    return comments


def candidate_composition_inputs(
    admitted: Sequence[dict],
    *,
    repo_root: Path,
    assets: Sequence[str] | None = None,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute the pre-build inputs fingerprint for an ordered candidate batch.

    The key is the existing fingerprint key: base SHA (origin/main), the ordered
    pinned source heads (admission order, each admitted record's ``head_sha``),
    the validation workflow/script asset hashes and the observed environment.
    A new push, a moved main, a config/asset change or an environment change
    yields a different fingerprint and therefore re-admits the composition.
    """
    heads: list[list[Any]] = []
    for record in admitted:
        number = int(record["number"])
        sha = str(record.get("head_sha") or "").strip()
        if not sha:
            raise ValueError(f"admitted PR #{number} carries no head_sha")
        heads.append([number, sha])
    base_sha = resolve_base_sha(repo_root)
    helpers = _load_fingerprint_helpers()
    return helpers.composition_fingerprint(
        base_sha=base_sha,
        heads=heads,
        repo_root=repo_root,
        assets=assets,
        environment=environment,
    )


def _composition_label(parked: Sequence[dict]) -> str:
    numbers = [f"#{int(record['number'])}" for record in parked]
    if len(numbers) == 1:
        return f"single PR {numbers[0]}"
    return "PRs " + ", ".join(numbers)


def _post_park_comments(
    repo: str,
    parked: Sequence[dict],
    comments_by_pr: dict[int, list[dict[str, Any]]],
    *,
    inputs_fingerprint: str,
    recorded_epoch: int,
    reason: str,
    ttl_minutes: int,
) -> None:
    """Post one durable park notice per PR, idempotently per failure cycle.

    The notice carries a marker keyed to the composition's inputs fingerprint AND
    the recorded failure-marker epoch of the park cycle, so a repeat admission
    pass within the same cycle (or a run after a crash) never posts it twice,
    while a new failure cycle (a fresh failure marker after TTL expiry) posts a
    fresh notice instead of being suppressed by the previous cycle's comment.
    Best effort: the manifest already records the park if a comment fails.
    """
    helpers = _load_fingerprint_helpers()
    marker = helpers.te.format_park_marker(inputs_fingerprint, recorded_epoch)
    run_url = _run_url()
    composition = _composition_label(parked)
    for record in parked:
        number = int(record["number"])
        if helpers.te.has_park_marker(comments_by_pr.get(number, []), inputs_fingerprint, recorded_epoch):
            print(f"  PR #{number}: already carries the known-failing park notice for this composition cycle (idempotent).")
            continue
        lines = [
            marker,
            "**Merge train: parked (unchanged composition already recorded as failing)**",
            "",
            f"This exact train composition ({composition}) has already failed validation with reliable test-level evidence: {reason}.",
            "",
            "It is not re-validated while its inputs are unchanged. **No hold label is applied, no penalty is applied, and this PR stays open.** This is not a determination that any PR is at fault.",
            "",
            f"Re-admitted automatically when an input changes - a new push to any PR in the composition (new head SHA), `main` moving, a change to the validation workflow/config, the recorded failure marker being removed, or the TTL ({ttl_minutes}m) expiring.",
        ]
        if run_url:
            lines.extend(["", f"Train run: {run_url}"])
        try:
            _run(["gh", "pr", "comment", str(number), "--repo", repo, "--body", "\n".join(lines)], check=True)
            print(f"  PR #{number}: posted the known-failing park notice.")
        except Exception as exc:  # best effort: never fail admission for a comment
            print(f"::warning::PR #{number}: could not post the known-failing park notice ({exc}).")


def _comment_has_marker(comments: Sequence[dict[str, Any]], marker: str) -> bool:
    return any(marker in str(comment.get("body") or "") for comment in comments)


def _comment_has_fresh_marker(
    comments: Sequence[dict[str, Any]],
    marker: str,
    *,
    now: dt.datetime,
    max_age_seconds: int,
) -> bool:
    """True when a comment carries ``marker`` and is younger than the window."""
    for comment in comments:
        if marker not in str(comment.get("body") or ""):
            continue
        created = _parse_ts(str(comment.get("created_at") or ""))
        if created is None:
            continue
        if (now - created).total_seconds() < max_age_seconds:
            return True
    return False


def _post_marker_comment(
    repo: str,
    number: int,
    comments: Sequence[dict[str, Any]],
    *,
    body: str,
    marker: str,
    label: str,
    now: dt.datetime,
    fresh_within_seconds: int | None = None,
) -> bool:
    """Post a marker comment unless this PR already carries a live marker.

    Permanent markers (the retry counters) dedupe on mere presence. A marker
    that encodes a deferral window (the one-hour batch-halve marker) must still
    be live to suppress a fresh post, otherwise a stale marker would leave the
    PR un-deferred on the next admission pass.
    """
    already = _comment_has_marker(comments, marker) if fresh_within_seconds is None else _comment_has_fresh_marker(comments, marker, now=now, max_age_seconds=fresh_within_seconds)
    if already:
        print(f"  PR #{number}: already carries the {label} marker; not posting it again.")
        return False
    try:
        _run(["gh", "pr", "comment", str(number), "--repo", repo, "--body", body], check=True)
        print(f"  PR #{number}: recorded {label}.")
        return True
    except Exception as exc:  # best effort: the park itself does not depend on the marker
        print(f"::warning::PR #{number}: could not record {label} ({exc}).")
        return False


def _advance_repeat_failure_progression(
    repo: str,
    parked: Sequence[dict],
    comments_by_pr: dict[int, list[dict[str, Any]]],
    *,
    now: dt.datetime,
) -> None:
    """Mirror the triage's blocked-path retry/halve progression for a parked batch.

    A parked composition did NOT run validation this pass, just like the build
    guard's blocked path: it is a repeat of the recorded failure. The triage's
    blocked pass therefore counts retry markers and halves the newer half of a
    multi-PR batch after the second failure. Admission parking replaces that
    blocked pass before build, so it performs the same idempotent progression:

    * any admitted PR missing retry:1 -> record retry:1 on the batch (a crash
      between recording the failure fingerprint and the retry markers recovers
      here; the next pass halves);
    * every admitted PR carrying retry:1 -> record retry:2 and, for a multi-PR
      batch, post the one-hour ``merge-train-halve`` deferral on the newer half.

    The single-PR case has no newer half (halving keeps the oldest half, which is
    the same PR), so it is parked explicitly instead of re-selected unchanged.
    """
    total = len(parked)
    if total == 0:
        return
    retried = sum(1 for record in parked if _comment_has_marker(comments_by_pr.get(int(record["number"]), []), RETRY_ONE_MARKER))
    if retried < total:
        for record in parked:
            number = int(record["number"])
            _post_marker_comment(repo, number, comments_by_pr.get(number, []), body=RETRY_ONE_MARKER, marker=RETRY_ONE_MARKER, label="retry 1", now=now)
        return
    for record in parked:
        number = int(record["number"])
        _post_marker_comment(repo, number, comments_by_pr.get(number, []), body=RETRY_TWO_MARKER, marker=RETRY_TWO_MARKER, label="retry 2", now=now)
    if total <= 1:
        return
    keep = (total + 1) // 2
    newer = list(parked[keep:])
    if not newer:
        newer = list(parked)
    run_url = _run_url()
    for record in newer:
        number = int(record["number"])
        lines = [
            HALVE_MARKER,
            "This PR is in the newer half of a batch whose identical known-failing composition was not re-validated this pass. It is deferred for one hour so the older half proceeds on its own; no hold label is applied and the PR stays open.",
        ]
        if run_url:
            lines.extend(["", f"**Train run:** {run_url}"])
        _post_marker_comment(
            repo,
            number,
            comments_by_pr.get(number, []),
            body="\n".join(lines),
            marker=HALVE_MARKER,
            label="the batch-halve marker",
            now=now,
            fresh_within_seconds=DROP_WINDOW_SECONDS,
        )


def park_known_failing_composition(
    repo: str,
    manifest: dict,
    *,
    now: dt.datetime,
    repo_root: Path | None = None,
    ttl_minutes: int | None = None,
    assets: Sequence[str] | None = None,
    environment: dict[str, str] | None = None,
) -> dict:
    """Park the admitted batch when its exact composition is recorded as failing.

    Consults the recorded failure-fingerprint markers (bot comments on the
    admitted PRs) for the candidate composition BEFORE the build spends a full
    validation. When an unchanged composition carries an active recorded failure
    the batch is not admitted: every PR is moved to ``skipped`` (parked), a clear
    notice is posted once per PR, and NO hold label or penalty is applied.

    This also handles the single-PR case: halving keeps the oldest half, which
    for one PR is the same PR, so without this a single-PR composition fails
    forever. A changed input (new push, main moving, asset/config change), TTL
    expiry, or an operator removing the marker re-admits it.

    Conservative on unreadable state: if the composition key cannot be computed
    (missing head SHA, git failure, missing asset, absent head_sha) or a PR's
    comments cannot be read, the manifest is returned UNCHANGED with a warning -
    never an invented block or skip. A nomination does not override this gate
    (it is a validation-evidence gate, not a selection deferral); the operator
    escape is clearing the recorded marker or waiting for an input change / TTL.
    """
    admitted = list(manifest.get("admitted") or [])
    if not admitted:
        return manifest
    root = Path.cwd() if repo_root is None else repo_root
    ttl = DEFAULT_KNOWN_FAILING_TTL_MINUTES if ttl_minutes is None else ttl_minutes
    try:
        composition = candidate_composition_inputs(
            admitted,
            repo_root=root,
            assets=assets,
            environment=environment,
        )
    except Exception as exc:  # fail open: a redundant validation, never a stuck PR
        print(f"::warning::Could not compute the candidate composition fingerprint for the known-failing check ({exc}); continuing without it (fail open).")
        return manifest
    inputs_fingerprint = str(composition["inputs_fingerprint"])
    comments_by_pr: dict[int, list[dict[str, Any]]] = {}
    for record in admitted:
        number = int(record["number"])
        try:
            comments_by_pr[number] = _pr_bot_comments(repo, number)
        except Exception as exc:  # fail open: never invent a block/skip on unreadable state
            print(f"::warning::Could not read PR #{number} comments for the known-failing check ({exc}); continuing without it (fail open).")
            return manifest
    all_comments = [comment for comments in comments_by_pr.values() for comment in comments]
    helpers = _load_fingerprint_helpers()
    decision = helpers.te.check_known_failing_guard(
        inputs_fingerprint,
        all_comments,
        ttl_minutes=ttl,
        now_epoch=int(now.timestamp()),
    )
    if not decision.get("blocked"):
        return manifest
    recorded_epoch = int(decision["recorded_epoch"])
    reason = str(decision.get("reason") or "unchanged known-failing composition")
    parked: list[dict] = [
        {
            **record,
            "parked_known_failing": True,
            "detail": f"parked: unchanged composition recorded as failing ({reason}); no full validation spent, no hold label, no penalty",
        }
        for record in admitted
    ]
    updated = {
        **manifest,
        "admitted": [],
        "skipped": [*(manifest.get("skipped") or []), *parked],
        "parked_known_failing": [
            {
                "number": int(record["number"]),
                "inputs_fingerprint": inputs_fingerprint,
                "reason": reason,
            }
            for record in admitted
        ],
    }
    _post_park_comments(
        repo,
        parked,
        comments_by_pr,
        inputs_fingerprint=inputs_fingerprint,
        recorded_epoch=recorded_epoch,
        reason=reason,
        ttl_minutes=ttl,
    )
    _advance_repeat_failure_progression(repo, parked, comments_by_pr, now=now)
    print(f"Parked the unchanged known-failing composition ({_composition_label(parked)}): {reason}. No full validation will be spent.")
    return updated


def same_repo_ok(repo: str, number: int) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        tmp = fh.name
    try:
        pr_json = _run(["gh", "api", f"repos/{repo}/pulls/{number}"], check=True)
        Path(tmp).write_text(pr_json, encoding="utf-8")
        out = _run(["python3", ".github/scripts/same-repo-author-guard.py", tmp, repo]).strip()
        verdict, _, reason = out.partition("|")
        return verdict == "ok", reason
    except Exception as exc:  # fail closed: skip the PR
        return False, f"author guard could not run ({exc})"
    finally:
        with contextlib.suppress(OSError):
            Path(tmp).unlink()


def approval_covers_head(repo: str, number: int) -> tuple[bool, str]:
    """Apply the merge step's approval guard: an APPROVED review must exist.

    A later push does NOT clear the approval (the guard ignores the commit list);
    a later CHANGES_REQUESTED is caught by the separate reviewDecision gate in
    ``evaluate`` and again at merge time. Fails CLOSED: an unverifiable PR is
    not admitted, so it cannot take a train slot it would be skipped from."""
    try:
        pages = {kind: _run(["gh", "api", "--paginate", f"repos/{repo}/pulls/{number}/{kind}?per_page=100"], check=True) for kind in ("reviews", "commits")}
        verdict, reason = approve_guard.decide(
            approve_guard.parse_concatenated(pages["reviews"]),
            approve_guard.parse_concatenated(pages["commits"]),
        )
    except Exception as exc:  # fail closed: skip the PR
        return False, f"could not verify the approval ({exc})"
    return verdict == "ok", reason


def fast_tier_state(branch: str, head_sha: str) -> tuple[str, str]:
    """Return (state, detail) where state is one of: green, waiting, failed.

    Pinned to head_sha: a run for an older commit never counts for this head."""
    if not head_sha:
        return "waiting", "head SHA unresolved"
    try:
        runs_raw = _gh_json(
            [
                "run",
                "list",
                "--branch",
                branch,
                "--workflow",
                FAST_TIER_WORKFLOW,
                "--commit",
                head_sha,
                "--limit",
                "5",
                "--json",
                "conclusion,status,headSha",
            ]
        )
    except Exception as exc:
        return "waiting", f"could not read fast-tier runs ({exc})"
    if not isinstance(runs_raw, list):
        return "waiting", "no fast-tier runs returned"
    # ``_gh_json`` returns ``object``; the isinstance guard above proves list
    # shape, and the comprehension keeps only the dict entries it iterates.
    raw_runs = cast(list[object], runs_raw)
    runs: list[dict[str, object]] = [r for r in raw_runs if isinstance(r, dict)]
    matching = [r for r in runs if r.get("headSha") == head_sha]
    if not matching:
        return "waiting", f"no fast-tier run for head {head_sha[:12]}"
    run = matching[0]
    conclusion = run.get("conclusion")
    if conclusion == "success":
        return "green", "fast tier green at head"
    if conclusion in (None, "", "null") or run.get("status") in (
        "in_progress",
        "queued",
        "pending",
        "requested",
        "waiting",
    ):
        return "waiting", f"fast tier {conclusion or run.get('status') or 'pending'}"
    return "failed", f"fast tier conclusion {conclusion}"


def _label_skip_reason(labels: set) -> str | None:
    """Return why a PR carrying these labels is not a train candidate, or None.

    Hold and hotfix labels are enforced HERE as well as in the eligibility gate:
    the gate only decides whether ANY PR is worth a train, so without this a
    held PR could still be admitted on a tick another PR makes eligible. Share
    the label constants from the eligibility gate so the two can never drift.
    """
    if eligibility.HOTFIX_LABEL in labels:
        return "carries the hotfix label (a hotfix is not a train candidate)"
    if labels & eligibility.HELD_LABELS:
        return "carries a hold label (manual-delivery / Branch Fixer escalation)"
    return None


def _nominated(number: int, nominated: Sequence[int] | None) -> bool:
    """Return True when ``number`` was explicitly named in this run's nomination.

    The single scoping predicate: an override (label gate or selection deferral)
    applies only to the PRs the operator named, never to the whole run.
    """
    return bool(nominated) and number in nominated


def _nominated_override(number: int, labels: set, nominated: Sequence[int] | None) -> list[str]:
    """Return the skip labels a nomination overrides for this PR, or [].

    FAR-3032: a nomination is the operator's explicit escape hatch for a held or
    hotfix PR, so it overrides the hold/hotfix skip for the PRs it NAMES and no
    others. This helper covers ONLY the label gate; a nominated PR still has to
    pass every other admission gate (approval covers the head, fast tier green at
    the head) and the full train validation. ``evaluate`` separately overrides
    the selection deferrals (the merge-queue-failed failed-revision hold and the
    batch-halve deferral) for a nominated PR via ``_deferral_override`` - see
    there for that override, not here.
    """
    if not _nominated(number, nominated):
        return []
    return sorted(label for label in labels if label in eligibility.SKIP_LABELS)


def _review_skip_reason(detail: dict) -> str | None:
    """Return why a PR's review state blocks admission, or None when approved.

    Requires an APPROVED review decision and at least one APPROVED review from a
    trusted approver, matching the branch-protection review rule.
    """
    if detail.get("reviewDecision") != "APPROVED":
        return f"reviewDecision is '{detail.get('reviewDecision')}'"
    approvers = {(r.get("author") or {}).get("login") for r in (detail.get("reviews") or []) if r.get("state") == "APPROVED"}
    if not (approvers & APPROVER_LOGINS):
        return f"no APPROVED review from {'/'.join(sorted(APPROVER_LOGINS))}"
    return None


def _deferral_override(
    number: int,
    nominated: Sequence[int] | None,
    overrides: list[str] | None,
    active: bool,
    note: str,
    description: str,
) -> tuple[str, str] | None:
    """Apply a selection-deferral gate under the nomination escape hatch.

    Returns a ``("skip", note)`` tuple when ``active`` and the PR was not
    nominated, else ``None`` so evaluation continues. A nomination overrides the
    deferral: the human-readable ``description`` is appended to ``overrides``
    (when an accumulator was supplied) for the audit trail, and ``None`` is
    returned.
    """
    if not active:
        return None
    if not _nominated(number, nominated):
        return "skip", note
    if overrides is not None:
        overrides.append(f"{description} ({note})")
    return None


def _batch_state_skip(
    pr: dict,
    *,
    number: int,
    labels: set[str],
    state: dict[str, Any] | None,
) -> tuple[str, str] | None:
    if state is None:
        return None
    batch_state = _load_batch_state()
    head_ref = pr.get("headRefName")
    head_sha = pr.get("headRefOid")
    try:
        exclusion = batch_state.exclusion_reason(
            state,
            number=number,
            head_sha=head_sha if isinstance(head_sha, str) and head_sha else None,
            head_ref=head_ref if isinstance(head_ref, str) and head_ref else None,
            labels=labels,
        )
    except batch_state.BatchStateError as exc:
        return "skip", f"durable batch state could not be validated (fail closed): {exc}"
    if exclusion is not None:
        return "skip", f"excluded by durable batch state: {exclusion}"
    return None


def _deferral_skip(
    repo: str,
    number: int,
    now: dt.datetime,
    nominated: Sequence[int] | None,
    overrides: list[str] | None,
) -> tuple[str, str] | None:
    dropped, drop_note = dropped_within_hour(repo, number, now)
    skip = _deferral_override(number, nominated, overrides, dropped, drop_note, "the merge-queue-failed hold")
    if skip is not None:
        return skip
    halved, halve_note = deferred_by_halve(repo, number, now)
    return _deferral_override(number, nominated, overrides, halved, halve_note, "the batch-halve deferral")


def _fast_tier_verdict(pr: dict, detail: dict) -> tuple[str, str]:
    head_sha = detail.get("headRefOid") or ""
    fast_state, ft_detail = fast_tier_state(pr.get("headRefName", ""), head_sha)
    if fast_state == "waiting":
        return "waiting", ft_detail
    if fast_state == "failed":
        return "skip", ft_detail
    return "admit", "approved and fast-tier green at head"


def evaluate(
    repo: str,
    pr: dict,
    now: dt.datetime,
    nominated: Sequence[int] | None = None,
    overrides: list[str] | None = None,
    state: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return (state, detail) for one PR: state is admit | waiting | skip.

    ``nominated`` is the OPT-IN nominated PR set (FAR-3024). Naming a PR
    overrides the hold/hotfix skip (the FAR-3032 escape hatch) and the
    ``merge-queue-failed`` failed-revision hold / batch-halve deferral (FAR-3035)
    for that PR only; every other gate below still applies, so a nomination
    overrides SELECTION, never VALIDATION.

    ``overrides`` is an optional accumulator: when a nomination overrode a
    selection deferral for this PR, a human-readable descriptor is appended so
    the caller can record it in the audit trail (``override_deferrals``). The
    label override is derived separately by ``_nominated_override`` and needs no
    accumulator.

    ``state`` is the optional durable batch-state manifest (FAR-3470). When
    supplied, reserved sources, landed revisions and batch-artefact PRs are
    excluded authoritatively here (not only in the eligibility gate), and a
    malformed state fails closed.
    """
    number = int(pr["number"])
    labels = {lbl.get("name") for lbl in (pr.get("labels") or [])}

    state_skip = _batch_state_skip(pr, number=number, labels=labels, state=state)
    if state_skip is not None:
        return state_skip

    if pr.get("baseRefName") != "main":
        return "skip", f"base branch '{pr.get('baseRefName')}' is not main"

    label_skip = _label_skip_reason(labels)
    if label_skip is not None and not _nominated_override(number, labels, nominated):
        return "skip", label_skip

    ok, reason = same_repo_ok(repo, number)
    if not ok:
        return "skip", f"same-repo author gate: {reason}"

    detail = _gh_json(["pr", "view", str(number), "--json", "reviews,reviewDecision,headRefOid"])
    if not isinstance(detail, dict):
        return "waiting", "could not read review/head detail"
    review_skip = _review_skip_reason(detail)
    if review_skip is not None:
        return "waiting", review_skip

    covered, guard_note = approval_covers_head(repo, number)
    if not covered:
        print(f"::warning::PR #{number} is NOT admitted to the train - approval check: {guard_note}")
        return "skip", f"approval does not cover the head: {guard_note}"

    # FAR-3035: a nomination also overrides the selection deferrals (the
    # FAILED_LABEL failed-revision hold and the batch-halve deferral) for the
    # PRs it names. Both are SELECTION deferrals, not validation: a nominated PR
    # that spent a slot on a failed train still runs the full validation,
    # head-pin and tree-equality gates below and in the build. A PR nobody
    # nominated stays held until its head changes or the label is removed.
    deferral_skip = _deferral_skip(repo, number, now, nominated, overrides)
    if deferral_skip is not None:
        return deferral_skip

    return _fast_tier_verdict(pr, detail)


def _select_nominated(
    eligible: list[dict],
    waiting: list[dict],
    skipped: list[dict],
    nominated: list[int],
    batch_size: int,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Select the nominated admissible PRs, in the nominated order.

    Returns ``(admitted, deferred, unmatched)``:

    - ``admitted``: the nominated PRs that admission found admissible (present in
      ``eligible``), in the operator's order, capped at ``batch_size``.
    - ``deferred``: nominated-and-admissible PRs beyond the cap; the rest of the
      nominated set is deferred to the next run (same blast radius as today).
    - ``unmatched``: nominated numbers that are not open/evaluable PRs. Nominated
      PRs that ARE open but not admissible are already reported in ``waiting`` /
      ``skipped`` by the caller, so they are not duplicated here.
    """
    admitted_by_number = {int(record["number"]): record for record in eligible}
    evaluated_numbers = {int(record["number"]) for record in (*waiting, *skipped) if "number" in record}
    admitted: list[dict] = []
    deferred: list[dict] = []
    unmatched: list[dict] = []
    for number in nominated:
        record = admitted_by_number.get(number)
        if record is None:
            if number not in evaluated_numbers:
                unmatched.append({"number": number, "title": "", "head_ref": "", "detail": "nominated but not an open PR (or not evaluable)"})
            continue
        if len(admitted) < batch_size:
            admitted.append(record)
        else:
            deferred.append({**record, "detail": f"nominated; waiting for the next run (batch of {batch_size}); was: {record.get('detail', '')}"})
    return admitted, deferred, unmatched


def compose_manifest(
    repo: str,
    eligible: list[dict],
    waiting: list[dict],
    skipped: list[dict],
    batch_size: int = DEFAULT_BATCH_SIZE,
    nominated: list[int] | None = None,
) -> dict:
    """Build the train manifest.

    With no nomination this admits the oldest ``batch_size`` eligible PRs
    (today's behaviour, unchanged). ``eligible`` is in creation order (the caller
    sorts open PRs by ``createdAt``), so ``eligible[:batch_size]`` is the oldest
    eligible approved batch. Any further eligible PR becomes ``waiting`` with a
    note that it was deferred to the next run, and is counted in
    ``deferred_count`` so the caller can chain the next run immediately. A
    deferred PR's original detail is preserved.

    With a non-empty ``nominated`` list (FAR-3024) it admits exactly the
    nominated PRs that are admissible, in the nominated order, capped at
    ``batch_size``; the admissible remainder is deferred and reported the same
    way. Nomination changes ONLY which approved PRs are selected - every
    authoritative admission gate (fast-tier green at head, an APPROVED review,
    not held, not hotfix) still applies, because only PRs admission already
    marked eligible are selectable.
    """
    if nominated:
        admitted, deferred, unmatched = _select_nominated(eligible, waiting, skipped, nominated, batch_size)
        return {
            "repo": repo,
            "admitted": admitted,
            "waiting": [*waiting, *deferred],
            "skipped": [*skipped, *unmatched],
            "eligible_count": len(eligible),
            "deferred_count": len(deferred),
            "batch_size": batch_size,
            "nominated": nominated,
        }
    admitted = eligible[:batch_size]
    deferred = [{**record, "detail": f"eligible; waiting for the next run (batch of {batch_size}); was: {record.get('detail', '')}"} for record in eligible[batch_size:]]
    return {
        "repo": repo,
        "admitted": admitted,
        "waiting": [*waiting, *deferred],
        "skipped": skipped,
        "eligible_count": len(eligible),
        "deferred_count": len(deferred),
        "batch_size": batch_size,
    }


def _record_for_pr(
    repo: str,
    pr: dict,
    now: dt.datetime,
    nominated: Sequence[int] | None,
    state: dict[str, Any] | None = None,
) -> tuple[str, dict]:
    """Evaluate one PR and return its ``(state, record)`` with audit fields attached.

    An admitted record carries the head SHA read at admission (``head_sha``) so
    the build can detect a head that moved before composition (FAR-3032), and -
    when a nomination overrode a hold/hotfix label or a selection deferral -
    ``nominated_override`` / ``override_labels`` / ``override_deferrals`` so the
    override is auditable (FAR-3032, FAR-3035).
    """
    number = int(pr["number"])
    labels = {lbl.get("name") for lbl in (pr.get("labels") or [])}
    deferral_overrides: list[str] = []
    try:
        if state is None:
            state_verdict, detail = evaluate(repo, pr, now, nominated=nominated, overrides=deferral_overrides)
        else:
            state_verdict, detail = evaluate(repo, pr, now, nominated=nominated, overrides=deferral_overrides, state=state)
    except Exception as exc:  # one PR never fails the pass
        state_verdict, detail = "skip", f"error evaluating PR: {exc}"
    record = {
        "number": number,
        "title": pr.get("title", ""),
        "head_ref": pr.get("headRefName", ""),
        "detail": detail,
    }
    if state_verdict != "admit":
        return state_verdict, record
    record["head_sha"] = pr.get("headRefOid") or ""
    overridden_labels = _nominated_override(number, labels, nominated)
    if not (overridden_labels or deferral_overrides):
        return state_verdict, record
    record["nominated_override"] = True
    record["override_labels"] = overridden_labels
    if deferral_overrides:
        record["override_deferrals"] = deferral_overrides
    overridden = [*overridden_labels, *deferral_overrides]
    record["detail"] = f"nominated override of {', '.join(overridden)}; {detail}"
    return state_verdict, record


def _collect_records(
    repo: str,
    prs: list[dict],
    now: dt.datetime,
    nominated: Sequence[int] | None = None,
    state: dict[str, Any] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Evaluate each open PR, printing its verdict and bucketing the record.

    One PR's evaluation error never fails the whole pass: it is recorded as a
    skip carrying the error text. Ordering follows ``prs`` (already sorted by
    ``createdAt``).
    """
    eligible: list[dict] = []
    waiting: list[dict] = []
    skipped: list[dict] = []
    for pr in prs:
        state_verdict, record = _record_for_pr(repo, pr, now, nominated, state)
        if state_verdict == "admit":
            eligible.append(record)
            print(f"  ADMIT  #{record['number']} {record['title']} -- {record['detail']}")
        elif state_verdict == "waiting":
            waiting.append(record)
            print(f"  wait   #{record['number']} -- {record['detail']}")
        else:
            skipped.append(record)
            print(f"  skip   #{record['number']} -- {record['detail']}")
    return eligible, waiting, skipped


#: Marker on the audit comment a nominated override posts, so the override is
#: greppable on the PR (FAR-3032).
NOMINATED_OVERRIDE_MARKER = "<!-- merge-train-nominated-override -->"


def _run_url() -> str:
    """The run URL for the audit comment, or "" outside Actions."""
    server = os.environ.get("GITHUB_SERVER_URL", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def _override_summary(record: dict) -> str:
    """Return a human-readable, semicolon-joined description of the override.

    Covers both classes of nomination override - the hold/hotfix label skip
    (FAR-3032) and the selection deferrals (FAR-3035) - so one audit
    message explains either or both.
    """
    reasons: list[str] = []
    labels = record.get("override_labels") or []
    if labels:
        reasons.append(f"it carries `{', '.join(labels)}`")
    reasons.extend(str(item) for item in (record.get("override_deferrals") or []))
    return "; ".join(reasons)


def post_nominated_override_audit(repo: str, admitted: list[dict]) -> list[int]:
    """Record the nominated-override audit for every PR it admitted.

    FAR-3032 / FAR-3035: a nominated run may admit a PR the normal gates would
    skip or defer (a held/hotfix PR, or one held by the ``merge-queue-failed``
    failed-revision hold / batch-halve deferral), and an override
    must never be invisible. Each overridden PR gets a durable comment, and the
    run gets a ``::notice::`` annotation plus a step-summary line (the run note).
    Best effort: a failed comment is reported loudly and never fails admission,
    because the override is also recorded in the manifest artifact the workflow
    uploads.
    """
    overridden: list[int] = []
    run_url = _run_url()
    for record in admitted:
        if not record.get("nominated_override"):
            continue
        number = int(record["number"])
        summary = _override_summary(record)
        overridden.append(number)
        print(f"::notice::PR #{number} admitted to the merge train by a NOMINATED OVERRIDE: {summary}. Full validation and the head-pin/tree-equality gates still apply.")
        lines = [
            NOMINATED_OVERRIDE_MARKER,
            "**Merge train: admitted by a nominated override**",
            "",
            f"This PR would normally be kept out of the merge train: {summary}. It was nominated explicitly for this run, so that SELECTION skip/deferral was overridden.",
            "",
            "It still runs the full train validation, and the head-pin and pre-merge tree-equality gates still apply.",
        ]
        if run_url:
            lines.extend(["", f"Train run: {run_url}"])
        try:
            _run(["gh", "pr", "comment", str(number), "--repo", repo, "--body", "\n".join(lines)], check=True)
        except Exception as exc:  # best effort: never fail admission for a comment
            print(f"::warning::PR #{number}: could not post the nominated-override audit comment ({exc}).")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if overridden and summary_path:
        listed = ", ".join(f"#{number}" for number in overridden)
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write("## Merge train: nominated override\n\n")
            fh.write(f"This run was nominated, so the selection skip/deferral was overridden for {listed}.\n\n")
            fh.write("Each PR still runs the full train validation, and the head-pin and pre-merge tree-equality gates still apply.\n")
    return overridden


def _open_prs() -> list[dict] | None:
    """List the open PRs sorted by creation time, or None when the read fails."""
    try:
        prs = _gh_json(
            [
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                "number,title,headRefName,headRefOid,baseRefName,createdAt,labels",
            ]
        )
    except Exception as exc:
        print(f"::error::could not list open PRs: {exc}", file=sys.stderr)
        return None
    if not isinstance(prs, list):
        return []
    return sorted(prs, key=lambda p: p.get("createdAt") or "")


def _report_nominated_failure(nominated: Sequence[int], manifest: dict) -> None:
    """Report a nominated run that admitted none of its nominated PRs."""
    listed = ", ".join(f"#{number}" for number in nominated)
    parked = manifest.get("parked_known_failing") or []
    if parked:
        parked_listed = ", ".join(f"#{item['number']}" for item in parked)
        print(
            f"::error::none of the nominated PR(s) ({listed}) are admissible to the merge train; {parked_listed} parked as an unchanged known-failing composition (clear the recorded failure marker, change an input, or wait for the TTL). Refusing to fall back to auto-selection.",
            file=sys.stderr,
        )
        return
    print(
        f"::error::none of the nominated PR(s) ({listed}) are admissible to the merge train; refusing to fall back to auto-selection.",
        file=sys.stderr,
    )


def _report_admission(
    manifest: dict,
    *,
    eligible: Sequence[dict],
    waiting: Sequence[dict],
    nominated: Sequence[int],
    batch_size: int,
) -> None:
    """Print the operator summary of what this admission pass did."""
    admitted_numbers = [record["number"] for record in manifest["admitted"]]
    if admitted_numbers:
        listed = ", ".join(f"#{number}" for number in admitted_numbers)
        # The denominator must match the source: in nominated mode it is the
        # nominated set size, not the total eligible count (FAR-3024).
        source = "nominated" if nominated else "eligible"
        total = len(nominated) if nominated else len(eligible)
        print(f"Admitted {len(admitted_numbers)} PR(s) ({listed}) of {total} {source} (batch size {batch_size}); {manifest['deferred_count']} deferred to the next run, {len(waiting)} waiting, {len(manifest['skipped'])} skipped.")
        return
    parked = manifest.get("parked_known_failing") or []
    if parked:
        print(f"Admitted no PR of {len(eligible)} eligible (batch size {batch_size}): the selected composition is parked as an unchanged known-failing composition ({len(parked)} PR(s)); no full validation spent, no hold label applied. {len(waiting)} waiting, {len(manifest['skipped'])} skipped.")
        return
    print(f"Admitted no PR of {len(eligible)} eligible (batch size {batch_size}); {len(waiting)} waiting, {len(manifest['skipped'])} skipped.")


def _record_failed_head_cli(argv: Sequence[str]) -> int:
    """CLI: record the failed-head marker for a ``merge-queue-failed`` label.

    Invoked by the workflow immediately after it applies the label. Writes only
    the head SHA marker (never a secret) and exits non-zero on failure so the
    workflow can warn; admission holds a markerless label fail-closed.
    """
    parser = argparse.ArgumentParser(prog="merge_train_admit.py record-failed-head")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head-sha", default="")
    args = parser.parse_args(list(argv))
    if not args.repo:
        print("::error::GITHUB_REPOSITORY is empty; cannot record the failed-head marker.", file=sys.stderr)
        return 1
    try:
        repo = validate_repo(args.repo)
        resolved = record_failed_head_marker(repo, args.pr, args.head_sha or None)
    except Exception as exc:
        print(f"::warning::PR #{args.pr}: could not record the {FAILED_LABEL} failed-head marker ({exc}).", file=sys.stderr)
        return 1
    print(f"PR #{args.pr}: recorded the {FAILED_LABEL} failed-head marker for {resolved}.")
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "record-failed-head":
        return _record_failed_head_cli(argv[1:])
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="manifest JSON output path")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--repo-root", default=".", help="repository root (for the known-failing composition key)")
    parser.add_argument(
        "--state",
        default=os.environ.get("BATCH_STATE_PATH", ""),
        help="optional durable batch-state manifest JSON (FAR-3470); reserved/landed/artefact PRs are excluded",
    )
    args = parser.parse_args()

    if not args.repo:
        print("::error::GITHUB_REPOSITORY is empty; cannot collect PRs.", file=sys.stderr)
        return 1
    repo = validate_repo(args.repo)
    out_path = resolve_within(args.out, (Path.cwd(), Path(tempfile.gettempdir())))

    state: dict[str, Any] | None = None
    if args.state:
        batch_state = _load_batch_state()
        try:
            state = batch_state.load_manifest(args.state)
        except (batch_state.BatchStateError, OSError, ValueError) as exc:
            print(f"::error::could not read durable batch state at {args.state}: {exc}", file=sys.stderr)
            return 1

    # Parse the OPT-IN nomination up front so a malformed value fails before any
    # per-PR reads. Empty/absent means auto-selection (today's behaviour).
    nominated = parse_nominated_prs(os.environ.get(NOMINATED_PRS_ENV))

    now = _utc_now()
    prs = _open_prs()
    if prs is None:
        return 1

    eligible, waiting, skipped = _collect_records(repo, prs, now, nominated, state=state)

    batch_size = resolve_batch_size(os.environ.get("TRAIN_BATCH_SIZE"))
    manifest = compose_manifest(repo, eligible, waiting, skipped, batch_size, nominated)
    # FAR-3468: consult the recorded known-failing state for the candidate
    # composition BEFORE build spends a full validation. An unchanged recorded
    # failure parks the batch (no hold label, no penalty); a changed input, TTL
    # expiry or a cleared record re-admits it.
    manifest = park_known_failing_composition(
        repo,
        manifest,
        now=now,
        repo_root=Path(args.repo_root),
        ttl_minutes=resolve_known_failing_ttl_minutes(os.environ.get(KNOWN_FAILING_TTL_ENV)),
    )
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)

    # FAR-3032 / FAR-3035: a nominated override of a hold/hotfix label or a
    # selection deferral is audited on the PR and in the run. Runs for the
    # admitted set only, so an empty nomination (auto-selection) posts nothing.
    post_nominated_override_audit(repo, manifest["admitted"])

    if nominated and not manifest["admitted"]:
        # A nomination is an explicit operator intent: never silently fall back to
        # auto-selection when none of the nominated PRs are admissible (FAR-3024).
        _report_nominated_failure(nominated, manifest)
        return 1
    _report_admission(manifest, eligible=eligible, waiting=waiting, nominated=nominated, batch_size=batch_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
