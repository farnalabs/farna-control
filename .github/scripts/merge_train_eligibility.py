#!/usr/bin/env python3
"""Cheap merge-train eligibility gate (the first, seconds-long decision).

The merge-queue workflow fires on a two-hourly schedule AND on event-driven
``repository_dispatch`` (PR approval, the merge-queue watchdog, and the train's
own self-chain). Before this gate, every such tick ran ``freeze-gate`` ->
``event-gate`` -> ``admit`` and then, only if admission found something, the
heavy train (build -> validate -> merge). An idle tick was cheap-ish but still
paid for admission's per-PR GitHub reads; an approval whose checks were red or
pending could still reach the train.

This gate answers ONE question in seconds: **is there at least one open PR the
train could act on right now?** If not, every heavy job is gated off and the
tick costs seconds. It is deliberately coarse and conservative - it only decides
"definitely nothing to do" vs "maybe something, let the train decide". It never
merges, labels, comments, or mutates anything.

Eligibility (all must hold for at least one PR):
  * the PR is open and not a draft;
  * ``reviewDecision`` is ``APPROVED``;
  * the fast-tier workflow ("CI: Fast Validation") looks green in the PR's
    ``statusCheckRollup``. This is a CHEAP PROXY, not admission's authoritative
    criterion: admission re-reads the fast tier with ``gh run list --commit
    <head>`` + ``fast_tier_state`` (pinned to the head SHA). The two read the
    same underlying checks, but the rollup can lag a run, so a disagreement here
    can at worst launch a train that admission then finds nothing to admit -
    WASTED, never incorrect (admission is always the gate that admits). We
    deliberately narrow to the fast tier rather than requiring every rollup
    entry: a pending/failing NON-required check would otherwise strand an
    admittable PR forever. The merge queue's own ``merge-gate/verified`` /
    ``merge-train/validated`` statuses are ignored (the former is posted only at
    merge time; the latter on ``main``);
  * it carries none of ``SKIP_LABELS`` - the ``HELD_LABELS`` (a human is driving
    it, or the Branch Fixer escalated it) or the ``hotfix`` label (a hotfix is
    not a train candidate, per admission). Skipping hotfix here too stops a
    hotfix-only PR launching a train that admits nothing.

Fails LOUD (non-zero exit + ``::error::``) when the PR list cannot be read: a
transient API error must never be read as "nothing to do" and silently strand
approved work. The next scheduled tick retries.

Outputs (written to ``$GITHUB_OUTPUT``): ``eligible=true|false``,
``eligible_count=<n>`` and ``nominated=true|false``. Exits 0 for both the
eligible and the not-eligible case.

An OPT-IN nominated PR set (``NOMINATED_PRS``, FAR-3024) overrides the verdict to
``eligible=true`` so the train runs and admission can decide, even when this
cheap auto-check finds nothing. Nomination changes only whether the train runs;
admission remains the authoritative gate. Presence is decided by
``parse_nominated_prs`` (the single nomination parser), so an empty or
commas-only value is treated exactly like an absent one.

An UNRESOLVED durable batch (active, uncertain or parked, FAR-3470) also forces
the train to run: reconciliation lives in the admit job, and the sources held by
those batches are excluded by the same batch state, so without this override a
crash between reserve and outcome would leave every source ineligible and
reconcile would never observe the landing or release the reservations.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

#: The workflow whose green-at-head state admission actually requires. Keeping
#: the eligibility gate on the same signal (rather than the whole rollup) means a
#: non-required check that is pending or failing can never make an otherwise
#: admittable PR look ineligible forever.
FAST_TIER_WORKFLOW = "CI: Fast Validation"

#: The merge queue's own commit statuses. ``merge-gate/verified`` is a required
#: check posted only immediately before ``gh pr merge``; ``merge-train/validated``
#: is posted on ``main``. Neither can be a precondition for running the queue.
EXCLUDED_CHECKS = frozenset({"merge-gate/verified", "merge-train/validated"})

#: Check-run conclusions / commit-status states that count as "passing".
PASSING = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})

#: Labels that hold a PR out of the train (a human is driving it, or the Branch
#: Fixer could not resolve it).
HELD_LABELS = frozenset({"manual-delivery", "cant-autofix"})

#: A hotfix is not a merge-train candidate (admission skips it); excluding it
#: here too stops a hotfix-only PR from launching a train that admits nothing.
HOTFIX_LABEL = "hotfix"

#: Every label that makes a PR ineligible for the train, shared with admission so
#: the gate and admission cannot drift on which labels are skipped.
SKIP_LABELS = HELD_LABELS | frozenset({HOTFIX_LABEL})

#: Optional durable batch-state manifest path (FAR-3470). When set, PRs that
#: are reserved, landed (same revision) or batch artefacts are excluded by the
#: same predicate admission uses; unreadable/malformed state fails closed.
STATE_PATH_ENV = "BATCH_STATE_PATH"

_batch_state_module: Any | None = None


def _load_batch_state() -> Any:
    """Load the sibling batch_state module once (its name is not importable)."""
    global _batch_state_module
    if _batch_state_module is None:
        path = Path(__file__).with_name("batch_state.py")
        loader = SourceFileLoader("batch_state_eligibility", str(path))
        module = module_from_spec(spec_from_loader("batch_state_eligibility", loader))
        loader.exec_module(module)
        _batch_state_module = module
    return _batch_state_module


def load_batch_state(path: str) -> dict[str, Any]:
    """Load and validate the durable batch-state manifest (raises on bad state)."""
    module = _load_batch_state()
    state: dict[str, Any] = module.load_manifest(path)
    return state


def _gh_json(*args: str) -> object:
    """Run ``gh`` with JSON output; raise on a non-zero exit (fail loud)."""
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip()[:500]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else []


def _status_context_passing(entry: dict) -> bool:
    """True when a StatusContext entry's state is one of the passing states."""
    return str(entry.get("state") or "").upper() in PASSING


def _check_run_passing(entry: dict) -> bool:
    """True when a CheckRun entry is completed with a passing conclusion."""
    status = str(entry.get("status") or "").upper()
    conclusion = str(entry.get("conclusion") or "").upper()
    return status == "COMPLETED" and conclusion in PASSING


def _entry_passing(entry: object) -> bool:
    """True when a single rollup entry is passing, or is one to ignore."""
    if not isinstance(entry, dict):
        return True
    name = str(entry.get("context") or entry.get("name") or "")
    if name in EXCLUDED_CHECKS:
        return True
    # A StatusContext carries a ``state``; a CheckRun carries status+conclusion.
    if "state" in entry or entry.get("__typename") == "StatusContext":
        return _status_context_passing(entry)
    return _check_run_passing(entry)


def checks_all_passing(rollup: object) -> bool:
    """True when the fast-tier workflow's checks are completed and passing.

    Aligned with the merge train's admission criterion (``fast_tier_state``): a
    PR is admitted once its fast-tier workflow is green at the head SHA, NOT on
    every check/status in ``statusCheckRollup``. Narrowing to the fast tier stops
    an unrelated non-required check that is pending or failing from making an
    otherwise-admittable PR look ineligible forever.

    An absent rollup, or one with no fast-tier entries, is NOT passing: the fast
    tier has not reported yet (or is not a check-run workflow here), so the PR is
    not ready. ``EXCLUDED_CHECKS`` are ignored even if they appear.
    """
    if not isinstance(rollup, list) or not rollup:
        return False
    fast_tier = [entry for entry in rollup if isinstance(entry, dict) and str(entry.get("workflowName") or "") == FAST_TIER_WORKFLOW]
    if not fast_tier:
        return False
    return all(_entry_passing(entry) for entry in fast_tier)


def _label_names(labels: object) -> set[str]:
    return {str(lbl.get("name")) for lbl in (labels or []) if isinstance(lbl, dict) and lbl.get("name")}


def is_held(labels: object) -> bool:
    """True when a PR carries a hold label (manual-delivery / escalation)."""
    return bool(_label_names(labels) & HELD_LABELS)


def is_skipped(labels: object) -> bool:
    """True when a label makes the PR ineligible for the train.

    Covers the hold labels AND the hotfix label admission also skips, from the
    shared ``SKIP_LABELS`` set so the gate and admission cannot drift.
    """
    return bool(_label_names(labels) & SKIP_LABELS)


def parse_nominated_prs(raw: str | None) -> list[int]:
    """Parse the OPT-IN nominated PR set into an ordered, de-duplicated list.

    ``NOMINATED_PRS`` is a comma-separated list of PR numbers (FAR-3024). Empty,
    absent, or commas-only (e.g. ``","``) returns ``[]`` - auto-selection, exactly
    today's behaviour. Each token must be a positive integer; a malformed token
    fails LOUD rather than silently dropping part of an operator's nomination,
    because a typo must never select a different set than the operator asked for.
    Duplicates are removed preserving first-occurrence order so a repeated number
    cannot be admitted (and squash-merged) twice.

    This is the ONE nomination parser: the eligibility gate, admission and the
    event-gate presence check all defer to it so they cannot drift on what counts
    as "a nomination is present".
    """
    if raw is None or not raw.strip():
        return []
    numbers: list[int] = []
    seen: set[int] = set()
    for token in raw.split(","):
        text = token.strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            raise SystemExit(f"::error::NOMINATED_PRS contains a non-numeric entry {text!r}; expected comma-separated PR numbers.") from None
        if number < 1:
            raise SystemExit(f"::error::NOMINATED_PRS contains a non-positive entry {number}; expected comma-separated PR numbers.")
        if number in seen:
            continue
        seen.add(number)
        numbers.append(number)
    return numbers


def batch_exclusion_reason(pr: dict, state: object) -> str | None:
    """Why durable batch state excludes this PR, or None when admissible."""
    module = _load_batch_state()
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    head_ref = pr.get("headRefName")
    head_sha = pr.get("headRefOid")
    reason: str | None = module.exclusion_reason(
        state,
        number=number,
        head_sha=head_sha if isinstance(head_sha, str) and head_sha else None,
        head_ref=head_ref if isinstance(head_ref, str) and head_ref else None,
        labels=_label_names(pr.get("labels")),
    )
    return reason


def has_unresolved_batches(state: dict[str, Any] | None) -> bool:
    """True when the durable batch manifest holds an unresolved batch."""
    if state is None:
        return False
    return bool(_load_batch_state().has_unresolved_batches(state))


def _is_eligible_pr(pr: object, state: object | None) -> bool:
    if not isinstance(pr, dict):
        return False
    if pr.get("isDraft") or pr.get("reviewDecision") != "APPROVED":
        return False
    if is_skipped(pr.get("labels")):
        return False
    if not checks_all_passing(pr.get("statusCheckRollup")):
        return False
    return state is None or batch_exclusion_reason(pr, state) is None


def eligible_pr_numbers(prs: object, *, state: object | None = None) -> list[int]:
    """Return the numbers of open PRs eligible for the train.

    When ``state`` is supplied, a PR reserved by an unresolved batch, a landed
    revision, or a batch-artefact PR is excluded before it can launch a train.
    """
    if not isinstance(prs, list):
        return []
    return [pr["number"] for pr in prs if _is_eligible_pr(pr, state) and isinstance(pr.get("number"), int)]


def _pr_list_args(repo: str) -> list[str]:
    args = [
        "pr",
        "list",
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        "number,isDraft,reviewDecision,labels,statusCheckRollup,headRefName,headRefOid",
    ]
    # Use the same explicit ``--repo`` admission passes rather than relying on
    # gh's cwd inference (this script runs from a checkout, but being explicit
    # keeps the read pinned to the workflow's repository).
    if repo:
        args[2:2] = ["--repo", repo]
    return args


def _load_state_from_env() -> tuple[bool, dict[str, Any] | None]:
    state_path = os.environ.get(STATE_PATH_ENV, "").strip()
    if not state_path:
        return True, None
    module = _load_batch_state()
    try:
        return True, load_batch_state(state_path)
    except (module.BatchStateError, OSError, ValueError) as exc:  # fail loud: unknown/partial batch state fails closed
        print(f"::error::merge-train eligibility gate could not read the durable batch state at {state_path}: {exc}", file=sys.stderr)
        return False, None


def _write_github_output(
    eligible: list[int],
    nomination_present: bool,
    unresolved_batches: bool = False,
) -> bool:
    run_eligible = nomination_present or unresolved_batches or bool(eligible)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as fh:
            fh.write(f"eligible={'true' if run_eligible else 'false'}\n")
            fh.write(f"eligible_count={len(eligible)}\n")
            fh.write(f"nominated={'true' if nomination_present else 'false'}\n")
            fh.write(f"unresolved_batches={'true' if unresolved_batches else 'false'}\n")
    return run_eligible


def _print_summary(
    eligible: list[int],
    open_count: int,
    nominated_raw: str,
    nomination_present: bool,
    unresolved_batches: bool = False,
) -> None:
    listed = ", ".join(f"#{n}" for n in eligible)
    print(f"Eligibility gate: {len(eligible)} eligible PR(s) of {open_count} open{(' - ' + listed) if listed else ''}.")
    if nomination_present:
        print(f"Nominated run present (NOMINATED_PRS={nominated_raw}) - running the train so admission decides, regardless of the auto-check.")
    if unresolved_batches:
        print("Durable batch state has unresolved batches - running the train so admission can reconcile them, regardless of the auto-check.")


def _write_skip_summary() -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("## Merge train: NO ELIGIBLE PR (eligibility gate)\n\n")
        fh.write("No open PR is eligible right now (none approved with the fast tier green and not held), so the merge train was skipped. This tick cost seconds, not a train.\n")


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    # An OPT-IN nominated PR set (FAR-3024). This gate is deliberately coarse and
    # must never block an operator's nomination: when one is present the train
    # runs so the authoritative admission gate can decide, even if this cheap
    # auto-check finds nothing. Empty/absent keeps today's behaviour exactly.
    # Presence is decided by the shared parser, not a raw strip, so a commas-only
    # value (which parses to no PRs) does NOT force the train to run.
    nominated_raw = os.environ.get("NOMINATED_PRS", "")
    nominated = parse_nominated_prs(nominated_raw)
    state_ok, state = _load_state_from_env()
    if not state_ok:
        return 1
    try:
        prs = _gh_json(*_pr_list_args(repo))
    except Exception as exc:  # fail loud: never read an API error as "nothing to do"
        print(f"::error::merge-train eligibility gate could not list open PRs: {exc}", file=sys.stderr)
        return 1

    eligible = eligible_pr_numbers(prs, state=state)
    open_count = len(prs) if isinstance(prs, list) else 0
    nomination_present = bool(nominated)
    unresolved_batches = has_unresolved_batches(state)
    # A nomination or an unresolved durable batch forces the train to run; the
    # auto-check stays advisory only.
    run_eligible = _write_github_output(eligible, nomination_present, unresolved_batches)
    _print_summary(eligible, open_count, nominated_raw, nomination_present, unresolved_batches)
    if not run_eligible:
        _write_skip_summary()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
