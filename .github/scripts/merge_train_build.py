#!/usr/bin/env python3
"""Merge-train build.

Given the train manifest written by merge_train_admit.py, this builds the train
branch from the base branch, squash-merges the admitted PR (the manifest admits
exactly one), runs the uv.lock freshness check and the migration-heads hard gate,
and writes a state JSON for the merge job.

One PR per run makes the composition trivial: the train branch is `main` plus
that single PR, so a validation failure is the PR's failure with nothing to
bisect. The migration-heads logic is still the gate that can EXCLUDE the PR (a
PR that would create multiple Alembic heads must not land), after which the
branch is `main` alone and nothing validates or merges.

This is the workflow's ONLY merge path: the legacy `queue` job was deleted, so the
migration-heads / lock logic here is the single implementation (it no longer
duplicates an inline copy).

Head pinning and the pre-merge tree gate (FAR-3032)
===================================================

A train validates exactly one commit per PR, and it must merge exactly that
commit. Two things make that true:

* **Head pinning.** For every accepted PR the build records the head SHA it
  actually composed (`validated_heads` in the state JSON). It also refuses a PR
  whose head moved between admission and composition (the manifest carries the
  head read at admission), so the train never validates one commit and merges
  another. The merge job re-reads each PR's head and refuses to merge any PR
  whose head differs from the recorded validated one.
* **Pre-merge tree equality.** `--verify-composed-tree` recomposes the base plus
  the recorded validated heads on a scratch branch and requires the result to be
  byte-for-byte the validated train tree BEFORE anything merges. The merge job
  runs it as a gate, and it is FAIL-CLOSED: a recompose failure, a composed-vs-
  validated tree mismatch, and the pin/head/base refusals all refuse the merge.
  FAR-3048 makes the recompose deterministic by resetting and cleaning the
  merge job's workspace first, so a leftover/untracked/modified file cannot make
  a `git merge --squash` refuse and be misreported as "PR #N no longer composes
  onto the train base" (FAR-3041 had downgraded those two cases to advisory
  only to unblock that deadlock; this re-enables them now the cause is fixed).

  FAR-3068 makes every composition path run under the merge-bot committer
  identity (`merge_squash`). `git merge --squash` needs a committer identity for
  a NON-fast-forward merge but not for a fast-forward one, so a checkout with no
  configured identity refused every PR whose branch had diverged from main while
  accepting a fast-forwardable one - and the build job's `Configure git` step hid
  it because only the merge job's pre-merge gate ran without an identity. The
  gate now reproduces the build for every admitted PR, and a failed git command
  echoes its captured stderr/stdout instead of being swallowed behind a generic
  refusal message.

Exit code: 0 when the branch is ready to validate, 1 when the build failed. The
state file is written on BOTH the success and the failure path so the merge job
can triage a failed build.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

MIG_DIR = "backend/src/farna/db/migrations/versions"
MAX_DROP_ROUNDS = 3
#: The base ref the train branch is built from and diffed against.
ORIGIN_MAIN = "origin/main"
#: Scratch branch the pre-merge tree gate recomposes on (never pushed).
COMPOSE_CHECK_BRANCH = "merge-train-compose-check"


def resolve_within(raw_path: str, bases: Sequence[Path]) -> Path:
    """Resolve ``raw_path`` and require it to sit inside one of ``bases``.

    Raises ``SystemExit`` for anything that escapes the allowed directories
    (e.g. ``../escape``), so a manifest/output path cannot be read or written
    outside the workspace / process temp dir.
    """
    resolved = Path(raw_path).resolve()
    for base in bases:
        if resolved.is_relative_to(base.resolve()):
            return resolved
    allowed = ", ".join(str(base) for base in bases)
    raise SystemExit(f"::error::refusing path {raw_path!r}: outside {allowed}")


def _bot_identity() -> tuple[str, str]:
    """The merge-bot (name, email), read from the workflow-level env.

    ``MERGE_BOT_GIT_NAME`` / ``MERGE_BOT_GIT_EMAIL`` are defined once in
    merge-queue.yml; the fallbacks keep local/test runs working when unset.
    """
    return (
        os.environ.get("MERGE_BOT_GIT_NAME", "modulo-merge-bot"),
        os.environ.get("MERGE_BOT_GIT_EMAIL", "bot@modulo.run"),
    )


def _identity_env() -> dict[str, str]:
    """The environment for a git call that must not depend on the checkout's config.

    FAR-3068: ``git merge --squash`` of a NON-fast-forward merge needs a
    committer identity (git prepares the squash message via
    ``git_committer_info``) while a fast-forward merge does not. So a checkout
    with no ``user.name``/``user.email`` refuses every PR that has diverged from
    main and accepts one that is still fast-forwardable - which is exactly the
    split the merge job's pre-merge gate showed (four diverged PRs refused, one
    fast-forwardable PR passed), because only the build job runs a
    ``Configure git`` step. Supplying the identity in the environment makes every
    composition path identical and independent of ambient git config.
    """
    name, email = _bot_identity()
    return {**os.environ, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def _report_git_failure(args: Sequence[str], proc: subprocess.CompletedProcess[str], *, as_error: bool) -> None:
    """Echo a failed git command and its captured output into the job log.

    FAR-3068: the pre-merge gate reported "PR #N no longer composes onto the
    train base" for four runs while the real cause (a missing committer
    identity) sat in a captured-and-discarded stderr. Nothing that fails is
    silent now.
    """
    header = f"git {' '.join(args)} failed with exit code {proc.returncode}"
    print(f"::error::{header}" if as_error else header)
    for label, text in (("stderr", proc.stderr), ("stdout", proc.stdout)):
        for line in (text or "").splitlines():
            print(f"  {label}: {line}")


def _git_failure_detail(proc: subprocess.CompletedProcess[str]) -> str:
    """One-line summary of a failed git call: its stderr, else its stdout."""
    text = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    return text.splitlines()[-1].strip() if text else ""


def git(
    *args: str,
    cwd: str | None = None,
    check: bool = False,
    report: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git, capturing output.

    ``report`` (and ``check``) echo the command and its captured stderr/stdout
    when it exits non-zero. Probe calls whose non-zero exit is a legitimate
    answer (``rev-parse --verify -q``, ``cat-file -e``, ``diff --cached
    --quiet``, ``merge --abort``) leave ``report`` off so the log stays signal.
    """
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=env)
    if proc.returncode != 0 and (report or check):
        _report_git_failure(args, proc, as_error=check)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, ["git", *args], output=proc.stdout, stderr=proc.stderr)
    return proc


def merge_squash(ref: str, cwd: str) -> subprocess.CompletedProcess[str]:
    """Squash-merge ``ref`` under the merge-bot identity.

    The build and the pre-merge recompose both compose through this helper, so
    the two sequences cannot drift apart again (FAR-3068).

    A NON-fast-forward ``git merge --squash`` needs a committer identity, so the
    identity is supplied BOTH explicitly to this invocation (``-c user.name`` /
    ``-c user.email``, the same mechanism ``commit_squash`` uses) and in the
    environment (``_identity_env``). That makes the composition self-sufficient
    regardless of the checkout's git config or which job runs it (FAR-3064): the
    object IDs of the composition are unaffected, so the recompose still
    reproduces the build tree exactly.
    """
    name, email = _bot_identity()
    return git(
        "-c",
        f"user.name={name}",
        "-c",
        f"user.email={email}",
        "merge",
        "--squash",
        ref,
        cwd=cwd,
        report=True,
        env=_identity_env(),
    )


def run(argv: list[str], cwd: str, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def _record_base_sha(state: dict, repo_root: str) -> str:
    """Record the SHA the train branch is cut from into ``state["base_sha"]``.

    The merge job refuses to land a train whose recorded base no longer equals
    ``origin/main``, and proves the landed tree against the validated one, so the
    base must be captured from the exact commit ``checkout -B`` uses, after the
    fetch that precedes it."""
    state["base_sha"] = git("rev-parse", ORIGIN_MAIN, cwd=repo_root, check=True).stdout.strip()
    return state["base_sha"]


def commit_squash(message: str, cwd: str) -> None:
    # Read the bot identity from the workflow-level env (MERGE_BOT_GIT_NAME /
    # MERGE_BOT_GIT_EMAIL, defined once in merge-queue.yml) so the train commit
    # author matches the queue job. The fallbacks keep local/test runs working
    # when those variables are unset.
    name, email = _bot_identity()
    git(
        "-c",
        f"user.name={name}",
        "-c",
        f"user.email={email}",
        "commit",
        "-q",
        "-m",
        message,
        cwd=cwd,
        check=True,
    )


def mig_first_literal(content: str, field: str) -> str:
    """First string literal of a module-level `revision` / `down_revision`
    assignment. Handles a type annotation and both quote styles; tuple form
    returns the first parent; `None` returns ''."""
    pat = re.compile(r"^[ \t]*" + re.escape(field) + r"(\s*:[^=]*)?\s*=\s*(.*)$", re.MULTILINE)
    m = pat.search(content)
    if not m:
        return ""
    value = m.group(2)
    dq = re.search(r'"([^"]*)"', value)
    if dq:
        return dq.group(1)
    sq = re.search(r"'([^']*)'", value)
    if sq:
        return sq.group(1)
    return ""


def main_migration_graph(repo_root: str) -> tuple[dict[str, str], str | None, str]:
    """Return (prefix_holder, main_head, problem). prefix_holder maps a numeric
    prefix to its basename on the base branch; main_head is the single childless
    revision or None when the graph is not a clean single chain."""
    holder: dict[str, str] = {}
    ls = git("ls-tree", "--name-only", ORIGIN_MAIN, "--", f"{MIG_DIR}/", cwd=repo_root)
    files = [f for f in ls.stdout.splitlines() if f.endswith(".py")]
    for path in files:
        base = Path(path).name
        prefix = base.split("_", 1)[0]
        if prefix:
            holder[prefix] = base

    seen: dict[str, str] = {}
    has_child: dict[str, int] = {}
    problem = ""
    for path in files:
        content = git("show", f"{ORIGIN_MAIN}:{path}", cwd=repo_root).stdout
        if not content:
            problem = f"could not read {path} from main"
            break
        rev = mig_first_literal(content, "revision")
        if not rev:
            problem = f"{path} on main has no parseable revision"
            break
        if rev in seen:
            problem = f"revision {rev} is defined by more than one file on main"
            break
        down = mig_first_literal(content, "down_revision")
        seen[rev] = path
        if down:
            has_child[down] = 1
    if problem:
        return holder, None, problem
    heads = [rev for rev in seen if rev not in has_child]
    if len(heads) == 1:
        return holder, heads[0], ""
    return holder, None, f"main's migration graph has {len(heads)} head(s), not exactly 1"


def pr_diff_status(repo_root: str, num: int) -> list[tuple[str, str, str]]:
    """`git diff --name-status origin/main...pr-N -- MIG_DIR` as (status, path, extra)."""
    proc = git("diff", "--name-status", f"{ORIGIN_MAIN}...pr-{num}", "--", MIG_DIR, cwd=repo_root)
    out: list[tuple[str, str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            out.append((status, parts[1], parts[2]))
        elif len(parts) >= 2:
            out.append((status, parts[1], ""))
    return out


def _effective_prefix(
    prefix: str,
    prefix_holder: dict[str, str],
    staged_claim: dict[str, str],
    staged_release: dict[str, str],
) -> str:
    """The basename currently holding ``prefix``, honouring staged claims/releases."""
    if prefix in staged_claim:
        return staged_claim[prefix]
    if prefix in prefix_holder:
        if prefix in staged_release and staged_release[prefix] == prefix_holder[prefix]:
            return ""
        return prefix_holder[prefix]
    return ""


def _release_prefix(staged_release: dict[str, str], base: str) -> None:
    """Record that ``base`` frees its numeric prefix (a delete, or a rename source)."""
    if base:
        staged_release[base.split("_", 1)[0]] = base


def _claim_or_report(
    prefix: str,
    base: str,
    message_template: str,
    prefix_holder: dict[str, str],
    staged_claim: dict[str, str],
    staged_release: dict[str, str],
) -> str | None:
    """Claim ``prefix`` for ``base``, or return a collision line.

    A collision is reported (with ``{holder}`` substituted) when the prefix is
    already held by a different basename; otherwise ``base`` is staged as the
    prefix's holder and ``None`` is returned.
    """
    holder = _effective_prefix(prefix, prefix_holder, staged_claim, staged_release)
    if holder and holder != base:
        return message_template.format(holder=holder)
    staged_claim[prefix] = base
    return None


def _rename_collision(
    num: int,
    path: str,
    extra: str,
    prefix_holder: dict[str, str],
    staged_claim: dict[str, str],
    staged_release: dict[str, str],
) -> str | None:
    """Stage a rename entry (release its source prefix, claim its target)."""
    _release_prefix(staged_release, Path(path).name)
    new_base = Path(extra or "").name
    new_prefix = new_base.split("_", 1)[0] if new_base else ""
    if not new_prefix:
        return None
    template = f"PR #{num}: renames onto {new_base}, prefix {new_prefix} is already held by {{holder}}"
    return _claim_or_report(new_prefix, new_base, template, prefix_holder, staged_claim, staged_release)


def _add_collision(
    num: int,
    path: str,
    prefix_holder: dict[str, str],
    staged_claim: dict[str, str],
    staged_release: dict[str, str],
) -> str | None:
    """Stage an add entry (claim its numeric prefix) and report any collision."""
    base = Path(path).name
    prefix = base.split("_", 1)[0] if base else ""
    if not prefix:
        return None
    template = f"PR #{num}: adds {base}, numeric prefix {prefix} is already held by {{holder}}"
    return _claim_or_report(prefix, base, template, prefix_holder, staged_claim, staged_release)


def _prefix_collisions(
    num: int,
    diff: list[tuple[str, str, str]],
    prefix_holder: dict[str, str],
) -> tuple[bool, list[str], dict[str, str], dict[str, str]]:
    """Detect numeric-prefix collisions across a PR's migration diff.

    Returns (collides, detail_lines, staged_claim, staged_release); the caller
    applies the staged maps only when it accepts the PR.

    Two passes: stage every release (a delete, or a rename's source) BEFORE any
    claim. `git diff --name-status` orders by path, so a same-prefix replace
    emits the add (``A 0100_new.py``) *before* the delete (``D 0100_old.py``);
    a single pass would see main's old file still holding the prefix and
    falsely report a collision. Releasing first makes an add-then-delete and a
    delete-then-add see the same released state.
    """
    detail: list[str] = []
    staged_claim: dict[str, str] = {}
    staged_release: dict[str, str] = {}

    # Pass 1: releases only, so a prefix this PR's own diff frees is free to
    # claim in pass 2 regardless of git's path ordering.
    for status, path, _extra in diff:
        if status == "D" or status.startswith("R"):
            _release_prefix(staged_release, Path(path).name)

    # Pass 2: claims only.
    for status, path, extra in diff:
        if status.startswith("R"):
            message = _rename_collision(num, path, extra, prefix_holder, staged_claim, staged_release)
        elif status == "D":
            message = None
        else:
            message = _add_collision(num, path, prefix_holder, staged_claim, staged_release)
        if message:
            detail.append(message)
    return bool(detail), detail, staged_claim, staged_release


def _newly_added_migration_path(repo_root: str, status: str, path: str, extra: str) -> str:
    """The migration path a diff entry ADDS under MIG_DIR, or '' if none.

    An add is the new path; a rename is the new path unless its old path is an
    existing migration on main (which means it is a move, not a new file)."""
    if status == "A":
        new_path = path
    elif status.startswith("R"):
        new_path = extra or ""
        if path.startswith(MIG_DIR + "/") and (git("cat-file", "-e", f"{ORIGIN_MAIN}:{path}", cwd=repo_root).returncode == 0):
            return ""
    else:
        return ""
    if not new_path or not new_path.startswith(MIG_DIR + "/"):
        return ""
    return new_path


def _parse_added_migrations(
    repo_root: str,
    num: int,
    diff: list[tuple[str, str, str]],
    main_head: str,
) -> tuple[dict[str, str], dict[str, str], list[str], list[str]]:
    """Parse the migrations a PR ADDS into (added_rev, added_down, order, detail).

    ``detail`` carries a line per added migration whose ``revision`` could not be
    parsed (a collision the caller must surface)."""
    added_rev: dict[str, str] = {}
    added_down: dict[str, str] = {}
    order: list[str] = []
    detail: list[str] = []
    for status, path, extra in diff:
        new_path = _newly_added_migration_path(repo_root, status, path, extra)
        if not new_path:
            continue
        content = git("show", f"pr-{num}:{new_path}", cwd=repo_root).stdout
        rev = mig_first_literal(content, "revision")
        if not rev:
            detail.append(f"PR #{num}: adds {Path(new_path).name} but its revision could not be parsed - cannot show it chains onto main's head '{main_head}'")
            continue
        added_rev[rev] = new_path
        added_down[rev] = mig_first_literal(content, "down_revision")
        order.append(rev)
    return added_rev, added_down, order, detail


def _chain_collision(
    num: int,
    added_rev: dict[str, str],
    added_down: dict[str, str],
    order: list[str],
    main_head: str,
) -> tuple[bool, list[str]]:
    """Check the added migrations form one chain rooted on main's head."""
    if not order:
        return False, []
    roots = [rev for rev in order if not added_down[rev] or added_down[rev] not in added_rev]
    if not roots:
        return True, [f"PR #{num}: added migrations ({', '.join(order)}) form a down_revision cycle; cannot reach main's head '{main_head}'"]
    if len(roots) > 1:
        return True, [f"PR #{num}: adds {len(roots)} independent migrations ({', '.join(roots)}) that do not chain onto each other - multiple Alembic heads"]
    first = roots[0]
    if added_down[first] != main_head:
        return True, [f"PR #{num}: adds {Path(added_rev[first]).name} with down_revision '{added_down[first]}', but main's head is '{main_head}' - a second Alembic head"]
    return False, []


def premerge_collision(
    repo_root: str,
    num: int,
    prefix_holder: dict[str, str],
    main_head: str | None,
) -> tuple[bool, list[str], dict[str, str], dict[str, str]]:
    """Per-PR pre-merge migration gate. Returns (collides, detail_lines,
    staged_claim, staged_release). The caller applies the staged maps to
    prefix_holder only when it accepts the PR."""
    diff = pr_diff_status(repo_root, num)
    collides, detail, staged_claim, staged_release = _prefix_collisions(num, diff, prefix_holder)

    # Multi-head check on what THIS PR adds (only when main's head is known).
    if main_head:
        added_rev, added_down, order, parse_detail = _parse_added_migrations(repo_root, num, diff, main_head)
        if parse_detail:
            collides = True
            detail.extend(parse_detail)
        chain_collides, chain_detail = _chain_collision(num, added_rev, added_down, order, main_head)
        collides = collides or chain_collides
        detail.extend(chain_detail)

    return collides, detail, staged_claim, staged_release


def apply_staged(
    prefix_holder: dict[str, str],
    staged_claim: dict[str, str],
    staged_release: dict[str, str],
) -> None:
    for prefix, base in staged_release.items():
        if prefix_holder.get(prefix) == base:
            prefix_holder.pop(prefix, None)
    prefix_holder.update(staged_claim)


def alembic_heads(repo_root: str) -> tuple[list[str], str]:
    proc = run(
        ["uv", "run", "--no-build", "--no-sync", "python", "-m", "alembic", "heads"],
        cwd=str(Path(repo_root) / "backend"),
    )
    text = (proc.stdout or "") + (proc.stderr or "")
    heads = []
    for line in text.splitlines():
        if "(head)" in line or "(effective head)" in line:
            token = line.strip().split(" ", 1)[0]
            if token:
                heads.append(token)
    return sorted(set(heads)), text


def rebuild_without(
    repo_root: str,
    branch: str,
    accepted_order: list[int],
    offenders: set[int],
) -> tuple[list[int], list[dict]]:
    """Recreate `branch` from origin/main, squash-merging every accepted PR not in
    offenders. Returns (remaining_accepted, new_conflicts)."""
    git("checkout", "-B", branch, ORIGIN_MAIN, cwd=repo_root, check=True)
    remaining: list[int] = []
    conflicts: list[dict] = []
    for num in accepted_order:
        if num in offenders:
            continue
        git("fetch", "origin", f"+refs/pull/{num}/head:refs/heads/pr-{num}", cwd=repo_root)
        if git("rev-parse", "--verify", "-q", f"pr-{num}", cwd=repo_root).returncode != 0:
            conflicts.append({"number": num, "reason": "PR head unavailable during rebuild"})
            continue
        merged = merge_squash(f"pr-{num}", repo_root)
        if merged.returncode != 0:
            git("merge", "--abort", cwd=repo_root)
            git("reset", "--hard", "HEAD", cwd=repo_root)
            merge_detail = _git_failure_detail(merged)
            reason = "merge conflict during rebuild"
            conflicts.append({"number": num, "reason": f"{reason}: {merge_detail}" if merge_detail else reason})
            continue
        if git("diff", "--cached", "--quiet", cwd=repo_root).returncode == 0:
            # No staged change relative to the rebuilt branch (already present).
            continue
        commit_squash(f"squash! Merge PR #{num}", repo_root)
        remaining.append(num)
    return remaining, conflicts


def _admit_prs(
    repo_root: str,
    admitted: list,
    main_head: str | None,
    prefix_holder: dict[str, str],
    state: dict,
    migration_details: list[str],
) -> list[int]:
    """Fetch and squash-merge each admitted PR in order; return the accepted order."""
    accepted_order: list[int] = []
    for pr in admitted:
        num = int(pr["number"])
        head_sha, exclude_reason = _resolve_admitted_head(repo_root, num, pr)
        if exclude_reason:
            state["excluded_prs"].append({"number": num, "reason": exclude_reason})
            continue

        collides, detail, claim, release = premerge_collision(repo_root, num, prefix_holder, main_head)
        if collides:
            state["excluded_prs"].append(
                {
                    "number": num,
                    "reason": "migration collision (would produce multiple Alembic heads)",
                }
            )
            migration_details.extend(detail)
            continue

        git("reset", "--hard", "HEAD", cwd=repo_root)
        merged = merge_squash(f"pr-{num}", repo_root)
        if merged.returncode != 0:
            git("merge", "--abort", cwd=repo_root)
            git("reset", "--hard", "HEAD", cwd=repo_root)
            merge_detail = _git_failure_detail(merged)
            reason = "merge conflict with main or an earlier PR"
            state["excluded_prs"].append({"number": num, "reason": f"{reason}: {merge_detail}" if merge_detail else reason})
            continue
        if git("diff", "--cached", "--quiet", cwd=repo_root).returncode == 0:
            # Nothing to merge (content already present). This is NOT an
            # exclusion - nothing is wrong with the PR - so it must not land in
            # `excluded_prs`. Record it in `no_changes_prs` so the merge job can
            # close it as already-landed: silently skipping it left the PR open
            # with no label, so the next run re-admitted it - a permanent
            # livelock (PR #3851, run 46595546277).
            state["no_changes_prs"].append(num)
            print(f"PR #{num}: no changes to merge (content already present) - skipped.")
            continue
        commit_squash(f"squash! Merge PR #{num}", repo_root)
        # Accepted: commit this PR's staged migration claims/releases so a later
        # PR in the train is judged against what the batch holds, and record the
        # exact head SHA this train validated (FAR-3032).
        apply_staged(prefix_holder, claim, release)
        state.setdefault("_fetched_heads", {})[num] = head_sha
        accepted_order.append(num)
        print(f"PR #{num}: squash-merged into the train branch (validated head {head_sha[:12]}).")
    return accepted_order


def _fetch_pr_head(repo_root: str, num: int) -> str:
    """Fetch ``refs/pull/<num>/head`` and return its SHA, or "" when unavailable."""
    git("fetch", "origin", f"+refs/pull/{num}/head:refs/heads/pr-{num}", cwd=repo_root)
    if git("rev-parse", "--verify", "-q", f"pr-{num}", cwd=repo_root).returncode != 0:
        return ""
    return git("rev-parse", f"pr-{num}", cwd=repo_root).stdout.strip()


def _resolve_admitted_head(repo_root: str, num: int, pr: dict) -> tuple[str, str]:
    """Return ``(head_sha, exclusion_reason)`` for an admitted PR.

    ``exclusion_reason`` is "" when the head is usable, else the reason the PR
    must be excluded from this train.

    FAR-3032: pin the commit this train validates. The manifest records the head
    read at admission; if it is no longer the head the train would compose, the
    PR is a different (unapproved) commit now - refuse it instead of validating
    one commit and merging another.
    """
    head_sha = _fetch_pr_head(repo_root, num)
    if not head_sha:
        return "", "PR head unavailable"
    admitted_head = str(pr.get("head_sha") or "")
    if admitted_head and admitted_head != head_sha:
        return head_sha, f"head moved between admission and build (admitted {admitted_head}, now {head_sha})"
    return head_sha, ""


def _record_validated_heads(repo_root: str, state: dict, accepted_order: list[int]) -> None:
    """Re-read each accepted PR's head ref so the pin matches the built branch.

    The ``pr-<num>`` refs are exactly what the train branch was composed from,
    including after a multi-head rebuild (which re-fetches them). Recording them
    here keeps the pin truthful: if a head moved while the train was being built,
    the pin follows what was actually composed, and the merge-time approve-guard
    then has to cover that head before anything lands (FAR-3032).
    """
    heads: dict[int, str] = {}
    for num in accepted_order:
        sha = git("rev-parse", f"pr-{num}", cwd=repo_root).stdout.strip()
        if sha:
            heads[num] = sha
    state["_fetched_heads"] = heads


def _composition_pin_problem(state: dict) -> str:
    """Return why the train state cannot be recomposed, or "" when it can.

    Every missing piece is a fail-closed refusal: without a base, a merged set
    and a validated head per merged PR, the validated tree cannot be reproduced
    at all, so nothing may merge.
    """
    merged = state.get("merged_prs") or []
    if not merged:
        return "train-state records no merged PRs - nothing to prove"
    if not str(state.get("base_sha") or ""):
        return "train-state records no base_sha - cannot prove the composition base"
    heads = state.get("validated_heads") or {}
    missing = [int(num) for num in merged if not heads.get(str(num))]
    if missing:
        return f"train-state records no validated head for PR(s) {missing} - cannot pin the composition"
    return ""


def _recompose_pinned_heads(repo_root: str, merged: list[int], heads: dict) -> str:
    """Squash-merge each PINNED PR head onto the current checkout.

    Returns a problem description (a moved/unavailable head, or a PR that no
    longer composes) or "" on success. A moved head is the FAR-3032 refusal: the
    commit that would land is not the commit the train validated.
    """
    for num in merged:
        expected = str(heads[str(num)])
        fetched = _fetch_pr_head(repo_root, num)
        if not fetched:
            return f"PR #{num} head is unavailable - cannot reproduce the validated composition"
        if fetched != expected:
            return f"PR #{num} head moved since the train validated it (validated {expected}, now {fetched})"
        # Mirror the build's composition exactly: reset the index/worktree to the
        # committed tree before each squash so an earlier attempt cannot leave
        # staged state that a later merge trips over.
        git("reset", "--hard", "HEAD", cwd=repo_root)
        merge_proc = merge_squash(f"pr-{num}", repo_root)
        if merge_proc.returncode != 0:
            git("merge", "--abort", cwd=repo_root)
            detail = _git_failure_detail(merge_proc)
            suffix = f" ({detail})" if detail else ""
            return f"PR #{num} no longer composes onto the train base - the validated composition is not reproducible{suffix}"
        if git("diff", "--cached", "--quiet", cwd=repo_root).returncode != 0:
            commit_squash(f"squash! Merge PR #{num}", repo_root)
    return ""


def _restore_after_compose(repo_root: str) -> None:
    """Detach the checkout back to origin/main and drop the scratch compose branch."""
    git("checkout", "--detach", ORIGIN_MAIN, cwd=repo_root)
    git("branch", "-D", COMPOSE_CHECK_BRANCH, cwd=repo_root)


def verify_composed_tree(repo_root: str, state: dict, branch: str) -> tuple[bool, str]:
    """Prove the validated train tree is reproducible from the pinned PR heads.

    FAR-3032's pre-merge gate. The train branch is `base + the validated PR
    heads`, squash-merged. This recomposes exactly that on a scratch branch and
    requires the resulting tree to be byte-for-byte the validated train tree, so
    the merge job can refuse to merge a composition that no longer reproduces
    what was validated - before anything lands, not after.

    The gate is FAIL-CLOSED for every refusal: a pin problem, a moved origin/main,
    a moved/unavailable PR head, a PR that no longer composes, and a composed-vs-
    validated tree mismatch all return ``(False, message)``.

    FAR-3048: the recompose first resets and cleans the workspace. The merge job's
    checkout can carry leftover/untracked/modified files, and such a file at a
    path a PR touches makes ``git merge --squash`` refuse with "would be
    overwritten by merge" - which previously surfaced as a spurious "PR #N no
    longer composes onto the train base" even though the build composed it fine.
    Cleaning makes the recompose independent of the merge job's workspace state,
    so it reproduces exactly what the clean build checkout produced.

    FAR-3068: every squash-merge goes through ``merge_squash``, which supplies
    the merge-bot committer identity. Without it a non-fast-forward squash merge
    is refused (``fatal: unable to auto-detect email address``) while a
    fast-forwardable one succeeds, so the gate passed or failed on whether main
    had moved since the PR branched rather than on the composition.

    Returns ``(ok, message)``.
    """
    pin_problem = _composition_pin_problem(state)
    if pin_problem:
        return False, pin_problem
    merged = [int(num) for num in state["merged_prs"]]
    heads = state.get("validated_heads") or {}
    base_sha = str(state["base_sha"])

    git("fetch", "origin", "main", cwd=repo_root)
    live_sha = git("rev-parse", ORIGIN_MAIN, cwd=repo_root).stdout.strip()
    if live_sha != base_sha:
        return False, f"origin/main moved since the train was built (recorded base {base_sha}, now {live_sha})"

    git("fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=repo_root)
    train_tree = git("rev-parse", f"origin/{branch}^{{tree}}", cwd=repo_root).stdout.strip()
    if not train_tree:
        return False, f"could not resolve the validated tree of {branch}"

    # FAR-3048: make the workspace pristine before recomposing. Drop tracked
    # changes (reset) and untracked/ignored leftovers (clean) so a stale file
    # cannot make `git merge --squash` refuse; then the checkout starts from the
    # exact tree the build composed from.
    git("reset", "--hard", "HEAD", cwd=repo_root)
    git("clean", "-fdx", cwd=repo_root)
    git("checkout", "-B", COMPOSE_CHECK_BRANCH, base_sha, cwd=repo_root, check=True)
    compose_problem = _recompose_pinned_heads(repo_root, merged, heads)
    if compose_problem:
        # Fail closed: the composition that would land is not the validated one.
        _restore_after_compose(repo_root)
        return False, compose_problem

    composed_tree = git("rev-parse", "HEAD^{tree}", cwd=repo_root).stdout.strip()
    if composed_tree != train_tree:
        # Fail closed: the recomposed tree is not the validated train tree.
        _restore_after_compose(repo_root)
        return False, f"composed tree {composed_tree} differs from the validated train tree {train_tree}"
    _restore_after_compose(repo_root)
    return True, f"composed tree {composed_tree} equals the validated train tree"


def _prs_touching_file(repo_root: str, accepted_order: list[int], head_file: str) -> list[int]:
    """Accepted PRs whose diff against main touches ``head_file``."""
    found: list[int] = []
    for cand in accepted_order:
        if git("rev-parse", "--verify", "-q", f"pr-{cand}", cwd=repo_root).returncode != 0:
            continue
        diff = git(
            "diff",
            "--name-only",
            f"{ORIGIN_MAIN}...pr-{cand}",
            "--",
            head_file,
            cwd=repo_root,
        ).stdout
        if head_file in diff.splitlines():
            found.append(cand)
    return found


def _attribute_heads(
    repo_root: str,
    branch: str,
    heads: list[str],
    accepted_order: list[int],
) -> tuple[set[int], list[str], list[str]]:
    """Attribute each train-branch head to the accepted PR(s) that introduced it.

    Returns (offenders, unattributed, detail_lines); unattributed heads are those
    not traceable to a train PR (e.g. already on main)."""
    offenders: set[int] = set()
    unattributed: list[str] = []
    details: list[str] = []
    for rev in heads:
        head_file = f"{MIG_DIR}/{rev}.py"
        if git("cat-file", "-e", f"{branch}:{head_file}", cwd=repo_root).returncode != 0:
            found = _find_migration_file_by_revision(repo_root, rev)
            if found:
                head_file = found
        if git("cat-file", "-e", f"{ORIGIN_MAIN}:{head_file}", cwd=repo_root).returncode == 0:
            continue  # already on main - not attributable to a train PR
        found_prs = _prs_touching_file(repo_root, accepted_order, head_file)
        if not found_prs:
            unattributed.append(f"{rev}({head_file})")
            continue
        for pr_num in found_prs:
            offenders.add(pr_num)
            details.append(f"PR #{pr_num}: adds {head_file} (revision '{rev}'), which branches the migration graph into multiple Alembic heads on the train branch.")
    return offenders, unattributed, details


def _choose_drop_set(
    repo_root: str,
    branch: str,
    accepted_order: list[int],
    offenders: set[int],
) -> set[int]:
    """Minimal drop: if several offenders, the single PR whose removal restores
    one head wins; otherwise drop all offenders."""
    if len(offenders) <= 1:
        return offenders
    for candidate in sorted(offenders):
        rebuild_without(repo_root, branch, accepted_order, {candidate})
        cand_heads, _ = alembic_heads(repo_root)
        if len(cand_heads) == 1:
            print(f"Minimal migration-head drop: PR #{candidate} alone restores one head.")
            return {candidate}
    return offenders


def _resolve_multi_heads(
    repo_root: str,
    branch: str,
    accepted_order: list[int],
    state: dict,
    migration_details: list[str],
) -> tuple[list[int], str]:
    """Drop and rebuild until exactly one Alembic head remains.

    Returns (accepted_order, failure_description); failure_description is "" on
    success."""
    heads, _ = alembic_heads(repo_root)
    print(f"Alembic heads on the train branch: {len(heads)} ({', '.join(heads)})")
    rounds = 0
    while len(heads) != 1:
        if rounds >= MAX_DROP_ROUNDS:
            print("::error::Could not resolve the Alembic multi-head graph.")
            return accepted_order, (f"Alembic multi-head graph could not be resolved after {MAX_DROP_ROUNDS} drop-and-rebuild rounds (heads: {', '.join(heads)})")
        rounds += 1

        offenders, unattributed, details = _attribute_heads(repo_root, branch, heads, accepted_order)
        migration_details.extend(details)
        if not offenders:
            print("::error::Multi-head graph not attributable to a train PR.")
            return accepted_order, (f"Alembic reports multiple heads but none is attributable to a train PR (unattributed: {', '.join(unattributed) or 'none'})")

        chosen = _choose_drop_set(repo_root, branch, accepted_order, offenders)
        print(f"Dropping migration-head offender(s): {sorted(chosen)}")
        for pr_num in sorted(chosen):
            state["excluded_prs"].append(
                {
                    "number": pr_num,
                    "reason": "adds a migration that branches the graph into multiple Alembic heads",
                }
            )
        accepted_order, new_conflicts = rebuild_without(repo_root, branch, accepted_order, chosen)
        state["excluded_prs"].extend(new_conflicts)
        heads, _ = alembic_heads(repo_root)
        print(f"After rebuild: {len(heads)} Alembic head(s) ({', '.join(heads)})")
    return accepted_order, ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--branch", required=True)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument(
        "--verify-composed-tree",
        action="store_true",
        help="recompose base + validated heads and require the validated train tree (the pre-merge gate)",
    )
    parser.add_argument("--state", default="", help="train state path for --verify-composed-tree (defaults to --out)")
    args = parser.parse_args()

    repo_root = str(Path(args.repo_root).resolve())
    bases = (Path(repo_root), Path(tempfile.gettempdir()))

    if args.verify_composed_tree:
        return _verify_composed_tree_mode(args, repo_root, bases)

    if not args.manifest or not args.out:
        parser.error("--manifest and --out are required unless --verify-composed-tree is given")
    manifest_path = resolve_within(args.manifest, bases)
    out_path = resolve_within(args.out, bases)
    with manifest_path.open(encoding="utf-8") as fh:
        manifest = json.load(fh)
    admitted = manifest.get("admitted", [])

    state: dict = {
        "success": False,
        "branch_ref": args.branch,
        "base_ref": ORIGIN_MAIN,
        "base_sha": "",
        "merged_prs": [],
        "excluded_prs": [],
        "no_changes_prs": [],
        "admitted_prs": [int(p["number"]) for p in admitted],
        "validated_heads": {},
        "failure_description": "",
        "migration_collision_details": "",
    }
    migration_details: list[str] = []

    try:
        git("fetch", "origin", "main", cwd=repo_root)
        _record_base_sha(state, repo_root)
        git("checkout", "-B", args.branch, ORIGIN_MAIN, cwd=repo_root, check=True)

        prefix_holder, main_head, problem = main_migration_graph(repo_root)
        if main_head:
            print(f"Migration multi-head gate active: main's head is '{main_head}'.")
        else:
            print(f"::warning::Migration multi-head gate SKIPPED - {problem}. A PR that forks the graph at a free prefix will only be caught by the post-merge heads gate.")

        accepted_order = _admit_prs(repo_root, admitted, main_head, prefix_holder, state, migration_details)

        # uv.lock freshness on the combined branch.
        lock = run(["uv", "lock", "--check"], cwd=str(Path(repo_root) / "backend"))
        if lock.returncode != 0:
            state["failure_description"] = "backend/uv.lock stale on the train branch (run: uv lock in backend/)"
            print("::error::backend/uv.lock is stale on the train branch.")
            return _finish(state, out_path, migration_details, accepted_order)

        sync = run(["uv", "sync", "--frozen"], cwd=str(Path(repo_root) / "backend"))
        if sync.returncode != 0:
            state["failure_description"] = "uv sync --frozen failed on the train branch"
            print("::error::uv sync --frozen failed on the train branch.")
            return _finish(state, out_path, migration_details, accepted_order)

        accepted_order, heads_failure = _resolve_multi_heads(repo_root, args.branch, accepted_order, state, migration_details)
        if heads_failure:
            state["failure_description"] = heads_failure
            return _finish(state, out_path, migration_details, accepted_order)

        # FAR-3032: pin the heads the finished branch was composed from (a
        # multi-head rebuild re-fetches them, so re-read rather than trust the
        # values captured at admission).
        _record_validated_heads(repo_root, state, accepted_order)
        state["merged_prs"] = accepted_order
        state["success"] = True
        return _finish(state, out_path, migration_details, accepted_order)

    except Exception as exc:
        state["failure_description"] = f"train build failed: {exc}"
        print(f"::error::train build failed: {exc}", file=sys.stderr)
        return _finish(state, out_path, migration_details, state.get("merged_prs", []))


def _find_migration_file_by_revision(repo_root: str, rev: str) -> str:
    """Locate a migration file by its `revision` assignment (the filename stem is
    usually, but not always, the revision id)."""
    listing = git("ls-tree", "-r", "--name-only", "HEAD", "--", f"{MIG_DIR}/", cwd=repo_root)
    pattern = re.compile(rf'^revision(\s*:[^=]*)?\s*=\s*["\']{re.escape(rev)}["\']')
    for path in listing.stdout.splitlines():
        if not path.endswith(".py"):
            continue
        content = git("show", f"HEAD:{path}", cwd=repo_root).stdout
        if pattern.search(content):
            return path
    return ""


def _finish(
    state: dict,
    out_path: Path,
    migration_details: list[str],
    merged: list[int],
) -> int:
    fetched_heads = state.pop("_fetched_heads", {}) or {}
    state["merged_prs"] = merged
    # FAR-3032: the pin the merge job enforces - the exact head SHA this train
    # composed for each PR that is actually being landed.
    state["validated_heads"] = {str(num): fetched_heads[num] for num in merged if num in fetched_heads}
    state["migration_collision_details"] = "\n".join(migration_details)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, default=str)
    ok = bool(state.get("success"))
    print(f"Train state written: success={ok}, merged={merged}, excluded={[e.get('number') for e in state.get('excluded_prs', [])]}")
    return 0 if ok else 1


def _verify_composed_tree_mode(args: argparse.Namespace, repo_root: str, bases: Sequence[Path]) -> int:
    """Run the pre-merge tree-equality gate from the CLI (FAR-3032).

    Reads the train state the build wrote, recomposes the base plus the pinned
    PR heads, and compares the result to the validated train tree. The gate is
    FAIL-CLOSED: any refusal (a pin problem, a moved base, a moved/unavailable
    head, a PR that no longer composes, or a composed-vs-validated tree mismatch)
    exits 1 with an ``::error::`` so the merge job aborts without merging.
    """
    raw_state = args.state or args.out
    if not raw_state:
        print("::error::--verify-composed-tree needs --state (or --out) pointing at the train state", file=sys.stderr)
        return 1
    state_path = resolve_within(raw_state, bases)
    try:
        with state_path.open(encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"::error::cannot read the train state at {state_path}: {exc}", file=sys.stderr)
        return 1
    try:
        ok, message = verify_composed_tree(repo_root, state, args.branch)
    except (OSError, subprocess.SubprocessError) as exc:
        # A git call that could not run (e.g. the checkout failed) is a refusal,
        # never a pass: the gate must fail closed.
        print(f"::error::the pre-merge tree gate could not run: {exc}", file=sys.stderr)
        return 1
    print(("::notice::" if ok else "::error::") + message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
