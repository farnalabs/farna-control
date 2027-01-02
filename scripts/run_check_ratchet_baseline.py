#!/usr/bin/env python3
"""Fail CI when a shrink-only ratchet is LOOSENED instead of obeyed (FAR-2699).

A shrink-only ratchet is only a control if loosening it fails. The brand gate
(``backend/tests/architecture/test_brand_consistency.py``) freezes each file's
occurrence count in ``brand_consistency_baseline.txt`` and its failure message
says to *replace* the drift, never to raise the baseline. But the test only
compares the working tree against the baseline it is handed, so an agent that
edits the baseline *and* the drift together passes: the ratchet is silently
loosened for good. That is exactly what happened when the autonomous Branch
Fixer raised two counts (36 -> 38 and 3 -> 4) to get green and the PRs merged.

This guard closes that hole by comparing each ratchet in the working tree
against the SAME file at the base revision. Every ratchet carries an explicit
direction, because "looser" is not always "bigger":

===========================================  ==================================
ratchet file                                 loosening means
===========================================  ==================================
brand_consistency_baseline.txt               added entry for an existing file, or raised count
audit_coverage_baseline.txt                  added entry
duplicate_test_body_baseline.txt             added entry
duplicate_validation_predicate_baseline.txt  a new tolerated duplicate pair
noop_bdd_then_baseline.txt                   added entry
self_asserting_bdd_baseline.txt              added entry
ticket_id_comment_baseline.txt               an added (file, ticket) entry
backend/pyproject.toml [coverage.report]     ``fail_under`` LOWERED
.github/scripts/coverage-thresholds.sh       any floor LOWERED
scripts/run_coverage_gate.py                 floor LOWERED, ``TINY_DIFF_THRESHOLD`` RAISED
scripts/run_vulture.py                       ``--min-confidence`` RAISED
backend/pyproject.toml ruff per-file-ignores an added ``(pattern, code)``
backend/pyproject.toml mypy overrides        an added suppression
test_test_suite_quality.py EXCLUDED_PACKAGES an added package
.gitleaks.toml allowlist ``paths``           an added path
.trivyignore                                 an added entry
.semgrepignore                               an added entry
sonar-project.properties coverage.exclusions an added pattern (except a measurement-boundary mirror, below)
sonar-issue-baseline.json                    a RAISED unresolved-issue count
read_credential_jwt_only_allowlist.txt       an added non-SCIM route (unless approved jwt_only with owner), or a changed kind
backend/tests/architecture/transport_policy_baseline.json
                                             an added violation fingerprint
backend/tests/architecture/contract_roundtrip_baseline.json
                                             an added uncovered route
backend/tests/architecture/mutation_survivor_baseline.json
   .survivors                                an added survivor
backend/tests/architecture/mutation_survivor_baseline.json
   .kill_rate                                a LOWERED kill-rate floor
backend/tests/architecture/mutation_survivor_baseline.json
   .equivalent_survivors                     an entry missing its justification/owner
frontend/scripts/check-eslint-suppressions.mjs
   + frontend/eslint-suppressions.json       a raised BASELINE or per-file count not attributable to a base-side change
===========================================  ==================================

Tightening any of them passes: a removed entry, a lowered count, a raised
coverage floor, a lowered vulture confidence, an added lint rule.

The mutation baseline holds THREE reviewed sections. ``survivors`` and
``kill_rate`` are shrink-only in the direction above. ``equivalent_survivors``
(FAR-3174) is different: it is a register of PROVEN behaviour-equivalent
mutants, so a well-formed addition (each entry carrying a ``justification`` and
an ``owner`` ticket) is tightenable, not a loosening - it removes no test
strength. What fails is an entry that lost its review (no justification or no
owner), because an unexplained exemption is exactly the loosening this guard
prevents. Whether a registered mutant still exists is enforced by the mutation
gate (``run_diff_mutation.py``), which is the only place the generated mutants
are available.

New files are the one exception to "an added brand entry is a loosening". The
brand gate tells a contributor to add a genuinely new file (a data-rewrite
migration, or a module holding an internal identifier that is not brand copy)
and its count to the baseline. Such an entry grants an allowance to a path that
did not exist at the base revision, so there is nothing to loosen; the guard
therefore ignores added entries whose file is absent at the base. An entry
added for a file that already existed in the base tree is still a loosening and
still fails.

One narrow exception applies to ``sonar-coverage-exclusions``: an added pattern
is NOT a loosening when it mirrors a measurement boundary that the changed-lines
gate already excludes - that is, a pattern in ``scripts/run_coverage_gate.py``'s
``_EXCLUDE_PATTERNS`` AT THE BASE REVISION covers it (exact membership, or a
base directory glob ``<prefix>/**`` subsuming ``<prefix>``, ``<prefix>/**`` or a
safe repo-relative path under ``<prefix>/``; no sample-path fnmatch). The gate
file is read from the base revision and parsed via ``ast`` (never imported or
executed), so this change cannot widen its own exemption by editing the gate at
the same time; missing or unparseable base gate content yields no exemptions.
Every exempted addition is printed as evidence (``ALLOWED <pattern> via
scripts/run_coverage_gate.py _EXCLUDE_PATTERNS <gate pattern>``); an unrelated,
traversal or malformed added pattern still fails.

Excluded by nature: the frontend visual-regression baselines (PNG snapshots
under ``frontend/tests/``). A snapshotted image has no useful value/set diff -
regenerating it can encode any visual change, and the meaningful control is a
reviewer looking at the image diff. There is no "added entry or raised number"
to compare, so this guard deliberately does not pretend to ratchet it.

The duplicate-predicate baseline (``duplicate_validation_predicate_baseline.txt``)
is JSON lines whose group identity is its member set. The guard compares the
tolerated member PAIRS, not the raw line text: adding a group, adding a member
to a group, or merging two groups all create a new pair and fail; shrinking a
group (or untangling a member) only removes pairs and passes. The message /
constant value in an entry is deliberately not part of the comparison - the
ratchet measures the extent of tolerated duplication, not its wording.

The read-credential allowlist (``read_credential_jwt_only_allowlist.txt``,
FAR-2727) is compared PER ENTRY, keyed by ``(method, path)`` - not per count. A
count-only ratchet would let one route be swapped for another (remove A, add B)
while the frozen total held, which is exactly the loosening that matters: an
added route tolerates a read that does not accept an ``mk_`` key.

An entry is ``<kind>\t<method>\t<path>\t<reason>`` with an optional fifth
``<owner>`` field. Legacy four-field entries (frozen by FAR-2727) parse with no
owner; a five-field entry with an empty owner is malformed and fails closed, as
are fewer than four or more than five fields, an unknown kind, an empty reason
or a duplicate route.

The shrink-only rule is the default. A new ``shared_secret`` route under the
SCIM mount (``/scim/v2/``) is the sanctioned exception: SCIM is a machine-only
channel whose only credential is the shared secret, so a new SCIM read cannot
accept an ``mk_`` key by design and declaring it does not widen an existing
route's credential surface. Every other added route is a loosening UNLESS ALL
of these hold (FAR-3769):

* human approval is present for THIS PR - the per-PR GitHub label
  ``read-credential-addition-approved`` read from the trusted event payload at
  ``GITHUB_EVENT_PATH`` (``pull_request.labels[].name``) for a
  ``pull_request``/``pull_request_target`` event, bound to the event's
  ``pull_request.number`` (a payload without a positive PR number fails
  closed; any other event name is never approval-bearing), or the explicit
  merge-validation caller input supplied through
  ``RATCHET_READ_CREDENTIAL_ADDITION_APPROVED``: a JSON array of
  ``{"pr": <positive int>, "routes": ["<METHOD> <path>", ...]}`` objects that
  binds each approved ``(method, path)`` entry to its owning PR (absent,
  empty or ``false`` is unapproved; the former branch-wide boolean/``true``
  form is malformed and fails closed). The approval is NEVER a field in the
  allowlist file, so a diff cannot approve itself. An unreadable or malformed
  payload/marker fails closed;
* the added entry's kind is ``jwt_only`` (a ``shared_secret`` route outside
  SCIM always fails, even with approval); and
* the entry is five fields with a non-empty reason and a non-empty named
  owner. An approved addition carried as a legacy four-field entry fails,
  naming the missing owner.

An approved addition is printed as evidence (``ALLOWED ADDED jwt_only GET
<path> via PR approval label read-credential-addition-approved for PR #<number>;
owner <owner>`` on the PR event path, or ``... via
RATCHET_READ_CREDENTIAL_ADDITION_APPROVED approval marker for PR #<number>;
owner <owner>`` on the merge-validation path - the env path never claims a PR
label was read). Removing the label reverts to shrink-only, so the same added
entry fails; a label applied to a different PR does not approve this diff, and
the merge-validation marker approves only the exact routes it names for their
owning PR.

The entry's ``kind`` (``jwt_only`` or ``shared_secret``) describes which
non-``mk_`` credential the route trusts, so a KIND change on an existing route
is ALWAYS reported as a loosening and needs a human decision - the approval
label does not authorize a kind change: both kinds reject ``mk_`` keys, so
neither direction is a tightening, and the "moved to ``jwt_only``" case is the
one this guard exists to make visible. The freeform ``reason`` is
documentation, not identity, so rewording it passes.

The file header freezes the counts it was created with; the parser asserts
``jwt_only`` and ``shared_secret`` each equal the parsed entries of that kind
(and so their sum equals the entry count) and that ``read routes total`` equals
``jwt_only + shared_secret + any_credential + public/exempt``. A justified
added ``jwt_only`` entry must therefore update ``jwt_only`` AND ``read routes
total`` together; a stale or inconsistent header still fails closed even with
approval. ``jwt_only`` and ``shared_secret`` are pinned to the parsed entries:
they cannot be edited on their own or alongside an added entry.
``any_credential`` and ``public/exempt`` are human-recorded (only the four-way
sum constrains them), so raising those two together with ``read routes total``
still parses - they are a review invariant, not a derived count.

The contract round-trip baseline (``contract_roundtrip_baseline.json``, FAR-2702)
records the routes the integration test tolerates WITHOUT an executable
round-trip case. It is compared as a set of ``"<method> <path>"`` route ids, so
adding an uncovered route is a loosening: otherwise an agent could dodge the
round-trip ratchet - which asks whether a PR that changed a route's handler has
a case - by adding that route to the baseline. Removing one is a tightening.

The ESLint suppression baseline (FAR-3184) is a coupled pair: the
``@typescript-eslint/no-explicit-any`` per-file counts in
``frontend/eslint-suppressions.json`` and the ``const BASELINE = N`` constant in
``frontend/scripts/check-eslint-suppressions.mjs`` that the JS gate caps their
total against. Raising the constant, or raising any file's count, is a
loosening - EXCEPT a re-snapshot attributable to base-side (main) changes since
the fork point: every source file whose count rose must have been changed on
the base side (between the branch's original fork point and the base revision)
and must NOT be touched by this change's own diff, and a raised BASELINE must
be backed by that per-file growth (no added headroom above the counted total).
Such an attributed re-snapshot passes and prints the attributable files and the
merge-base evidence. The fork point is recovered by walking the branch-side
parents of any base merge, so a branch that merged main still compares against
its original fork rather than collapsing onto the base tip. A rise in a file
this change touched, or a rise with no corresponding per-file growth, fails. ``eslint-suppressions.json`` keys are paths relative to
``frontend/``; they are normalised to repo-relative paths before comparing with
the git diffs.

Reviewed rename map
-------------------
A pure symbol/file/route rename can move an existing baseline entry from one
key to another without loosening the gate (for example ``evals.py:compare_evals``
becoming ``checks.py:compare_checks``). The reviewed map
``scripts/ratchet-renames.json`` records those renames explicitly, each with a
ticket, a reason and evidence. The guard validates every mapping against the
base and working-tree parses before applying it: the old key must exist in the
base and be absent from the working tree, the new key must be absent from the
base and present in the working tree. Missing/ambiguous/duplicate/chained
mappings fail closed. A validated mapping rewrites the BASE key to the new key
preserving its prior count/allowance/kind before the normal comparator runs, so
the comparison still catches any increased count, added member or changed kind.
A missing map file means no renames were declared; a present but malformed map
fails closed.

Base revision
------------
The base is resolved once, in this order, and the choice is printed so a reader
can see what was compared:

1. ``--base <rev>`` (explicit; used locally, e.g. ``--base origin/main``). An
   explicit rev that does not resolve is a hard failure - never a silent pass.
2. ``origin/$GITHUB_BASE_REF`` then ``$GITHUB_BASE_REF``. ``GITHUB_BASE_REF`` is
   the PR's target branch, so it names the base directly. This is AUTHORITATIVE
   and comes before the push hint: whenever ``GITHUB_BASE_REF`` is set the
   environment is describing a pull_request event, so the push-only
   ``RATCHET_BASE_REV`` hint is ignored outright - correctness must not depend on
   ``ci.yml`` blanking it. It also comes BEFORE ``HEAD^2``: when the PR base ref
   WAS fetched (``fetch-depth: 0`` fetches ``refs/heads/*``), comparing against
   the target branch is exact, whereas the merge-ref parent is a snapshot of main
   taken when GitHub minted the merge commit. If neither candidate resolves we
   fall through rather than abort - ``HEAD^2`` below is then the true base and
   aborting would turn a fetch gap into a red PR.
3. ``RATCHET_BASE_REV`` in the environment, when non-empty and resolvable, and
   only when ``GITHUB_BASE_REF`` is unset. This is a PUSH-event hint: the
   workflow passes ``github.event.before`` (the previous main tip), so a raise
   buried mid-push is caught. On a pull_request event ``github.event.before`` is
   the branch's own previous head, not a base, so the hint is never consulted
   there. An unresolvable hint falls through (a brand-new branch's ``before`` is
   the all-zero SHA, which names no commit).
4. ``HEAD^`` when ``HEAD^2`` exists - a pull_request checkout is the PR merge
   commit, whose first parent is the base branch tip. This is the real-CI path
   when ``actions/checkout`` does not fetch ``origin/<base>`` (see the
   integration-test note in ``ci.yml``).
5. ``HEAD^`` - the previous commit. This is the documented non-PR fallback: a
   push to main compares the new tip against the commit before it, so a raised
   baseline in the pushed commit is caught.

``ci.yml`` still blanks ``RATCHET_BASE_REV`` on a pull_request event. That is now
belt-and-braces rather than load-bearing: rule 2 ignores the hint whenever
``GITHUB_BASE_REF`` is set, so the resolver is correct even if the workflow
passes a PR branch's ``before``. Do not "simplify" the workflow guard away - it
keeps the two layers agreeing, and a workflow-contract test pins it.

With none of the above resolvable the guard FAILS CLOSED.

Fail-closed rules (an unreadable base must never look like a pass):

* an explicit ``--base`` that does not resolve;
* a git failure reading a ratchet at a base that does resolve;
* a ratchet file missing from the WORKING TREE, or unparseable - the failure
  names the ratchet;
* for the brand baseline, a malformed ``<path>\\t<count>`` line (no separator,
  a non-integer count, a duplicate path);
* no base revision resolving at all.

Base versus working tree
------------------------
A BASE file that cannot be parsed (or whose frozen header disagrees with its
entries) is NOT a defect in this change and must not block it: the base is
simply unusable as a baseline, so no comparison is possible. The guard prints a
loud WARNING naming the ratchet and the base revision and SKIPS that ratchet;
every other ratchet is still compared and the run succeeds. This is the one
asymmetry in an otherwise fail-closed guard, and it was added after a PR was
blocked by a malformed header in its own merge-base (FAR-2699 follow-up). The
WORKING TREE keeps failing closed: a malformed file being introduced by this
change is exactly what a reviewer must see, so it is never skipped.

A ratchet file that does not exist at the base revision is the one other
legitimate "nothing to compare" case: it means this change introduces that
ratchet, so the guard passes it with a loud notice. (Every ratchet exists on
main today, so this branch is only reachable when a new ratchet is added.)

Usage
-----
    # CI (base auto-resolved): checks every enabled ratchet.
    uv run --no-build --project backend --no-sync python scripts/run_check_ratchet_baseline.py

    # Locally, against the base branch:
    python scripts/run_check_ratchet_baseline.py --base origin/main

    # Legacy single-ratchet mode (counted baseline only), exactly as before:
    python scripts/run_check_ratchet_baseline.py --baseline backend/tests/architecture/brand_consistency_baseline.txt

Exit 0 clean, or clean with a ratchet skipped because its BASE is unreadable
(loud warning), 1 loosened / a malformed WORKING TREE / no resolvable base.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date
from itertools import combinations
from pathlib import Path
from typing import Any

#: The shrink-only counted baseline the legacy ``--baseline`` mode inspects.
DEFAULT_BASELINE = "backend/tests/architecture/brand_consistency_baseline.txt"

#: The reviewed old->new rename map applied before ratchet comparisons.
RENAMES_PATH = "scripts/ratchet-renames.json"

#: Environment hint the CI workflow passes for a push event.
BASE_ENV_VAR = "RATCHET_BASE_REV"

#: Git subcommand and ratchet key referenced from several check sites.
_REV_PARSE = "rev-parse"
_BRAND_RATCHET_KEY = "brand-consistency"

#: The single-commit parent revision, used as a documented fallback base.
_PARENT_REV = "HEAD^"

#: The second parent of a pull_request merge-ref checkout (the PR head).
_HEAD_SECOND_PARENT = "HEAD^2"

_ARCH = "backend/tests/architecture"

_PYPROJECT_TOML = "backend/pyproject.toml"

#: FAR-3184: the ``@typescript-eslint/no-explicit-any`` bulk-suppression ratchet
#: is a coupled pair - the JS gate's ``const BASELINE = N`` and the committed
#: per-file counts it caps.
_ESLINT_SUPPRESSIONS_SCRIPT = "frontend/scripts/check-eslint-suppressions.mjs"
_ESLINT_SUPPRESSIONS_JSON = "frontend/eslint-suppressions.json"
_ESLINT_SUPPRESSED_RULE = "@typescript-eslint/no-explicit-any"
_FRONTEND_PREFIX = "frontend/"

#: The shrink-only read-credential allowlist introduced by FAR-2727.
_READ_CREDENTIAL_ALLOWLIST = "backend/tests/unit/api/read_credential_jwt_only_allowlist.txt"

#: Per-PR human approval label for a justified ADDED jwt_only read-credential
#: entry (FAR-3769). Never a field in the allowlist file.
READ_CREDENTIAL_APPROVAL_LABEL = "read-credential-addition-approved"

#: Merge-validation caller approval marker: a JSON array of
#: ``{"pr": <positive int>, "routes": ["<METHOD> <path>", ...]}`` objects, each
#: naming the owning PR and the exact added routes it approves (default empty).
READ_CREDENTIAL_APPROVAL_ENV_VAR = "RATCHET_READ_CREDENTIAL_ADDITION_APPROVED"
_READ_CREDENTIAL_ENV_APPROVAL_KEYS = frozenset({"pr", "routes"})
_GITHUB_PR_EVENT_NAMES = frozenset({"pull_request", "pull_request_target"})

#: The SCIM protocol mount prefix. New shared-secret routes under it are a
#: sanctioned addition (SCIM is a machine-only channel whose only credential is
#: the shared secret, so a new SCIM read cannot accept an mk_ key by design).
_SCIM_ROUTE_PREFIX = "/scim/v2/"

#: FAR-2706: the reviewed mutation baseline. One file carries three reviewed
#: sections, each its own ratchet key: ``survivors`` (ratchet
#: ``mutation-survivor-baseline``, an added key = loosening), ``kill_rate``
#: (``mutation-kill-rate-baseline``, a lowered floor = loosening) and
#: ``equivalent_survivors`` (``mutation-equivalent-survivors``, tightenable - a
#: well-formed addition removes no test strength). They share a file because they
#: are reviewed together; a second file would be a second thing to forget.
_MUTATION_BASELINE = f"{_ARCH}/mutation_survivor_baseline.json"

_MISSING = object()


class RatchetError(RuntimeError):
    """A failure that must stop the guard (never silently pass)."""


def _validated_git_arg(value: str, what: str) -> str:
    """Reject a git argument that git would read as an option.

    ``_git`` runs git directly (no shell), so there is no shell-injection surface,
    but a revision or path beginning with ``-`` would be interpreted by git as an
    OPTION (argument injection). A revision from ``--base``/``RATCHET_BASE_REV``
    and a repo-relative baseline path are never legitimately option-like, so
    reject them rather than let one reach argv.
    """
    if not value or value.startswith("-"):
        raise RatchetError(f"{what} {value!r} is option-like and cannot be passed to git safely")
    return value


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        raise RatchetError("git is not available on PATH")
    try:
        return subprocess.run(
            [git, *args],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RatchetError(f"could not run 'git {' '.join(args)}': {exc}") from exc


def _resolve_repo_root() -> Path:
    """The git worktree containing the current directory (works in worktrees)."""
    result = subprocess.run(
        ["git", _REV_PARSE, "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip())
    return Path(__file__).resolve().parent.parent


def _rev_exists(repo_root: Path, rev: str) -> bool:
    result = _git(repo_root, _REV_PARSE, "--verify", "--quiet", f"{_validated_git_arg(rev, 'revision')}^{{commit}}")
    return result.returncode == 0 and bool(result.stdout.strip())


def _resolve_base(repo_root: Path, explicit: str | None) -> tuple[str, str]:
    """Return ``(rev, why)`` for the revision the ratchets are compared against.

    Order (and why it is this order):

    1. ``--base`` - the caller asked for a specific revision; an explicit rev
       that does not resolve is a hard failure, never a silent pass.
    2. ``origin/$GITHUB_BASE_REF`` then ``$GITHUB_BASE_REF`` - the PR's target
       branch. It is AUTHORITATIVE: whenever ``GITHUB_BASE_REF`` is set the
       environment describes a pull_request event, so the push-only
       ``RATCHET_BASE_REV`` hint is ignored outright. It also beats ``HEAD^2``
       because it is the branch itself rather than a snapshot of it; a fetch gap
       falls through instead of aborting, because ``HEAD^2`` below is then the
       true base.
    3. ``RATCHET_BASE_REV`` - a PUSH-only hint (``github.event.before``, the
       previous main tip), consulted only when ``GITHUB_BASE_REF`` is unset. On a
       pull_request event ``before`` is the branch's own previous head, so the
       hint is never used there.
    4. ``HEAD^2``'s first parent - the pull_request merge-ref checkout, whose
       parent is the base-branch tip even when no ``origin/<base>`` was fetched.
    5. ``HEAD^`` - the documented non-PR fallback (previous commit).

    Note this is deliberately NOT ``HEAD^`` while a PR base is knowable: that
    compares a PR against its own previous commit, which makes the verdict
    meaningless and can flag a change the PR never made.
    """
    if explicit:
        if not _rev_exists(repo_root, explicit):
            raise RatchetError(f"--base {explicit!r} does not resolve to a commit in this repository; refusing to pass with an unreadable base")
        return explicit, "explicit --base"

    # GITHUB_BASE_REF is authoritative. It is set only on a pull_request event,
    # where the push-only RATCHET_BASE_REV hint would be the branch's own
    # previous head (never a base), so the hint is ignored outright whenever it
    # is present - correctness must not depend on ci.yml blanking the hint.
    base_ref = os.environ.get("GITHUB_BASE_REF", "").strip()
    if base_ref:
        for candidate in (f"origin/{base_ref}", base_ref):
            if _rev_exists(repo_root, candidate):
                return candidate, f"{candidate} (GITHUB_BASE_REF, the pull request's target branch)"
        # Neither candidate resolves (a depth-1 checkout can omit both): fall
        # through to the merge-ref parent, which IS the base branch tip. Aborting
        # here would turn a fetch gap into a red PR on an otherwise valid change.

    hint = os.environ.get(BASE_ENV_VAR, "").strip()
    if not base_ref and hint and _rev_exists(repo_root, hint):
        return hint, f"{BASE_ENV_VAR} (push event's previous tip)"

    if _rev_exists(repo_root, _HEAD_SECOND_PARENT):
        return _PARENT_REV, "HEAD^ (first parent of the PR merge commit; origin/<base> was not fetched)"

    if _rev_exists(repo_root, _PARENT_REV):
        return _PARENT_REV, "HEAD^ (previous commit; no pull-request base available)"

    raise RatchetError("no base revision could be resolved (no --base, no usable RATCHET_BASE_REV, no GITHUB_BASE_REF ref, no PR merge commit, and HEAD has no parent); refusing to pass with an unreadable base")


def parse_baseline(text: str, *, source: str) -> dict[str, int]:
    """Parse ``<path>\\t<count>`` lines; blank lines and ``#`` comments ignored."""
    entries: dict[str, int] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path, separator, count_text = line.rpartition("\t")
        if not separator:
            raise RatchetError(f"{source}:{lineno}: malformed entry (expected '<path>\\t<count>'): {raw!r}")
        try:
            count = int(count_text)
        except ValueError as exc:
            raise RatchetError(f"{source}:{lineno}: count {count_text!r} is not an integer: {raw!r}") from exc
        if count < 0:
            raise RatchetError(f"{source}:{lineno}: count {count} is negative: {raw!r}")
        if path in entries:
            raise RatchetError(f"{source}:{lineno}: duplicate entry for {path!r}")
        entries[path] = count
    return entries


def read_baseline_at_rev(repo_root: Path, rev: str, relpath: str) -> str | None:
    """Read *relpath* at *rev*; ``None`` means the path is absent at that rev.

    The revision itself is validated first, so a non-zero ``git cat-file`` can
    only mean "path absent", never "bad base" (which must fail closed).
    """
    if not _rev_exists(repo_root, rev):
        raise RatchetError(f"base revision {rev!r} does not resolve; refusing to pass with an unreadable base")
    relpath = _validated_git_arg(relpath, "baseline path")
    probe = _git(repo_root, "cat-file", "-e", f"{rev}:{relpath}")
    if probe.returncode != 0:
        return None
    shown = _git(repo_root, "show", f"{rev}:{relpath}")
    if shown.returncode != 0:
        raise RatchetError(f"could not read {relpath!r} at base {rev!r}: {shown.stderr.strip()}")
    return shown.stdout


def _path_exists_at_rev(repo_root: Path, rev: str, relpath: str) -> bool:
    """True when *relpath* is a tracked file at *rev*; absent paths return False.

    The revision itself is validated first, so a non-zero ``git cat-file`` can
    only mean "path absent", never "bad base" (which must fail closed).
    """
    if not _rev_exists(repo_root, rev):
        raise RatchetError(f"base revision {rev!r} does not resolve; refusing to pass with an unreadable base")
    relpath = _validated_git_arg(relpath, "baseline entry path")
    probe = _git(repo_root, "cat-file", "-e", f"{rev}:{relpath}")
    return probe.returncode == 0


def _without_new_file_entries(
    repo_root: Path,
    rev: str,
    base: dict[str, int],
    current: dict[str, int],
) -> dict[str, int]:
    """Drop baseline entries for files that did not exist at the base revision.

    The brand gate's own failure message tells a contributor to add a genuinely
    *new* file (one that carries a legacy value or an internal identifier that
    is not brand copy) and its count to the baseline. Such an entry cannot
    loosen an allowance that never existed, so the shrink-only ratchet must not
    treat it as a loosening. An entry added for a file that DID exist at the
    base revision is still a loosening: it grants brand-copy immunity to a file
    that previously had none, which is exactly the hole FAR-2699 closed.
    """
    added = [path for path in current if path not in base]
    if not added:
        return current
    present_at_base = {path for path in added if _path_exists_at_rev(repo_root, rev, path)}
    return {path: count for path, count in current.items() if path in base or path in present_at_base}


def compare(base: dict[str, int], current: dict[str, int]) -> tuple[list[str], list[tuple[str, int, int]]]:
    """Return ``(added_paths, raised_entries)``; removed/lowered entries pass."""
    added = sorted(path for path in current if path not in base)
    raised = sorted((path, base[path], current[path]) for path in current if path in base and current[path] > base[path])
    return added, raised


# ---------------------------------------------------------------------------
# Per-ratchet adapters
#
# Every adapter is one small ``parse(text, source)`` plus a ``loosenings``
# comparison. Keeping them separate is what makes the DIRECTION testable: a
# set ratchet flags added members, a coverage floor flags a lowered value, a
# vulture confidence flags a raised value.
# ---------------------------------------------------------------------------
def _read_toml(text: str, source: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RatchetError(f"{source}: not valid TOML: {exc}") from exc
    return data


def _parse_ast(text: str, source: str) -> ast.Module:
    try:
        return ast.parse(text, filename=source)
    except SyntaxError as exc:
        raise RatchetError(f"{source}: not valid Python: {exc}") from exc


def _parse_line_set(text: str, source: str) -> frozenset[str]:
    """Non-blank, non-comment lines as a set (duplicates are a malformed file)."""
    entries: set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in entries:
            raise RatchetError(f"{source}:{lineno}: duplicate entry {line!r}")
        entries.add(line)
    return frozenset(entries)


_JSON_FAMILIES = frozenset({"detail", "constant", "block", "near_body"})


def _parse_json_group_pairs(text: str, source: str) -> frozenset[tuple[str, str, str]]:
    """The tolerated duplicate member PAIRS implied by the JSON-lines baseline.

    Each line is one group; a group of N members tolerates N*(N-1)/2 duplicate
    pairs. Comparing pairs rather than raw lines means a group that SHRINKS
    (a legitimate tightening) is a subset of the base and passes, while a new
    group, a new member, or a merged group adds pairs and fails.
    """
    pairs: set[tuple[str, str, str]] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RatchetError(f"{source}:{lineno}: not valid JSON: {raw!r} ({exc})") from exc
        family, members = _json_group(entry, source=source, lineno=lineno, raw=raw)
        for left, right in combinations(members, 2):
            pairs.add((family, left, right))
    return frozenset(pairs)


def _json_group(entry: Any, *, source: str, lineno: int, raw: str) -> tuple[str, list[str]]:
    """Validate one JSON-lines group and return its ``(family, unique_members)``."""
    if not isinstance(entry, dict):
        raise RatchetError(f"{source}:{lineno}: expected a JSON object: {raw!r}")
    families = sorted(_JSON_FAMILIES & set(entry))
    if len(families) != 1:
        raise RatchetError(f"{source}:{lineno}: expected exactly one of {sorted(_JSON_FAMILIES)}, got {families}: {raw!r}")
    family = families[0]
    # detail/constant entries carry their members under "modules"; block and
    # near_body entries carry them in the family key itself.
    members = entry["modules"] if family in {"detail", "constant"} else entry[family]
    if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
        raise RatchetError(f"{source}:{lineno}: {family!r} members must be a list of strings: {raw!r}")
    unique = sorted(set(members))
    if len(unique) < 2:
        raise RatchetError(f"{source}:{lineno}: {family!r} group needs at least two distinct members: {raw!r}")
    return family, unique


def _parse_pyproject_coverage_floor(text: str, source: str) -> dict[str, float]:
    data = _read_toml(text, source)
    try:
        value = data["tool"]["coverage"]["report"]["fail_under"]
    except (KeyError, TypeError) as exc:
        raise RatchetError(f"{source}: no [tool.coverage.report] fail_under") from exc
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise RatchetError(f"{source}: fail_under must be a number, got {value!r}")
    return {"fail_under": float(value)}


_INCLUDE_RE = re.compile(r'--include="([^"]+)"')
_FAIL_UNDER_RE = re.compile(r"--fail-under=(\d+)")
_COV_FAIL_UNDER_RE = re.compile(r"--cov-fail-under=(\d+)")


def _parse_thresholds_shell(text: str, source: str) -> dict[str, float]:
    """Named coverage floors from the shell gate: per-``--include`` and whole-suite.

    Comment lines are skipped and an inline ``#`` is stripped first, so a
    commented-out (or narrative) floor is never read as an active one. A
    ``--fail-under=0`` is coverage's explicit "do not enforce here" opt-out
    (the shard/xml steps), not a floor, so zeros are ignored.
    """
    floors: dict[str, float] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        code = raw.split("#", 1)[0].strip()
        if not code:
            continue
        for key, value in _shell_line_floors(code, source=source, lineno=lineno, raw=raw):
            if key in floors and floors[key] != value:
                raise RatchetError(f"{source}:{lineno}: conflicting floors for {key!r}: {floors[key]} vs {value}")
            floors[key] = value
    if not floors:
        raise RatchetError(f"{source}: no coverage floors found (expected --fail-under / --cov-fail-under)")
    return floors


def _shell_line_floors(code: str, *, source: str, lineno: int, raw: str) -> list[tuple[str, float]]:
    """The ``(key, floor)`` pairs declared on one non-comment shell line."""
    includes = _INCLUDE_RE.findall(code)
    plain = [int(match) for match in _FAIL_UNDER_RE.findall(code)]
    cov = [int(match) for match in _COV_FAIL_UNDER_RE.findall(code)]
    values = [value for value in (*plain, *cov) if value > 0]
    if not values:
        return []
    if len(values) > 1:
        raise RatchetError(f"{source}:{lineno}: more than one coverage floor on one line: {raw!r}")
    keys = [f"include:{include}" for include in includes] or ["whole-suite"]
    return [(key, float(values[0])) for key in keys]


_GATE_FLOOR_NAMES = frozenset({"COVERAGE_THRESHOLD", "BRANCH_COVERAGE_THRESHOLD", "TINY_DIFF_THRESHOLD"})


def _module_constant_assignments(node: ast.stmt) -> tuple[list[ast.expr], ast.expr | None]:
    if isinstance(node, ast.Assign):
        return list(node.targets), node.value
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target], node.value
    return [], None


def _numeric_literal(value_node: ast.expr | None, name: str, source: str) -> float:
    try:
        literal = ast.literal_eval(value_node) if value_node is not None else None
    except (ValueError, TypeError, SyntaxError) as exc:
        raise RatchetError(f"{source}: {name} is not a literal number: {exc}") from exc
    if not isinstance(literal, (int, float)) or isinstance(literal, bool):
        raise RatchetError(f"{source}: {name} must be a number, got {literal!r}")
    return float(literal)


def _parse_module_numeric_constants(text: str, source: str) -> dict[str, float]:
    """Module-level numeric assignments for the changed-lines gate constants."""
    tree = _parse_ast(text, source)
    values: dict[str, float] = {}
    for node in tree.body:
        targets, value_node = _module_constant_assignments(node)
        for target in targets:
            if isinstance(target, ast.Name) and target.id in _GATE_FLOOR_NAMES:
                values[target.id] = _numeric_literal(value_node, target.id, source)
    missing = sorted(_GATE_FLOOR_NAMES - set(values))
    if missing:
        raise RatchetError(f"{source}: expected constant(s) {missing} not found at module level")
    return values


def _min_confidence_in_sequence(node: ast.AST) -> int | None:
    """The ``--min-confidence <int>`` pair inside one list/tuple literal, if any."""
    if not isinstance(node, (ast.List, ast.Tuple)):
        return None
    for index, element in enumerate(node.elts[:-1]):
        if not isinstance(element, ast.Constant) or element.value != "--min-confidence":
            continue
        following = node.elts[index + 1]
        if isinstance(following, ast.Constant) and isinstance(following.value, str) and following.value.isdigit():
            return int(following.value)
    return None


def _parse_vulture_min_confidence(text: str, source: str) -> int:
    tree = _parse_ast(text, source)
    for node in ast.walk(tree):
        found = _min_confidence_in_sequence(node)
        if found is not None:
            return found
    raise RatchetError(f"{source}: no '--min-confidence <int>' pair found in the vulture command")


def _parse_ruff_per_file_ignores(text: str, source: str) -> frozenset[tuple[str, str]]:
    data = _read_toml(text, source)
    tool = data.get("tool", {})
    ruff = tool.get("ruff", {}) if isinstance(tool, dict) else {}
    lint = ruff.get("lint", {}) if isinstance(ruff, dict) else {}
    section = lint.get("per-file-ignores") if isinstance(lint, dict) else None
    if section is None:
        return frozenset()
    if not isinstance(section, dict):
        raise RatchetError(f"{source}: [tool.ruff.lint.per-file-ignores] must be a table")
    tokens: set[tuple[str, str]] = set()
    for pattern, codes in section.items():
        if not isinstance(codes, list) or not all(isinstance(code, str) for code in codes):
            raise RatchetError(f"{source}: per-file-ignores[{pattern!r}] must be a list of strings")
        for code in codes:
            tokens.add((pattern, code))
    return frozenset(tokens)


#: mypy options where an explicit ``true`` suppresses a check (loosening).
_MYPY_LOOSE_WHEN_TRUE = frozenset(
    {
        "ignore_missing_imports",
        "ignore_errors",
        "allow_untyped_defs",
        "allow_untyped_calls",
        "allow_untyped_decorators",
        "allow_untyped_globals",
        "allow_redefinition",
        "allow_any_generics",
        "implicit_reexport",
    }
)

#: mypy options where an explicit ``false`` disables a check (loosening).
_MYPY_LOOSE_WHEN_FALSE = frozenset(
    {
        "disallow_any_unimported",
        "disallow_any_expr",
        "disallow_any_decorated",
        "disallow_any_generics",
        "disallow_any_explicit",
        "disallow_subclassing_any",
        "disallow_untyped_calls",
        "disallow_untyped_defs",
        "disallow_incomplete_defs",
        "disallow_untyped_decorators",
        "disallow_untyped_globals",
        "strict_optional",
        "warn_return_any",
        "warn_unused_ignores",
        "warn_unused_configs",
        "no_implicit_optional",
        "check_untyped_defs",
    }
)


def _parse_mypy_overrides(text: str, source: str) -> dict[str, dict[str, Any]]:
    """Suppression options per module: ``{module: {option: value}}``.

    The global ``ignore_missing_imports`` (if present) is filed under
    ``"<global>"``. Modules from separate ``[[tool.mypy.overrides]]`` blocks
    merge; a conflicting duplicate is malformed configuration, not a ratchet.
    """
    data = _read_toml(text, source)
    tool = data.get("tool", {})
    mypy = tool.get("mypy") if isinstance(tool, dict) else None
    if not isinstance(mypy, dict):
        raise RatchetError(f"{source}: no [tool.mypy] table")
    result: dict[str, dict[str, Any]] = {}
    if "ignore_missing_imports" in mypy:
        result["<global>"] = {"ignore_missing_imports": mypy["ignore_missing_imports"]}
    overrides = mypy.get("overrides", [])
    if not isinstance(overrides, list):
        raise RatchetError(f"{source}: tool.mypy.overrides must be an array of tables")
    for index, override in enumerate(overrides, start=1):
        if not isinstance(override, dict):
            raise RatchetError(f"{source}: overrides[{index}] is not a table")
        modules = _mypy_override_modules(override, source=source, index=index)
        options = {key: value for key, value in override.items() if key != "module"}
        for module in modules:
            _merge_mypy_options(result, module, options, source=source)
    return result


def _mypy_override_modules(override: dict[str, Any], *, source: str, index: int) -> list[str]:
    modules = override.get("module", _MISSING)
    if modules is _MISSING:
        raise RatchetError(f"{source}: overrides[{index}] has no 'module'")
    if isinstance(modules, str):
        return [modules]
    if not isinstance(modules, list) or not all(isinstance(module, str) for module in modules):
        raise RatchetError(f"{source}: overrides[{index}].module must be a string or list of strings")
    return modules


def _merge_mypy_options(result: dict[str, dict[str, Any]], module: str, options: dict[str, Any], *, source: str) -> None:
    existing = result.setdefault(module, {})
    for key, value in options.items():
        if key in existing and existing[key] != value:
            raise RatchetError(f"{source}: conflicting mypy override for {module!r} option {key!r}")
        existing[key] = value


def _assignment_targets(node: ast.stmt) -> tuple[list[ast.expr], ast.expr | None]:
    if isinstance(node, ast.Assign):
        return list(node.targets), node.value
    if isinstance(node, ast.AnnAssign):
        return [node.target], node.value
    return [], None


def _unwrap_collection_call(node: ast.expr) -> ast.expr:
    """Strip a ``set(...)`` / ``frozenset(...)`` / ``list(...)`` / ``tuple(...)`` wrapper."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"set", "frozenset", "list", "tuple"} and len(node.args) == 1 and not node.keywords:
        return node.args[0]
    return node


def _excluded_packages_value(tree: ast.Module, source: str) -> ast.expr | None:
    found = False
    value_node: ast.expr | None = None
    for node in tree.body:
        targets, value = _assignment_targets(node)
        if any(isinstance(target, ast.Name) and target.id == "EXCLUDED_PACKAGES" for target in targets):
            found = True
            value_node = value
    if not found:
        raise RatchetError(f"{source}: module-level EXCLUDED_PACKAGES assignment not found")
    return value_node


def _parse_excluded_packages(text: str, source: str) -> frozenset[str]:
    tree = _parse_ast(text, source)
    value_node = _excluded_packages_value(tree, source)
    if value_node is None:
        raise RatchetError(f"{source}: EXCLUDED_PACKAGES has no value")
    try:
        literal = ast.literal_eval(_unwrap_collection_call(value_node))
    except (ValueError, TypeError, SyntaxError) as exc:
        raise RatchetError(f"{source}: EXCLUDED_PACKAGES is not a literal collection: {exc}") from exc
    if isinstance(literal, str):
        raise RatchetError(f"{source}: EXCLUDED_PACKAGES must be a collection, not a bare string")
    try:
        entries = frozenset(literal)
    except TypeError as exc:
        raise RatchetError(f"{source}: EXCLUDED_PACKAGES is not iterable: {exc}") from exc
    if not all(isinstance(entry, str) for entry in entries):
        raise RatchetError(f"{source}: EXCLUDED_PACKAGES must contain only strings")
    return entries


def _parse_gitleaks_allowlist_paths(text: str, source: str) -> frozenset[str]:
    data = _read_toml(text, source)
    allowlist = data.get("allowlist")
    if not isinstance(allowlist, dict):
        raise RatchetError(f"{source}: no [allowlist] table")
    paths = allowlist.get("paths", _MISSING)
    if paths is _MISSING:
        raise RatchetError(f"{source}: [allowlist] has no 'paths'")
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise RatchetError(f"{source}: allowlist.paths must be a list of strings")
    return frozenset(paths)


def _sonar_exclusion_values(line: str) -> frozenset[str] | None:
    """The exclusion set on a ``sonar.coverage.exclusions=...`` line, else ``None``."""
    key, _, value = line.partition("=")
    if key.strip() != "sonar.coverage.exclusions":
        return None
    return frozenset(part.strip() for part in value.split(",") if part.strip())


def _parse_sonar_coverage_exclusions(text: str, source: str) -> frozenset[str]:
    found: frozenset[str] | None = None
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        values = _sonar_exclusion_values(line)
        if values is None:
            continue
        if found is not None:
            raise RatchetError(f"{source}:{lineno}: duplicate sonar.coverage.exclusions property")
        found = values
    if found is None:
        raise RatchetError(f"{source}: no sonar.coverage.exclusions property")
    return found


#: The changed-lines gate whose measurement-boundary exclusions the sonar
#: coverage exclusions may mirror (read at the BASE revision only).
_COVERAGE_GATE_SCRIPT = "scripts/run_coverage_gate.py"


def _parse_coverage_gate_exclude_patterns(text: str, source: str) -> frozenset[str]:
    """Parse ``_EXCLUDE_PATTERNS`` from the coverage-gate source via ``ast``.

    The script is never imported or executed. A missing, unparseable,
    non-literal or duplicated declaration yields the EMPTY set (fail-safe to no
    exemptions) so a malformed base gate can never widen the sonar ratchet.
    """
    try:
        tree = ast.parse(text, filename=source)
    except SyntaxError:
        return frozenset()
    found: list[ast.expr | None] = [value_node for node in tree.body for targets, value_node in [_assignment_targets(node)] for target in targets if isinstance(target, ast.Name) and target.id == "_EXCLUDE_PATTERNS"]
    if len(found) != 1 or found[0] is None:
        return frozenset()
    try:
        literal = ast.literal_eval(found[0])
    except (ValueError, TypeError, SyntaxError):
        return frozenset()
    if not isinstance(literal, (list, tuple, set, frozenset)):
        return frozenset()
    if not all(isinstance(entry, str) for entry in literal):
        return frozenset()
    return frozenset(literal)


def _is_safe_relative_glob(pattern: str) -> bool:
    """True for a repo-relative path/glob with no traversal or malformed segments."""
    if not pattern or pattern.startswith("/") or "\\" in pattern:
        return False
    if any(char.isspace() for char in pattern):
        return False
    segments = pattern.split("/")
    return all(segment and segment not in {".", ".."} for segment in segments)


def _gate_pattern_subsuming(pattern: str, gate_patterns: frozenset[str]) -> str | None:
    """Return the base gate pattern that subsumes *pattern*, else ``None``.

    Conservative by design: exact membership counts, or a gate directory glob
    ending in ``/**`` with a non-empty prefix subsumes ``<prefix>``, the glob
    itself, or any safe repo-relative path under ``<prefix>/``. No sample-path
    fnmatch is used, so an unrelated or traversal pattern is never allowed.
    """
    if pattern in gate_patterns:
        return pattern
    if not _is_safe_relative_glob(pattern):
        return None
    for gate_pattern in sorted(gate_patterns):
        if not gate_pattern.endswith("/**"):
            continue
        prefix = gate_pattern[:-3]
        if not prefix or not _is_safe_relative_glob(prefix):
            continue
        if pattern in {prefix, f"{prefix}/**"} or pattern.startswith(f"{prefix}/"):
            return gate_pattern
    return None


def _sonar_coverage_exclusions_with_gate_mirror(
    repo_root: Path,
    rev: str,
    base: frozenset[str],
    current: frozenset[str],
) -> tuple[list[str], list[str]]:
    """Allow a sonar coverage exclusion only when the BASE gate already excludes it.

    An added ``sonar.coverage.exclusions`` pattern is a loosening unless it
    mirrors a measurement boundary in the BASE revision's
    ``scripts/run_coverage_gate.py`` ``_EXCLUDE_PATTERNS``. The gate file is read
    from ``rev`` (never the working tree), so a change cannot grant itself an
    exemption by widening the gate alongside the sonar file. Missing or
    unparseable base gate content exempts nothing.
    """
    added = sorted(current - base)
    if not added:
        return [], []
    gate_text = read_baseline_at_rev(repo_root, rev, _COVERAGE_GATE_SCRIPT)
    gate_patterns = _parse_coverage_gate_exclude_patterns(gate_text, source=f"{_COVERAGE_GATE_SCRIPT}@{rev}") if gate_text is not None else frozenset()
    findings: list[str] = []
    evidence: list[str] = []
    for pattern in added:
        gate_pattern = _gate_pattern_subsuming(pattern, gate_patterns)
        if gate_pattern is not None:
            evidence.append(f"ALLOWED {pattern} via {_COVERAGE_GATE_SCRIPT} _EXCLUDE_PATTERNS {gate_pattern}")
        else:
            findings.append(f"ADDED {pattern} (not in the base sonar.coverage.exclusions at {rev}, and not covered by {_COVERAGE_GATE_SCRIPT} _EXCLUDE_PATTERNS at {rev})")
    return findings, evidence


_SONAR_ISSUE_KEYS = ("bug", "vulnerability", "code_smell")


def _parse_sonar_issue_baseline(text: str, source: str) -> dict[str, int]:
    """The committed unresolved-issue count per type; a count may only shrink.

    ``sonar-issue-baseline.json`` stores one count per issue type. Whether the
    wired gate is the PR-scoped ``--pull-request`` check reading this baseline
    or a project-total read, raising a count is what makes the gate tolerate
    more issues, so a PR must not be able to lift it in the same change to make
    itself green. A missing key, an unknown key or a non-integer count fails
    closed so a malformed file can never silently disable the comparison.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object")
    unknown = sorted(set(payload) - set(_SONAR_ISSUE_KEYS))
    if unknown:
        raise RatchetError(f"{source}: unexpected key(s) {unknown}; expected only {list(_SONAR_ISSUE_KEYS)}")
    counts: dict[str, int] = {}
    for key in _SONAR_ISSUE_KEYS:
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RatchetError(f"{source}: {key!r} must be a non-negative integer, got {value!r}")
        counts[key] = value
    return counts


def _sonar_issue_loosenings(base: dict[str, int], current: dict[str, int]) -> list[str]:
    """A raised unresolved-issue count is a loosening; a lower one is a tightening."""
    findings: list[str] = []
    for key in _SONAR_ISSUE_KEYS:
        base_count = base.get(key, 0)
        current_count = current.get(key, 0)
        if current_count > base_count:
            findings.append(f"{key}: baseline raised from {base_count} to {current_count} (raising the tolerated issue count is looser)")
    return findings


_COMPLEXITY_BUDGET_DIMENSIONS = frozenset({"lines", "maxFunctionComplexity"})


def _complexity_budget_entry(path: str, entry: Any, source: str) -> dict[str, int]:
    """Validate one complexity-budget entry and return its ``{dimension: allowance}``."""
    if not isinstance(path, str) or not path.startswith("frontend/src/"):
        raise RatchetError(f"{source}: entry key {path!r} must be a repo-relative path under frontend/src/")
    if not isinstance(entry, dict) or not entry:
        raise RatchetError(f"{source}: entry {path!r} must be a non-empty object")
    unknown = set(entry) - _COMPLEXITY_BUDGET_DIMENSIONS
    if unknown:
        raise RatchetError(f"{source}: entry {path!r} has unknown key(s): {sorted(unknown)}")
    pinned: dict[str, int] = {}
    for dimension, value in entry.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise RatchetError(f"{source}: entry {path!r}.{dimension} must be a positive integer")
        pinned[dimension] = value
    return pinned


def _parse_complexity_budget(text: str, source: str) -> dict[str, dict[str, int]]:
    """The frontend complexity budget: ``path -> {dimension: allowance}``.

    Mirrors the shape validated by ``frontend/complexity-budget.json``'s own
    spec so a hand-edited budget the gate would reject is also rejected here.
    """
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise RatchetError(f"{source}: must be a JSON object keyed by repo-relative path")
    return {path: _complexity_budget_entry(path, entry, source) for path, entry in raw.items()}


_READ_CREDENTIAL_KINDS = frozenset({"jwt_only", "shared_secret"})

#: Fields the read-credential allowlist header freezes. Each appears once.
_READ_CREDENTIAL_COUNT_FIELDS = (
    "read routes total",
    "jwt_only",
    "shared_secret",
    "any_credential",
    "public/exempt",
)


@dataclass(frozen=True)
class ReadCredentialAllowlist:
    """Parsed read-credential allowlist: entries, reasons/owners and header counts.

    ``entries`` maps ``(method, path) -> kind``; ``reasons`` and ``owners`` map
    the same key to the entry's freeform reason and optional fifth-field owner
    (``""`` for a legacy four-field entry). The counts are the frozen header.
    """

    entries: dict[tuple[str, str], str]
    counts: dict[str, int]
    reasons: dict[tuple[str, str], str] = dataclass_field(default_factory=dict)
    owners: dict[tuple[str, str], str] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class ReadCredentialApproval:
    """A human approval for justified ADDED ``jwt_only`` read-credential entries.

    An approval is never a branch-wide yes/no: it is bound to the owning PR and,
    on the merge-validation path, to the exact ``(method, path)`` entries it
    authorises.

    * ``pr_number`` is the owning PR for a single-PR event-payload approval
      (``0`` when unapproved). The validated diff of that event IS the PR, so
      the approval covers only the additions in that PR's own diff.
    * ``route_pr`` maps each explicitly approved ``(method, path)`` key to its
      owning PR number for the merge-validation marker (empty for the event
      path).
    * ``evidence`` names the approval provenance and is empty when unapproved.
    """

    pr_number: int = 0
    route_pr: dict[tuple[str, str], int] = dataclass_field(default_factory=dict)
    evidence: str = ""

    @property
    def approved(self) -> bool:
        return self.pr_number > 0 or bool(self.route_pr)

    def provenance(self, key: tuple[str, str]) -> str:
        """The provenance string for *key*, or ``""`` when it is not approved."""
        owner = self.route_pr.get(key)
        if owner is not None:
            return f"{self.evidence} for PR #{owner}"
        if self.pr_number:
            return f"{self.evidence} for PR #{self.pr_number}"
        return ""


_NO_READ_CREDENTIAL_APPROVAL = ReadCredentialApproval()


# ---------------------------------------------------------------------------
# Reviewed rename map (pure renames must not look like loosenings)
# ---------------------------------------------------------------------------
_RENAMES_TICKET_RE = re.compile(r"^FAR-\d+$")
_RENAME_REQUIRED_FIELDS = ("ratchet", "old", "new", "ticket", "reason", "evidence")
_RENAME_KEY_KINDS = {
    "read-credential-allowlist": "route",
    "duplicate-validation-predicate": "pair3",
}


@dataclass(frozen=True)
class RenameMapping:
    """One reviewed old-key -> new-key rename for a single ratchet."""

    ratchet: str
    old: Any
    new: Any
    ticket: str
    reason: str
    evidence: str


def _normalize_route_rename_key(value: Any, *, source: str) -> tuple[str, str]:
    """Validate and split a ``METHOD /path`` route mapping key."""
    if not isinstance(value, str):
        raise RatchetError(f"{source}: route mapping key must be a 'METHOD /path' string, got {value!r}")
    method, separator, path = value.partition(" ")
    if not separator or not method or not path or " " in path or "\t" in value:
        raise RatchetError(f"{source}: route mapping key {value!r} must name a full 'METHOD /path' pair")
    if method != method.upper() or not method.isalpha() or not path.startswith("/"):
        raise RatchetError(f"{source}: route mapping key {value!r} must be an uppercase HTTP method followed by an absolute path")
    return method, path


def _normalize_pair3_rename_key(value: Any, *, source: str) -> tuple[str, str, str]:
    """Validate a ``[family, left, right]`` predicate mapping key."""
    if not isinstance(value, list) or len(value) != 3 or not all(isinstance(part, str) and part for part in value):
        raise RatchetError(f"{source}: duplicate-predicate mapping key must be a 3-element list [family, left, right], got {value!r}")
    family, left, right = value
    return family, left, right


def _normalize_rename_key(ratchet_key: str, value: Any, *, source: str) -> Any:
    """Validate and normalize a mapping key for *ratchet_key*.

    Most ratchets key on a plain string. The read-credential allowlist keys on
    ``(method, path)`` and must map full method/path pairs (never a bare path),
    and the duplicate-validation-predicate baseline keys on a
    ``(family, left, right)`` member tuple.
    """
    kind = _RENAME_KEY_KINDS.get(ratchet_key, "string")
    if kind == "route":
        return _normalize_route_rename_key(value, source=source)
    if kind == "pair3":
        return _normalize_pair3_rename_key(value, source=source)
    if not isinstance(value, str) or not value:
        raise RatchetError(f"{source}: mapping key must be a non-empty string, got {value!r}")
    return value


def _rename_mapping_fields(index: int, raw: Any, *, source: str) -> dict[str, Any]:
    prefix = f"{source}: mappings[{index}]"
    if not isinstance(raw, dict):
        raise RatchetError(f"{prefix}: mapping must be a JSON object, got {raw!r}")
    missing = [field for field in _RENAME_REQUIRED_FIELDS if field not in raw]
    if missing:
        raise RatchetError(f"{prefix}: missing required field(s) {missing}")
    unknown = sorted(set(raw) - set(_RENAME_REQUIRED_FIELDS))
    if unknown:
        raise RatchetError(f"{prefix}: unknown field(s) {unknown}")
    for field in _RENAME_REQUIRED_FIELDS:
        if field in {"old", "new"}:
            continue
        value = raw[field]
        if not isinstance(value, str) or not value.strip():
            raise RatchetError(f"{prefix}: field {field!r} must be a non-empty string, got {value!r}")
    return raw


def _rename_mapping_ratchet(index: int, ratchet_key: str, *, source: str, known: set[str]) -> None:
    if ratchet_key not in known:
        raise RatchetError(f"{source}: mappings[{index}]: unknown ratchet {ratchet_key!r}")


def _rename_mapping_pair(
    index: int,
    ratchet_key: str,
    raw: dict[str, Any],
    *,
    source: str,
) -> tuple[Any, Any]:
    old = _normalize_rename_key(ratchet_key, raw["old"], source=f"{source}: mappings[{index}]")
    new = _normalize_rename_key(ratchet_key, raw["new"], source=f"{source}: mappings[{index}]")
    if old == new:
        raise RatchetError(f"{source}: mappings[{index}]: old and new keys must differ ({old!r})")
    return old, new


def _rename_mapping(
    index: int,
    raw: Any,
    *,
    source: str,
    known: set[str],
) -> RenameMapping:
    fields = _rename_mapping_fields(index, raw, source=source)
    ratchet_key = fields["ratchet"]
    _rename_mapping_ratchet(index, ratchet_key, source=source, known=known)
    ticket = fields["ticket"]
    if not _RENAMES_TICKET_RE.match(ticket):
        raise RatchetError(f"{source}: mappings[{index}]: ticket must look like FAR-1234, got {ticket!r}")
    old, new = _rename_mapping_pair(index, ratchet_key, fields, source=source)
    return RenameMapping(
        ratchet=ratchet_key,
        old=old,
        new=new,
        ticket=ticket,
        reason=fields["reason"],
        evidence=fields["evidence"],
    )


def _check_rename_mapping_conflicts(ratchet_key: str, mappings: list[RenameMapping], *, source: str) -> None:
    """Reject duplicate, ambiguous and chained mappings within one ratchet."""
    seen: set[tuple[Any, Any]] = set()
    old_to_new: dict[Any, Any] = {}
    new_to_old: dict[Any, Any] = {}
    for mapping in mappings:
        pair = (mapping.old, mapping.new)
        if pair in seen:
            raise RatchetError(f"{source}: duplicate rename mapping for [{ratchet_key}] {mapping.old!r} -> {mapping.new!r}")
        seen.add(pair)
        if mapping.old in old_to_new and old_to_new[mapping.old] != mapping.new:
            raise RatchetError(f"{source}: ambiguous rename mapping for [{ratchet_key}] old key {mapping.old!r} maps to both {old_to_new[mapping.old]!r} and {mapping.new!r}")
        if mapping.new in new_to_old and new_to_old[mapping.new] != mapping.old:
            raise RatchetError(f"{source}: ambiguous rename mapping for [{ratchet_key}] new key {mapping.new!r} is claimed by both {new_to_old[mapping.new]!r} and {mapping.old!r}")
        old_to_new[mapping.old] = mapping.new
        new_to_old[mapping.new] = mapping.old
    chained = sorted(map(str, set(old_to_new) & set(new_to_old)))
    if chained:
        raise RatchetError(f"{source}: chained rename mapping(s) for [{ratchet_key}]: {chained} appear as both old and new keys")


def parse_rename_mappings(text: str, *, source: str = RENAMES_PATH) -> dict[str, tuple[RenameMapping, ...]]:
    """Parse and validate the reviewed rename map JSON.

    Raises ``RatchetError`` on malformed JSON, a missing required field, a
    missing/unknown ratchet, an invalid key shape, duplicate/ambiguous/chained
    mappings. Key proofs against the actual base/current baseline are checked
    later by ``_apply_rename_mappings`` where both parses are available.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object")
    if payload.get("version") != 1:
        raise RatchetError(f"{source}: expected 'version': 1, got {payload.get('version')!r}")
    if "mappings" not in payload:
        raise RatchetError(f"{source}: missing required field 'mappings'")
    unknown_top = sorted(set(payload) - {"version", "mappings"})
    if unknown_top:
        raise RatchetError(f"{source}: unknown top-level field(s) {unknown_top}")
    raw_mappings = payload["mappings"]
    if not isinstance(raw_mappings, list):
        raise RatchetError(f"{source}: 'mappings' must be a list")
    known = {ratchet.key for ratchet in RATCHETS}
    grouped: dict[str, list[RenameMapping]] = {}
    for index, raw in enumerate(raw_mappings):
        mapping = _rename_mapping(index, raw, source=source, known=known)
        grouped.setdefault(mapping.ratchet, []).append(mapping)
    for ratchet_key, mappings in grouped.items():
        _check_rename_mapping_conflicts(ratchet_key, mappings, source=source)
    return {ratchet_key: tuple(mappings) for ratchet_key, mappings in grouped.items()}


def _load_rename_mappings(repo_root: Path) -> dict[str, tuple[RenameMapping, ...]]:
    """Load the working tree's reviewed rename map; absent means no renames."""
    path = repo_root / RENAMES_PATH
    if not path.exists():
        return {}
    if not path.is_file():
        raise RatchetError(f"rename map {RENAMES_PATH!r} exists but is not a regular file")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RatchetError(f"could not read rename map {RENAMES_PATH!r}: {exc}") from exc
    return parse_rename_mappings(text, source=RENAMES_PATH)


def _rename_keys_of(value: Any, *, ratchet_key: str) -> set[Any]:
    if isinstance(value, ReadCredentialAllowlist):
        return set(value.entries)
    if isinstance(value, dict):
        return set(value)
    if isinstance(value, (set, frozenset)):
        return set(value)
    raise RatchetError(f"ratchet {ratchet_key!r} does not support rename mappings (unsupported parsed shape {type(value).__name__})")


def _load_inherited_rename_keys(repo_root: Path, rev: str) -> frozenset[tuple[str, Any, Any]]:
    """Mappings that already existed in the base revision's rename map.

    An inherited mapping whose old key is gone from both base and current is a
    durable historical record (the rename landed): there is nothing to remap.
    Mappings introduced by THIS change are never skipped - they must pass the
    full old/new proof. A malformed base map is treated as no inherited map so
    the current branch's mappings are still checked strictly.
    """
    try:
        base_text = read_baseline_at_rev(repo_root, rev, RENAMES_PATH)
    except RatchetError:
        return frozenset()
    if base_text is None:
        return frozenset()
    try:
        parsed = parse_rename_mappings(base_text, source=f"{RENAMES_PATH}@{rev}")
    except RatchetError:
        return frozenset()
    return frozenset((mapping.ratchet, mapping.old, mapping.new) for mappings in parsed.values() for mapping in mappings)


def _drop_inherited_retired_mappings(
    ratchet_key: str,
    base: Any,
    current: Any,
    mappings: tuple[RenameMapping, ...],
    inherited_rename_keys: frozenset[tuple[str, Any, Any]],
) -> tuple[RenameMapping, ...]:
    """Drop inherited mappings whose old key is already gone from base and current."""
    if not inherited_rename_keys or not mappings:
        return mappings
    base_keys = _rename_keys_of(base, ratchet_key=ratchet_key)
    current_keys = _rename_keys_of(current, ratchet_key=ratchet_key)
    return tuple(mapping for mapping in mappings if not ((mapping.ratchet, mapping.old, mapping.new) in inherited_rename_keys and mapping.old not in base_keys and mapping.old not in current_keys))


def _validate_rename_mapping_proofs(
    ratchet_key: str,
    base: Any,
    current: Any,
    mappings: tuple[RenameMapping, ...],
) -> None:
    """Prove each mapping is a pure rename between the base and current parses."""
    base_keys = _rename_keys_of(base, ratchet_key=ratchet_key)
    current_keys = _rename_keys_of(current, ratchet_key=ratchet_key)
    for mapping in mappings:
        if mapping.old not in base_keys:
            raise RatchetError(f"[{ratchet_key}] rename mapping old key {mapping.old!r} is missing from the base baseline")
        if mapping.old in current_keys:
            raise RatchetError(f"[{ratchet_key}] rename mapping old key {mapping.old!r} is still present in the working tree")
        if mapping.new in base_keys:
            raise RatchetError(f"[{ratchet_key}] rename mapping new key {mapping.new!r} is already present in the base baseline")
        if mapping.new not in current_keys:
            raise RatchetError(f"[{ratchet_key}] rename mapping new key {mapping.new!r} is missing from the working tree")


def _apply_rename_mappings(
    ratchet_key: str,
    base: Any,
    current: Any,
    mappings: tuple[RenameMapping, ...],
) -> Any:
    """Validate *mappings* and rewrite the BASE keys old -> new before comparison.

    Rewriting the base preserves the prior count/allowance/kind under the new
    key, so the comparator still fails any raised count, added member or changed
    kind on the renamed key.
    """
    if not mappings:
        return base
    _validate_rename_mapping_proofs(ratchet_key, base, current, mappings)
    if isinstance(base, ReadCredentialAllowlist):
        entries = dict(base.entries)
        reasons = dict(base.reasons)
        owners = dict(base.owners)
        for mapping in mappings:
            kind = entries.pop(mapping.old)
            entries[mapping.new] = kind
            reasons[mapping.new] = reasons.pop(mapping.old)
            owners[mapping.new] = owners.pop(mapping.old)
        return ReadCredentialAllowlist(entries=entries, counts=dict(base.counts), reasons=reasons, owners=owners)
    if isinstance(base, dict):
        renamed = dict(base)
        for mapping in mappings:
            renamed[mapping.new] = renamed.pop(mapping.old)
        return renamed
    if isinstance(base, frozenset):
        entries = set(base)
        for mapping in mappings:
            entries.remove(mapping.old)
            entries.add(mapping.new)
        return frozenset(entries)
    raise RatchetError(f"ratchet {ratchet_key!r} does not support rename mappings (unsupported parsed shape {type(base).__name__})")


def _transport_violation_entry(node: str, entry: Any, source: str) -> tuple[str, str, str]:
    """Validate one violations entry and return its ``(node, kind, fingerprint)`` token."""
    if not isinstance(entry, dict):
        raise RatchetError(f"{source}: {node!r} entry {entry!r} is not an object (legacy kind-only entry)")
    kind = entry.get("kind")
    fingerprint = entry.get("fingerprint")
    if not isinstance(kind, str) or not isinstance(fingerprint, str) or not fingerprint:
        raise RatchetError(f"{source}: {node!r} entry {entry!r} needs a kind and a fingerprint")
    return node, kind, fingerprint


def _parse_transport_policy_violations(text: str, source: str) -> frozenset[tuple[str, str, str]]:
    """The ``(nodeid, kind, fingerprint)`` identities a strict-policy baseline records.

    Comparing identities rather than per-node counts is what stops one closed
    hole being re-opened by editing a node's kind list: an added fingerprint is
    an added tolerated violation. A removed one is a tightening and passes.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object")
    violations = payload.get("violations")
    if not isinstance(violations, dict):
        raise RatchetError(f"{source}: 'violations' must be an object")
    tokens: set[tuple[str, str, str]] = set()
    for node, entries in violations.items():
        if not isinstance(node, str) or not isinstance(entries, list):
            raise RatchetError(f"{source}: malformed violations entry for {node!r}")
        for entry in entries:
            tokens.add(_transport_violation_entry(node, entry, source))
    return frozenset(tokens)


def _parse_contract_roundtrip_uncovered_routes(text: str, source: str) -> frozenset[str]:
    """The ``uncovered_routes`` set from the contract round-trip baseline.

    Each entry is one ``"<method> <path>"`` route id the round-trip ratchet
    tolerates *without* an executable case. The baseline is shrink-only: an
    added route is a new tolerated gap (the ratchet that asks "did this PR
    change a route's handler without a case?" would otherwise be dodged by
    adding that route to the baseline), while removing one is a tightening.
    Route ids are compared PER ENTRY, not per count - swapping one route for
    another keeps the total constant and is exactly the loosening that matters.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object")
    routes = payload.get("uncovered_routes")
    if not isinstance(routes, list) or not all(isinstance(route, str) for route in routes):
        raise RatchetError(f"{source}: 'uncovered_routes' must be a list of strings")
    duplicates = sorted(route for route, count in Counter(routes).items() if count > 1)
    if duplicates:
        raise RatchetError(f"{source}: duplicate uncovered_routes entries: {duplicates}")
    return frozenset(routes)


_MUTATION_TICKET_RE = re.compile(r"^FAR-\d+$")
_MUTATION_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _mutation_payload(text: str, source: str) -> dict[str, Any]:
    """Parse the shared mutation baseline envelope (``version`` + two sections)."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object")
    if payload.get("version") != 1:
        raise RatchetError(f"{source}: expected 'version': 1, got {payload.get('version')!r}")
    return payload


def _mutation_reviewed(entry: Any, *, source: str, name: str) -> None:
    """Every mutation-baseline entry names its triage ticket and review date."""
    if not isinstance(entry, dict):
        raise RatchetError(f"{source}: entry {name!r} must be an object")
    ticket = entry.get("ticket")
    reviewed = entry.get("reviewed")
    if not isinstance(ticket, str) or not _MUTATION_TICKET_RE.match(ticket):
        raise RatchetError(f"{source}: entry {name!r} needs a 'ticket' like FAR-1234, got {ticket!r}")
    if not isinstance(reviewed, str) or not _MUTATION_DATE_RE.match(reviewed):
        raise RatchetError(f"{source}: entry {name!r} needs a 'reviewed' ISO date, got {reviewed!r}")
    try:
        date.fromisoformat(reviewed)
    except ValueError as exc:
        raise RatchetError(f"{source}: entry {name!r} has an invalid 'reviewed' date: {reviewed!r}") from exc


def _parse_mutation_survivors(text: str, source: str) -> frozenset[str]:
    """The tolerated survivor keys; adding one is the loosening this ratchet blocks."""
    payload = _mutation_payload(text, source)
    survivors = payload.get("survivors", {})
    if not isinstance(survivors, dict):
        raise RatchetError(f"{source}: 'survivors' must be an object keyed by mutant name")
    for name, entry in survivors.items():
        if not isinstance(name, str) or "__mutmut_" not in name:
            raise RatchetError(f"{source}: survivor key {name!r} is not a mutmut mutant name")
        _mutation_reviewed(entry, source=source, name=name)
    return frozenset(survivors)


def _parse_mutation_kill_rate(text: str, source: str) -> dict[str, float]:
    """The per-module kill-rate floors; lowering one is a loosening."""
    payload = _mutation_payload(text, source)
    rates = payload.get("kill_rate", {})
    if not isinstance(rates, dict):
        raise RatchetError(f"{source}: 'kill_rate' must be an object keyed by module")
    floors: dict[str, float] = {}
    for module, entry in rates.items():
        if not isinstance(module, str) or not module:
            raise RatchetError(f"{source}: kill_rate key {module!r} must be a module name")
        _mutation_reviewed(entry, source=source, name=module)
        value = entry.get("min_rate")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0.0 <= float(value) <= 1.0:
            raise RatchetError(f"{source}: kill_rate[{module!r}].min_rate must be a number in [0, 1], got {value!r}")
        floors[module] = float(value)
    return floors


def _parse_mutation_equivalents(text: str, source: str) -> dict[str, dict[str, Any]]:
    """The reviewed-equivalent register: ``mutant_name -> entry`` (FAR-3174).

    A DISTINCT class from ``survivors``. Where an added survivor is a loosening
    (it tolerates an untested change), an added *reviewed equivalent* is not: the
    mutant is provably behaviour-equivalent, so exempting it removes no test
    strength. This ratchet therefore does NOT flag size - it enforces the one
    invariant that makes the register an honest exemption rather than a dumping
    ground: every entry must carry its review (a ``justification`` and an
    ``owner`` ticket). Whether a registered mutant still *exists* is checked by
    the mutation gate (``run_diff_mutation.py``), which is the only place the
    generated mutants are available; a stale entry there fails the run.
    """
    payload = _mutation_payload(text, source)
    equivalents = payload.get("equivalent_survivors", {})
    if not isinstance(equivalents, dict):
        raise RatchetError(f"{source}: 'equivalent_survivors' must be an object keyed by mutant name")
    parsed: dict[str, dict[str, Any]] = {}
    for name, entry in equivalents.items():
        if not isinstance(name, str) or "__mutmut_" not in name:
            raise RatchetError(f"{source}: equivalent_survivors key {name!r} is not a mutmut mutant name")
        if not isinstance(entry, dict):
            raise RatchetError(f"{source}: equivalent_survivors entry {name!r} must be an object")
        parsed[name] = entry
    return parsed


def _mutation_equivalent_loosenings(base: dict[str, dict[str, Any]], current: dict[str, dict[str, Any]]) -> list[str]:
    """An equivalent entry that lost its review is a loosening; a reviewed entry is not.

    Additions of well-formed (justified + owned) entries pass - that is the whole
    point of the class - and so do removals (a tightening). What fails is an entry
    that no longer carries a non-empty ``justification`` or an ``owner`` like
    ``FAR-1234``: an unexplained exemption is exactly the "loser baseline" this
    guard exists to prevent. Missing-review is flagged on the CURRENT entry only,
    so an entry malformed at the base but clean now is a tightening.
    """
    findings: list[str] = []
    for name in sorted(current):
        entry = current[name]
        justification = entry.get("justification")
        owner = entry.get("owner")
        if not isinstance(justification, str) or not justification.strip():
            findings.append(f"{name}: equivalent_survivors entry has no 'justification' (an unreviewed exemption is a loosening)")
        if not isinstance(owner, str) or not _MUTATION_TICKET_RE.match(owner):
            findings.append(f"{name}: equivalent_survivors entry has no 'owner' ticket like FAR-1234, got {owner!r}")
    return findings


def _read_credential_header_counts(text: str, source: str) -> dict[str, int]:
    """The frozen counts from the ``#`` header block, exactly one of each."""
    header = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
    counts: dict[str, int] = {}
    for field in _READ_CREDENTIAL_COUNT_FIELDS:
        matches = re.findall(rf"{re.escape(field)}:\s*(\d+)", header)
        if len(matches) != 1:
            raise RatchetError(f"{source}: frozen header needs exactly one '{field}: <int>', found {len(matches)}")
        counts[field] = int(matches[0])
    return counts


def _assert_read_credential_counts(text: str, source: str, entries: dict[tuple[str, str], str]) -> dict[str, int]:
    """Tie the header's frozen counts to the parsed entries (fail closed on drift)."""
    counts = _read_credential_header_counts(text, source)
    actual = {kind: sum(1 for entry_kind in entries.values() if entry_kind == kind) for kind in _READ_CREDENTIAL_KINDS}
    for kind in sorted(_READ_CREDENTIAL_KINDS):
        if actual[kind] != counts[kind]:
            raise RatchetError(f"{source}: frozen header says {counts[kind]} {kind} entries, but the file declares {actual[kind]}")
    four_way = counts["jwt_only"] + counts["shared_secret"] + counts["any_credential"] + counts["public/exempt"]
    if four_way != counts["read routes total"]:
        raise RatchetError(f"{source}: frozen header is inconsistent: read routes total {counts['read routes total']} != {four_way} (jwt_only + shared_secret + any_credential + public/exempt)")
    return counts


def _parse_read_credential_entry(raw: str, source: str, lineno: int) -> tuple[str, str, str, str, str]:
    """Parse and validate one allowlist entry line.

    Returns ``(kind, method, path, reason, owner)``. The fifth ``owner`` field
    is optional only for legacy four-field entries (parsed with ``owner=""``);
    a five-field entry with an empty owner is malformed. Fewer than four or
    more than five fields, an unknown kind and an empty reason fail closed.
    """
    fields = [part.strip() for part in raw.split("\t")]
    if len(fields) not in (4, 5):
        raise RatchetError(f"{source}:{lineno}: expected 4 tab-separated fields (<kind>\t<method>\t<path>\t<reason>) or 5 with a named owner, got {len(fields)}: {raw!r}")
    kind, method, path, reason = fields[:4]
    owner = fields[4] if len(fields) == 5 else ""
    if len(fields) == 5 and not owner:
        raise RatchetError(f"{source}:{lineno}: 5-field entry needs a non-empty owner: {raw!r}")
    if kind not in _READ_CREDENTIAL_KINDS:
        raise RatchetError(f"{source}:{lineno}: unknown credential kind {kind!r} (expected one of {sorted(_READ_CREDENTIAL_KINDS)}): {raw!r}")
    if not method or not path:
        raise RatchetError(f"{source}:{lineno}: entry needs a non-empty method and path: {raw!r}")
    if not reason:
        raise RatchetError(f"{source}:{lineno}: entry needs a reason: {raw!r}")
    return kind, method, path, reason, owner


def _parse_read_credential_allowlist(text: str, source: str) -> ReadCredentialAllowlist:
    """Parse allowlist entries plus the frozen header counts.

    One entry per route, tab-separated::

        <kind>\t<method>\t<path>\t<reason>[\t<owner>]

    The fifth ``owner`` field is optional only for legacy four-field entries
    (parsed with ``owner=""``); a five-field entry with an empty owner is
    malformed. Fewer than four or more than five fields, an unknown kind, an
    empty reason or a duplicate route fail closed. The frozen header counts are
    asserted against the entries here, so a number edited on its own (or kept
    inconsistent with an added entry) cannot diverge from the file silently.
    """
    entries: dict[tuple[str, str], str] = {}
    reasons: dict[tuple[str, str], str] = {}
    owners: dict[tuple[str, str], str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        kind, method, path, reason, owner = _parse_read_credential_entry(raw, source, lineno)
        key = (method, path)
        if key in entries:
            raise RatchetError(f"{source}:{lineno}: duplicate allowlist entry for {method} {path}")
        entries[key] = kind
        reasons[key] = reason
        owners[key] = owner
    counts = _assert_read_credential_counts(text, source, entries)
    return ReadCredentialAllowlist(entries=entries, counts=counts, reasons=reasons, owners=owners)


# ---------------------------------------------------------------------------
# Loosening comparisons (direction is explicit in the function name)
# ---------------------------------------------------------------------------
def _counted_loosenings(base: Any, current: Any) -> list[str]:
    added, raised = compare(base, current)
    findings = [f"RAISED {path}: {new} > {old} (base)" for path, old, new in raised]
    findings.extend(f"ADDED {path}: not in the base baseline" for path in added)
    return findings


def _added_set_loosenings(base: Any, current: Any) -> list[str]:
    return [f"ADDED {entry}" for entry in sorted(current - base)]


def _mutation_kill_rate_loosenings(base: dict[str, float], current: dict[str, float]) -> list[str]:
    """A module's committed kill-rate floor may only rise.

    Removing a floor or lowering one lets the weekly trend regress silently -
    that is the loosening. A NEW module with a reviewed floor is not a loosening
    of an existing gate (it widens coverage, and its floor is reviewed on the
    ticket like every other entry).
    """
    findings: list[str] = []
    for module in sorted(base):
        if module not in current:
            findings.append(f"floor for {module!r} was REMOVED (base {base[module]:.3f})")
        elif current[module] < base[module]:
            findings.append(f"floor for {module!r} was LOWERED: {current[module]:.3f} < {base[module]:.3f} (lower = looser)")
    return findings


def _complexity_budget_loosenings(base: dict[str, dict[str, int]], current: dict[str, dict[str, int]]) -> list[str]:
    """The complexity budget may only shrink.

    A loosening is a NEW entry (an allowance that did not exist before), a NEW
    pinned dimension on an existing entry, or a RAISED value. Removals and
    lowerings are tightenings. (New-file entries are dropped before this runs
    for the ratchet guard; the writer refuses every add regardless.)
    """
    findings: list[str] = []
    for path in sorted(current):
        before = base.get(path)
        if before is None:
            findings.append(f"ADDED {path}: not in the base complexity budget")
            continue
        for dimension in sorted(current[path]):
            value = current[path][dimension]
            was = before.get(dimension)
            if was is None:
                findings.append(f"ADDED {path}.{dimension} = {value} (was ceiling-policed only)")
            elif value > was:
                findings.append(f"RAISED {path}.{dimension}: {value} > {was}")
    return findings


def _load_pr_event_payload(event_name: str, event_path: str) -> dict[str, Any]:
    """Load the trusted PR event payload, failing closed on any problem."""
    if not event_path:
        raise RatchetError(f"read-credential approval: GITHUB_EVENT_NAME={event_name!r} is a PR event but GITHUB_EVENT_PATH is not set")
    try:
        text = Path(event_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RatchetError(f"read-credential approval: could not read GITHUB_EVENT_PATH {event_path!r}: {exc}") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"read-credential approval: GITHUB_EVENT_PATH {event_path!r} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"read-credential approval: GITHUB_EVENT_PATH {event_path!r} must contain a JSON object")
    if "pull_request" not in payload:
        raise RatchetError(f"read-credential approval: GITHUB_EVENT_NAME={event_name!r} payload has no 'pull_request' object")
    return payload


def _read_pull_request_approval_payload(payload: dict[str, Any]) -> tuple[int, list[str]]:
    """Validate the ``pull_request`` object and return its number and label names."""
    pull_request = payload["pull_request"]
    if not isinstance(pull_request, dict):
        raise RatchetError(f"read-credential approval: event payload 'pull_request' must be an object, got {type(pull_request).__name__}")
    number = pull_request.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise RatchetError(f"read-credential approval: event payload 'pull_request.number' must be a positive integer, got {number!r}")
    labels = pull_request.get("labels")
    if not isinstance(labels, list):
        raise RatchetError("read-credential approval: event payload 'pull_request.labels' must be a list")
    names: list[str] = []
    for label in labels:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            raise RatchetError("read-credential approval: every pull_request label must be an object with a string 'name'")
        names.append(label["name"])
    return number, names


def _read_credential_event_approval(event_name: str, event_path: str) -> ReadCredentialApproval:
    """Read the per-PR approval label from the trusted GitHub event payload.

    Only a ``pull_request``/``pull_request_target`` event is approval-bearing; a
    ``push`` or other event name never yields approval, whatever its payload.
    For a PR event the payload is read strictly: a missing path, unreadable
    file, invalid JSON, non-object payload, missing/malformed
    ``pull_request.number``, ``labels`` or label entry fails closed. The
    approval is bound to the event's PR number. Absent label means unapproved.
    """
    if event_name not in _GITHUB_PR_EVENT_NAMES:
        return _NO_READ_CREDENTIAL_APPROVAL
    payload = _load_pr_event_payload(event_name, event_path)
    number, names = _read_pull_request_approval_payload(payload)
    if READ_CREDENTIAL_APPROVAL_LABEL in names:
        return ReadCredentialApproval(pr_number=number, evidence=f"PR approval label {READ_CREDENTIAL_APPROVAL_LABEL}")
    return _NO_READ_CREDENTIAL_APPROVAL


def _merge_env_approval_entry(entry: Any, route_pr: dict[tuple[str, str], int], raw_value: str) -> None:
    """Validate one ``{"pr", "routes"}`` marker entry and record its routes."""
    if not isinstance(entry, dict) or set(entry) != _READ_CREDENTIAL_ENV_APPROVAL_KEYS:
        raise RatchetError(f"read-credential approval: malformed {READ_CREDENTIAL_APPROVAL_ENV_VAR} value {raw_value!r}: each approval must be an object with exactly 'pr' and 'routes'")
    pr_number = entry["pr"]
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise RatchetError(f"read-credential approval: malformed {READ_CREDENTIAL_APPROVAL_ENV_VAR} value {raw_value!r}: 'pr' must be a positive integer, got {pr_number!r}")
    routes = entry["routes"]
    if not isinstance(routes, list) or not routes:
        raise RatchetError(f"read-credential approval: malformed {READ_CREDENTIAL_APPROVAL_ENV_VAR} value {raw_value!r}: 'routes' must be a non-empty list of 'METHOD /path' strings")
    for route in routes:
        key = _normalize_route_rename_key(route, source=f"read-credential approval: {READ_CREDENTIAL_APPROVAL_ENV_VAR} approval")
        previous = route_pr.get(key)
        if previous is not None and previous != pr_number:
            raise RatchetError(f"read-credential approval: route {key[0]} {key[1]} is approved for more than one PR (#{previous} and #{pr_number})")
        route_pr[key] = pr_number


def _read_credential_env_approval(value: str) -> ReadCredentialApproval:
    """Validate the explicit merge-validation caller approval marker.

    Absent, empty or ``false`` is unapproved. Otherwise the value must be a
    JSON array of ``{"pr": <positive int>, "routes": ["<METHOD> <path>", ...]}``
    objects; the approval covers only those exact routes, each bound to its
    owning PR. The former branch-wide ``true``/label form is malformed and
    fails closed, as does any other shape.
    """
    normalized = value.strip()
    if not normalized or normalized == "false":
        return _NO_READ_CREDENTIAL_APPROVAL
    try:
        payload = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"read-credential approval: malformed {READ_CREDENTIAL_APPROVAL_ENV_VAR} value {value!r} (expected a JSON array of {{'pr', 'routes'}} approvals, 'false' or absent): {exc}") from exc
    if not isinstance(payload, list):
        raise RatchetError(f"read-credential approval: malformed {READ_CREDENTIAL_APPROVAL_ENV_VAR} value {value!r} (expected a JSON array of {{'pr', 'routes'}} approvals)")
    route_pr: dict[tuple[str, str], int] = {}
    for entry in payload:
        _merge_env_approval_entry(entry, route_pr, value)
    if not route_pr:
        return _NO_READ_CREDENTIAL_APPROVAL
    return ReadCredentialApproval(route_pr=route_pr, evidence=f"{READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker")


def _read_credential_addition_approval() -> ReadCredentialApproval:
    """Resolve the per-PR approval marker from the event payload and env input.

    Both sources are validated before either is trusted, so a malformed marker
    fails closed even when the other source approves.
    """
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    env_value = os.environ.get(READ_CREDENTIAL_APPROVAL_ENV_VAR, "")
    event_approval = _read_credential_event_approval(event_name, event_path)
    env_approval = _read_credential_env_approval(env_value)
    if event_approval.approved:
        return event_approval
    return env_approval


def _read_credential_loosenings_with_approval(
    base: ReadCredentialAllowlist,
    current: ReadCredentialAllowlist,
    approval: ReadCredentialApproval,
) -> tuple[list[str], list[str]]:
    """Compare the read-credential allowlist, allowing an approved jwt_only addition.

    * An added ``shared_secret`` route under the SCIM mount is sanctioned.
    * Any other added route is a loosening unless approved, kind is
      ``jwt_only``, and the entry has a non-empty reason and owner. An added
      non-SCIM ``shared_secret`` route always fails, even with approval.
    * A kind change on an existing route always fails, even with approval.
    * Removed routes are tightenings and pass.

    Returns ``(findings, evidence)`` where evidence lines describe each
    approved addition for the run output. The reason text is not compared as
    identity (documentation only).
    """
    findings: list[str] = []
    evidence: list[str] = []
    for key in sorted(current.entries.keys() - base.entries.keys()):
        kind = current.entries[key]
        if kind == "shared_secret" and key[1].startswith(_SCIM_ROUTE_PREFIX):
            continue
        method, path = key
        if kind != "jwt_only":
            findings.append(f"ADDED {kind} {method} {path}: route not in the base allowlist, and a new shared_secret route outside {_SCIM_ROUTE_PREFIX} cannot be approved even with the PR approval label {READ_CREDENTIAL_APPROVAL_LABEL}; widen the route instead")
            continue
        provenance = approval.provenance(key)
        if not provenance:
            findings.append(
                f"ADDED jwt_only {method} {path}: route not in the base allowlist (a new non-mk_ read is a loosening). "
                f"Widen the route to accept an mk_ key, or for a genuinely new human-only admin read add a 5-field "
                f"entry with a reason and named owner and obtain the human-applied PR label "
                f"{READ_CREDENTIAL_APPROVAL_LABEL}"
            )
            continue
        reason = current.reasons.get(key, "")
        owner = current.owners.get(key, "")
        if not reason:
            findings.append(f"ADDED jwt_only {method} {path}: approved addition is missing a reason; a justified addition needs a reason and a named owner")
            continue
        if not owner:
            findings.append(f"ADDED jwt_only {method} {path}: approved addition is missing the named owner (5th tab-separated field); add the owner to the entry")
            continue
        evidence.append(f"ALLOWED ADDED jwt_only {method} {path} via {provenance}; owner {owner}")
    findings.extend(
        f"CHANGED {key[0]} {key[1]}: kind {base.entries[key]} -> {current.entries[key]} (a credential-surface change needs a human decision; the PR approval label {READ_CREDENTIAL_APPROVAL_LABEL} does not authorize a kind change)"
        for key in sorted(base.entries.keys() & current.entries.keys())
        if current.entries[key] != base.entries[key]
    )
    return findings, evidence


def _read_credential_loosenings(base: ReadCredentialAllowlist, current: ReadCredentialAllowlist) -> list[str]:
    """The shrink-only comparison (no approval context): additions and kind changes fail.

    Kept as the ``Ratchet.loosenings`` default for direct callers; the live
    guard uses ``_read_credential_context_check`` so an approved justified
    ``jwt_only`` addition can pass and its evidence is printed.
    """
    findings, _evidence = _read_credential_loosenings_with_approval(base, current, _NO_READ_CREDENTIAL_APPROVAL)
    return findings


def _read_credential_context_check(
    _repo_root: Path,
    _rev: str,
    base: ReadCredentialAllowlist,
    current: ReadCredentialAllowlist,
) -> tuple[list[str], list[str]]:
    """Read-credential ratchet comparison with the per-PR approval context."""
    approval = _read_credential_addition_approval()
    return _read_credential_loosenings_with_approval(base, current, approval)


def _lowered_floor_loosenings(base: dict[str, float], current: dict[str, float]) -> list[str]:
    findings: list[str] = []
    for key in sorted(base):
        if key not in current:
            findings.append(f"floor {key!r} was REMOVED (base {base[key]})")
        elif current[key] < base[key]:
            findings.append(f"floor {key!r} was LOWERED: {current[key]} < {base[key]} (lower = looser)")
    return findings


def _coverage_gate_loosenings(base: dict[str, float], current: dict[str, float]) -> list[str]:
    """Changed-lines floors lower = looser; TINY_DIFF_THRESHOLD higher = looser."""
    findings: list[str] = []
    for key in sorted(base):
        if key not in current:
            findings.append(f"{key} was REMOVED (base {base[key]})")
        elif key == "TINY_DIFF_THRESHOLD":
            if current[key] > base[key]:
                findings.append(f"TINY_DIFF_THRESHOLD was RAISED: {current[key]} > {base[key]} (bigger diff excused = looser)")
        elif current[key] < base[key]:
            findings.append(f"{key} was LOWERED: {current[key]} < {base[key]} (lower = looser)")
    return findings


def _vulture_loosenings(base: int, current: int) -> list[str]:
    if current > base:
        return [f"--min-confidence was RAISED: {current} > {base} (higher confidence = fewer findings = looser)"]
    return []


def _as_code_set(value: Any, *, option: str) -> set[str]:
    if value is _MISSING:
        return set()
    if isinstance(value, str):
        return {value}
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return set(value)
    raise RatchetError(f"mypy option {option!r} must be a string or list of strings, got {value!r}")


def _mypy_option_unchanged(base_value: Any, current_value: Any) -> bool:
    if base_value is _MISSING and current_value is _MISSING:
        return True
    return base_value is not _MISSING and current_value is not _MISSING and base_value == current_value


def _mypy_bool_loosening(module: str, option: str, base_value: Any, current_value: Any, *, loose_value: bool) -> list[str]:
    if current_value is not _MISSING and not isinstance(current_value, bool):
        raise RatchetError(f"mypy option {option!r} on {module!r} must be a boolean")
    if current_value is loose_value and base_value is not loose_value:
        return [f"{module}: {option} set to {'true' if loose_value else 'false'} (looser)"]
    return []


def _mypy_option_findings(module: str, option: str, base_value: Any, current_value: Any) -> list[str]:
    """The findings for one changed mypy option, or ``[]`` when it is not looser."""
    if option == "disable_error_code":
        added = _as_code_set(current_value, option=option) - _as_code_set(base_value, option=option)
        return [f"{module}: disable_error_code gained {code!r}" for code in sorted(added)]
    if option == "enable_error_code":
        removed = _as_code_set(base_value, option=option) - _as_code_set(current_value, option=option)
        return [f"{module}: enable_error_code lost {code!r} (looser)" for code in sorted(removed)]
    if option in _MYPY_LOOSE_WHEN_TRUE:
        return _mypy_bool_loosening(module, option, base_value, current_value, loose_value=True)
    if option in _MYPY_LOOSE_WHEN_FALSE:
        return _mypy_bool_loosening(module, option, base_value, current_value, loose_value=False)
    raise RatchetError(f"mypy option {option!r} on {module!r} changed but has no known polarity; classify it in the guard (loose-when-true or loose-when-false) before changing it")


def _mypy_loosenings(base: dict[str, dict[str, Any]], current: dict[str, dict[str, Any]]) -> list[str]:
    findings: list[str] = []
    for module in sorted(set(base) | set(current)):
        base_options = base.get(module, {})
        current_options = current.get(module, {})
        for option in sorted(set(base_options) | set(current_options)):
            base_value = base_options.get(option, _MISSING)
            current_value = current_options.get(option, _MISSING)
            if _mypy_option_unchanged(base_value, current_value):
                continue
            findings.extend(_mypy_option_findings(module, option, base_value, current_value))
    return findings


_ESLINT_BASELINE_ASSIGN_RE = re.compile(r"^const\s+BASELINE\s*=\s*(?P<value>[^;\s]+)\s*;?$")


def _parse_eslint_baseline_constant(text: str, source: str) -> int:
    """The single ``const BASELINE = <int>`` constant in the ESLint suppression gate."""
    found: list[tuple[int, str]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        code = raw.split("//", 1)[0].strip()
        if not code or code.startswith(("*", "/*")):
            continue
        match = _ESLINT_BASELINE_ASSIGN_RE.match(code)
        if match is not None:
            found.append((lineno, match.group("value").strip()))
    if len(found) != 1:
        raise RatchetError(f"{source}: expected exactly one 'const BASELINE = <int>' assignment, found {len(found)}")
    lineno, literal = found[0]
    if not literal.isdigit():
        raise RatchetError(f"{source}:{lineno}: BASELINE value {literal!r} is not a non-negative integer")
    return int(literal)


def _parse_eslint_suppression_rule_count(file_key: str, rules: object, source: str) -> int:
    """The suppression count for *file_key* after validating its rule map."""
    if not isinstance(rules, dict):
        raise RatchetError(f"{source}: {file_key!r} entry must be an object keyed by rule")
    unexpected = sorted(rule for rule in rules if rule != _ESLINT_SUPPRESSED_RULE)
    if unexpected:
        raise RatchetError(f"{source}: {file_key!r} suppresses rule(s) {unexpected}; only {_ESLINT_SUPPRESSED_RULE!r} may be suppressed")
    rule_entry = rules.get(_ESLINT_SUPPRESSED_RULE)
    if rule_entry is None:
        return 0
    if not isinstance(rule_entry, dict):
        raise RatchetError(f"{source}: {file_key!r}.{_ESLINT_SUPPRESSED_RULE} must be an object with a 'count'")
    count = rule_entry.get("count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise RatchetError(f"{source}: {file_key!r}.{_ESLINT_SUPPRESSED_RULE}.count must be a non-negative integer, got {count!r}")
    return count


def _parse_eslint_suppression_counts(text: str, source: str) -> dict[str, int]:
    """The per-source-file ``@typescript-eslint/no-explicit-any`` counts."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"{source}: not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RatchetError(f"{source}: expected a JSON object keyed by source file")
    counts: dict[str, int] = {}
    for file_key, rules in payload.items():
        if not isinstance(file_key, str) or not file_key:
            raise RatchetError(f"{source}: suppression entry key {file_key!r} must be a non-empty file path")
        counts[file_key] = _parse_eslint_suppression_rule_count(file_key, rules, source)
    return counts


@dataclass(frozen=True)
class EslintSuppressionBaseline:
    """The coupled halves of the no-explicit-any bulk-suppression ratchet."""

    baseline: int
    counts: dict[str, int]
    total: int


def _ratchet_source_label(source: str, path: str) -> str:
    """Name *path* while keeping any ``@rev`` suffix carried by *source*."""
    if "@" in source:
        return f"{path}@{source.split('@', 1)[1]}"
    return path


def _parse_eslint_suppression_ratchet(texts: dict[str, str], source: str) -> EslintSuppressionBaseline:
    """Parse the ``const BASELINE`` constant and the per-file suppression counts."""
    missing = [path for path in (_ESLINT_SUPPRESSIONS_SCRIPT, _ESLINT_SUPPRESSIONS_JSON) if path not in texts]
    if missing:
        raise RatchetError(f"{source}: missing eslint suppression ratchet file(s): {missing}")
    baseline = _parse_eslint_baseline_constant(
        texts[_ESLINT_SUPPRESSIONS_SCRIPT],
        source=_ratchet_source_label(source, _ESLINT_SUPPRESSIONS_SCRIPT),
    )
    counts = _parse_eslint_suppression_counts(
        texts[_ESLINT_SUPPRESSIONS_JSON],
        source=_ratchet_source_label(source, _ESLINT_SUPPRESSIONS_JSON),
    )
    return EslintSuppressionBaseline(baseline=baseline, counts=counts, total=sum(counts.values()))


def _frontend_repo_path(suppression_key: str) -> str:
    """Repo-relative source path for a key in ``eslint-suppressions.json``."""
    cleaned = suppression_key.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if cleaned.startswith(_FRONTEND_PREFIX):
        return cleaned
    return f"{_FRONTEND_PREFIX}{cleaned}"


def _eslint_increased_files(base: EslintSuppressionBaseline, current: EslintSuppressionBaseline) -> dict[str, tuple[int, int]]:
    """Source files whose no-explicit-any count rose: ``{path: (before, now)}``."""
    increased: dict[str, tuple[int, int]] = {}
    for path in sorted(current.counts):
        before = base.counts.get(path, 0)
        now = current.counts[path]
        if now > before:
            increased[path] = (before, now)
    return increased


def _eslint_suppression_loosenings(base: EslintSuppressionBaseline, current: EslintSuppressionBaseline) -> list[str]:
    """Pure direction: any raised BASELINE or per-file count is a loosening.

    The attribution-aware check (``_eslint_suppression_attribution``) replaces
    this in the live guard so a rise explainable by base-side (main) changes
    passes; this is the unconditional direction the registry pins.
    """
    findings: list[str] = []
    if current.baseline > base.baseline:
        findings.append(f"RAISED BASELINE: {current.baseline} > {base.baseline}")
    for path, (before, now) in _eslint_increased_files(base, current).items():
        findings.append(f"RAISED {path}: suppression count {now} > {before}")
    return findings


@dataclass(frozen=True)
class _AttributionContext:
    """What this change touched, and what the base side changed since it diverged."""

    merge_base: str
    pr_touched: frozenset[str]
    base_changed: frozenset[str]


def _diff_name_only(repo_root: Path, *revs: str) -> frozenset[str]:
    result = _git(repo_root, "diff", "--name-only", *revs)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RatchetError(f"could not list changed files for 'git diff --name-only {' '.join(revs)}': {detail}")
    return frozenset(line.strip() for line in result.stdout.splitlines() if line.strip())


def _merge_base(repo_root: Path, left: str, right: str) -> str:
    result = _git(repo_root, "merge-base", _validated_git_arg(left, "revision"), _validated_git_arg(right, "revision"))
    if result.returncode != 0 or not result.stdout.strip():
        detail = result.stderr.strip() or "no common ancestor"
        raise RatchetError(f"could not determine the merge base of {left!r} and {right!r}: {detail}")
    return result.stdout.strip()


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    result = _git(repo_root, "merge-base", "--is-ancestor", _validated_git_arg(ancestor, "revision"), _validated_git_arg(descendant, "revision"))
    if result.returncode not in (0, 1):
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise RatchetError(f"could not compare {ancestor!r} and {descendant!r} for ancestry: {detail}")
    return result.returncode == 0


def _commit_parents(repo_root: Path, rev: str) -> tuple[str, ...]:
    """Parent SHAs of *rev*; empty tuple for a root commit."""
    result = _git(repo_root, "rev-list", "--parents", "-n", "1", _validated_git_arg(rev, "revision"))
    if result.returncode != 0 or not result.stdout.strip():
        detail = result.stderr.strip() or "no commit"
        raise RatchetError(f"could not read the parents of {rev!r}: {detail}")
    return tuple(result.stdout.strip().split()[1:])


def _first_branch_parent(repo_root: Path, parents: tuple[str, ...], base: str) -> str:
    """The first parent that is not already reachable from the base tip."""
    for parent in parents:
        if not _is_ancestor(repo_root, parent, base):
            return parent
    return parents[0]


def _branch_fork_point(repo_root: Path, branch_tip: str, base: str) -> str:
    """The commit where the branch originally forked from the base.

    A plain ``merge-base(base, branch)`` collapses onto the base tip once the
    branch has merged the base into itself (a routine Branch Fixer action),
    hiding every base-side change between the original fork and that merge.
    Walk the branch's first-parent lineage instead: at a base merge continue
    through the branch-side parent, and stop at the first commit already
    reachable from the base tip - the original fork point.
    """
    current = _validated_git_arg(branch_tip, "revision")
    while not _is_ancestor(repo_root, current, base):
        parents = _commit_parents(repo_root, current)
        if not parents:
            raise RatchetError(f"reached root commit {current[:12]} without finding a fork point from {base!r}")
        current = _first_branch_parent(repo_root, parents, base) if len(parents) > 1 else parents[0]
    return current


def _merge_parent_sides(repo_root: Path, rev: str) -> tuple[str, str] | None:
    """``(pr_tip, base_tip)`` when HEAD is a merge commit, else ``None``.

    GitHub's pull_request checkout is a merge commit whose first parent is the
    base branch tip and whose second parent is the PR head. A branch that
    merged the base into itself is the reverse (first parent PR, second base),
    so ancestry against *rev* disambiguates the two. When the base has advanced
    past the parent it contributed, neither parent is a descendant of *rev*;
    the base-side parent is then the one that is an ancestor of *rev*. For a
    branch-side merge the PR tip is ``HEAD`` itself: a merge commit can carry
    conflict-resolution or follow-up edits that a first-parent-only diff hides.
    """
    if not _rev_exists(repo_root, _HEAD_SECOND_PARENT):
        return None
    first = _git(repo_root, _REV_PARSE, "HEAD^1")
    second = _git(repo_root, _REV_PARSE, _HEAD_SECOND_PARENT)
    if first.returncode != 0 or second.returncode != 0:
        raise RatchetError("HEAD has a second parent but its parents could not be resolved")
    head_first = first.stdout.strip()
    head_second = second.stdout.strip()
    if _is_ancestor(repo_root, rev, head_first):
        return head_second, head_first
    if _is_ancestor(repo_root, rev, head_second):
        return "HEAD", head_second
    if _is_ancestor(repo_root, head_first, rev):
        return head_second, head_first
    if _is_ancestor(repo_root, head_second, rev):
        return "HEAD", head_second
    return head_second, head_first


def _attribution_context(repo_root: Path, rev: str) -> _AttributionContext:
    """Resolve the PR-side and base-side changed-file sets for attribution."""
    rev = _validated_git_arg(rev, "revision")
    sides = _merge_parent_sides(repo_root, rev)
    if sides is not None:
        pr_tip, base_tip = sides
        pr_merge_base = _merge_base(repo_root, base_tip, pr_tip)
    else:
        pr_tip = "HEAD"
        pr_merge_base = _merge_base(repo_root, rev, pr_tip)
    pr_committed = _diff_name_only(repo_root, pr_merge_base, pr_tip)
    # The original fork point, not the latest merge base: once the branch has
    # merged the base, merge-base(base, branch) collapses onto the base tip and
    # would hide every base-side change since the fork.
    fork_point = _branch_fork_point(repo_root, pr_tip, rev)
    base_changed = _diff_name_only(repo_root, fork_point, rev)
    # Uncommitted working-tree edits belong to this change, never the base side.
    pr_uncommitted = _diff_name_only(repo_root, "HEAD")
    return _AttributionContext(
        merge_base=fork_point,
        pr_touched=frozenset(pr_committed | pr_uncommitted),
        base_changed=frozenset(base_changed),
    )


def _eslint_rise_disposition(
    path: str,
    before: int,
    now: int,
    context: _AttributionContext,
    rev: str,
) -> tuple[bool, str]:
    """Classify one increased suppression count as a finding or attributed evidence."""
    repo_path = _frontend_repo_path(path)
    if repo_path in context.pr_touched:
        return (
            True,
            f"RAISED {path}: suppression count {now} > {before} in a file this change touches ({repo_path}); a rise in a file the PR changed is not attributable to the base side",
        )
    if repo_path not in context.base_changed:
        return (
            True,
            f"RAISED {path}: suppression count {now} > {before}, but {repo_path} was not changed on the base side since the merge base {context.merge_base[:12]} against {rev} (no base-side change explains this rise)",
        )
    return (
        False,
        f"ATTRIBUTED {path}: suppression count {before} -> {now} follows a base-side change to {repo_path} since the merge base {context.merge_base[:12]} (file not touched by this change; base {rev})",
    )


def _eslint_suppression_attribution(
    repo_root: Path,
    rev: str,
    base: EslintSuppressionBaseline,
    current: EslintSuppressionBaseline,
) -> tuple[list[str], list[str]]:
    """Validate a BASELINE or per-file suppression rise against base-side parentage.

    A rise is allowed only when every source file whose suppression count rose
    was changed on the base side since the merge base and was NOT touched by
    this change's own diff. A raised BASELINE must be backed by per-file growth
    (no added headroom above the counted total). A tightening passes without
    consulting git.
    """
    increased = _eslint_increased_files(base, current)
    baseline_raised = current.baseline > base.baseline
    if not increased and not baseline_raised:
        return [], []

    findings: list[str] = []
    evidence: list[str] = []
    if increased:
        context = _attribution_context(repo_root, rev)
        for path, (before, now) in increased.items():
            is_finding, line = _eslint_rise_disposition(path, before, now, context, rev)
            (findings if is_finding else evidence).append(line)
    elif baseline_raised:
        findings.append(f"RAISED BASELINE: {current.baseline} > {base.baseline}, with no per-file suppression-count growth in {_ESLINT_SUPPRESSIONS_JSON} (a rise with no corresponding per-file growth is not attributable to a base-side change)")
    if baseline_raised and increased:
        base_slack = base.baseline - base.total
        current_slack = current.baseline - current.total
        if current_slack > base_slack:
            findings.append(f"RAISED BASELINE: {current.baseline} > {base.baseline} adds {current_slack - base_slack} unit(s) of headroom not backed by attributable per-file growth (total {base.total} -> {current.total}; slack {base_slack} -> {current_slack})")
    return findings, evidence


@dataclass(frozen=True)
class Ratchet:
    """One ratchet file, its parser, and its explicit loosening direction."""

    key: str
    path: str
    description: str
    parse: Callable[[str, str], Any] | None
    loosenings: Callable[[Any, Any], list[str]]
    #: Counted baselines whose entries name tracked files: an entry for a file
    #: that did not exist at the base revision is a legitimate new-file
    #: baseline (see ``_without_new_file_entries``), never a loosening.
    allow_new_file_entries: bool = False
    #: Additional files coupled to ``path`` (a paired ratchet reads every path
    #: in ``(path, *extra_paths)`` from the working tree and the base revision).
    extra_paths: tuple[str, ...] = ()
    #: Parser for a coupled ratchet: ``(texts_by_path, source) -> parsed``.
    parse_files: Callable[[dict[str, str], str], Any] | None = None
    #: Git-aware check replacing ``loosenings`` when set:
    #: ``(repo_root, rev, base, current) -> (findings, evidence)``.
    context_check: Callable[[Path, str, Any, Any], tuple[list[str], list[str]]] | None = None

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.path, *self.extra_paths)


RATCHETS: tuple[Ratchet, ...] = (
    Ratchet(
        _BRAND_RATCHET_KEY,
        DEFAULT_BASELINE,
        "per-file brand-copy occurrence counts (raise/add for an existing file = looser)",
        parse_baseline,
        _counted_loosenings,
        allow_new_file_entries=True,
    ),
    Ratchet(
        "audit-coverage",
        f"{_ARCH}/audit_coverage_baseline.txt",
        "audited-route exceptions (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "duplicate-test-body",
        f"{_ARCH}/duplicate_test_body_baseline.txt",
        "duplicate test-body pairs (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "duplicate-validation-predicate",
        f"{_ARCH}/duplicate_validation_predicate_baseline.txt",
        "tolerated duplicate member pairs (add = looser)",
        _parse_json_group_pairs,
        _added_set_loosenings,
    ),
    Ratchet(
        "noop-bdd-then",
        f"{_ARCH}/noop_bdd_then_baseline.txt",
        "no-op BDD @then steps (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "self-asserting-bdd",
        f"{_ARCH}/self_asserting_bdd_baseline.txt",
        "self-asserting BDD steps (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "ticket-id-comments",
        f"{_ARCH}/ticket_id_comment_baseline.txt",
        "bracketed ticket-id comment pairs (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "coverage-floor",
        _PYPROJECT_TOML,
        "[tool.coverage.report] fail_under (lower = looser)",
        _parse_pyproject_coverage_floor,
        _lowered_floor_loosenings,
    ),
    Ratchet(
        "coverage-thresholds",
        ".github/scripts/coverage-thresholds.sh",
        "per-module and whole-suite coverage floors (lower = looser)",
        _parse_thresholds_shell,
        _lowered_floor_loosenings,
    ),
    Ratchet(
        "coverage-gate",
        "scripts/run_coverage_gate.py",
        "changed-line floors (lower = looser) and TINY_DIFF_THRESHOLD (higher = looser)",
        _parse_module_numeric_constants,
        _coverage_gate_loosenings,
    ),
    Ratchet(
        "vulture-confidence",
        "scripts/run_vulture.py",
        "vulture --min-confidence (higher = looser)",
        _parse_vulture_min_confidence,
        _vulture_loosenings,
    ),
    Ratchet(
        "ruff-per-file-ignores",
        _PYPROJECT_TOML,
        "ruff per-file-ignore codes (add = looser)",
        _parse_ruff_per_file_ignores,
        _added_set_loosenings,
    ),
    Ratchet(
        "mypy-overrides",
        _PYPROJECT_TOML,
        "mypy suppression options per module (add suppression = looser)",
        _parse_mypy_overrides,
        _mypy_loosenings,
    ),
    Ratchet(
        "excluded-packages",
        "backend/tests/architecture/test_test_suite_quality.py",
        "test-suite scanner EXCLUDED_PACKAGES (add = looser)",
        _parse_excluded_packages,
        _added_set_loosenings,
    ),
    Ratchet(
        "gitleaks-allowlist-paths",
        ".gitleaks.toml",
        "gitleaks allowlisted paths (add = looser)",
        _parse_gitleaks_allowlist_paths,
        _added_set_loosenings,
    ),
    Ratchet(
        "trivyignore",
        ".trivyignore",
        "ignored vulnerabilities (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "semgrepignore",
        ".semgrepignore",
        "semgrep-ignored paths (add = looser)",
        _parse_line_set,
        _added_set_loosenings,
    ),
    Ratchet(
        "sonar-coverage-exclusions",
        "sonar-project.properties",
        "sonar coverage exclusions (add = looser, unless the base revision's scripts/run_coverage_gate.py _EXCLUDE_PATTERNS already excludes the same measurement boundary)",
        _parse_sonar_coverage_exclusions,
        _added_set_loosenings,
        context_check=_sonar_coverage_exclusions_with_gate_mirror,
    ),
    Ratchet(
        "sonar-issue-baseline",
        "sonar-issue-baseline.json",
        "unresolved Sonar issue counts per type (raise = looser)",
        _parse_sonar_issue_baseline,
        _sonar_issue_loosenings,
    ),
    Ratchet(
        "complexity-budget",
        "frontend/complexity-budget.json",
        "frontend complexity allowances (add an entry/pin or raise a value = looser)",
        _parse_complexity_budget,
        _complexity_budget_loosenings,
        allow_new_file_entries=True,
    ),
    Ratchet(
        "eslint-suppression-baseline",
        _ESLINT_SUPPRESSIONS_SCRIPT,
        "no-explicit-any bulk-suppression BASELINE and per-file counts (raise = looser unless attributable to a base-side change in a file this PR did not touch)",
        None,
        _eslint_suppression_loosenings,
        extra_paths=(_ESLINT_SUPPRESSIONS_JSON,),
        parse_files=_parse_eslint_suppression_ratchet,
        context_check=_eslint_suppression_attribution,
    ),
    Ratchet(
        "read-credential-allowlist",
        _READ_CREDENTIAL_ALLOWLIST,
        "read routes exempt from mk_ capability (added route or changed kind = looser unless an approved justified jwt_only addition)",
        _parse_read_credential_allowlist,
        _read_credential_loosenings,
        context_check=_read_credential_context_check,
    ),
    Ratchet(
        "transport-policy",
        f"{_ARCH}/transport_policy_baseline.json",
        "tolerated strict-transport violation fingerprints (add = looser)",
        _parse_transport_policy_violations,
        _added_set_loosenings,
    ),
    Ratchet(
        "contract-roundtrip",
        f"{_ARCH}/contract_roundtrip_baseline.json",
        "routes tolerated without an executable contract round-trip (add = looser)",
        _parse_contract_roundtrip_uncovered_routes,
        _added_set_loosenings,
    ),
    Ratchet(
        "mutation-survivor-baseline",
        _MUTATION_BASELINE,
        "reviewed surviving mutants tolerated in changed functions (add = looser)",
        _parse_mutation_survivors,
        _added_set_loosenings,
    ),
    Ratchet(
        "mutation-kill-rate-baseline",
        _MUTATION_BASELINE,
        "committed per-module mutation kill-rate floors (lower = looser)",
        _parse_mutation_kill_rate,
        _mutation_kill_rate_loosenings,
    ),
    Ratchet(
        "mutation-equivalent-survivors",
        _MUTATION_BASELINE,
        "reviewed-equivalent mutant register (a well-formed addition is tightenable, not a loosening; an entry missing its justification/owner is a loosening)",
        _parse_mutation_equivalents,
        _mutation_equivalent_loosenings,
    ),
)


def _read_working_tree(repo_root: Path, relpath: str) -> str:
    path = repo_root / relpath
    if not path.is_file():
        raise RatchetError(f"ratchet file {relpath!r} is missing from the working tree. If the ratchet is being retired entirely, retire it from the guard in the same change (a human decision); otherwise restore the file.")
    return path.read_text(encoding="utf-8")


def _relative_to_repo(repo_root: Path, candidate: Path) -> str:
    try:
        return candidate.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError as exc:
        raise RatchetError(f"{candidate!s} is outside the repository; cannot read it from a git revision") from exc


def _print_failure(baseline_rel: str, rev: str, why: str, added: list[str], raised: list[tuple[str, int, int]]) -> None:
    print(
        f"ratchet-baseline guard: {baseline_rel} was LOOSENED against {rev} ({why}).",
        file=sys.stderr,
    )
    for path, base_count, new_count in raised:
        print(f"  RAISED  {path}: {new_count} > {base_count} (base {rev})", file=sys.stderr)
    for path in added:
        print(f"  ADDED   {path}: not in the base baseline ({rev})", file=sys.stderr)
    print(
        "\nA shrink-only baseline may only shrink. Fix the drift (replace the new occurrence with 'Farna Control') or, for an internal identifier that is not brand copy, get a deliberate human decision - do not raise the baseline to get green.",
        file=sys.stderr,
    )


def _run_counted(repo_root: Path, baseline_rel: str, explicit_base: str | None) -> int:
    """Legacy single-ratchet mode: the counted brand baseline, unchanged."""
    try:
        rev, why = _resolve_base(repo_root, explicit_base)
        rename_mappings = _load_rename_mappings(repo_root)
        inherited_rename_keys = _load_inherited_rename_keys(repo_root, rev)

        baseline_path = repo_root / baseline_rel
        if not baseline_path.is_file():
            raise RatchetError(f"baseline {baseline_rel!r} is missing from the working tree. If the ratchet is being retired entirely, retire this guard in the same change (a human decision); otherwise restore the file.")
        current = parse_baseline(baseline_path.read_text(encoding="utf-8"), source=baseline_rel)

        base_text = read_baseline_at_rev(repo_root, rev, baseline_rel)
        if base_text is None:
            print(
                f"ratchet-baseline guard: OK - {baseline_rel} does not exist at {rev} ({why}); this change introduces the baseline, so there is nothing to ratchet against yet.",
                file=sys.stderr,
            )
            return 0
    except RatchetError as exc:
        print(f"ratchet-baseline guard: FAILED CLOSED - {exc}", file=sys.stderr)
        return 1

    brand_mappings = rename_mappings.get(_BRAND_RATCHET_KEY, ()) if baseline_rel == DEFAULT_BASELINE else ()
    try:
        base = parse_baseline(base_text, source=f"{baseline_rel}@{rev}")
    except RatchetError as exc:
        if brand_mappings:
            print(f"ratchet-baseline guard: FAILED CLOSED - {baseline_rel}: rename mapping(s) declared but the base {rev} is unreadable: {exc}", file=sys.stderr)
            return 1
        _print_unreadable_base(baseline_rel, rev, why, exc)
        print(f"ratchet-baseline guard: OK - {baseline_rel} skipped: no comparison is possible against an unreadable base.", file=sys.stderr)
        return 0

    try:
        if brand_mappings:
            brand_mappings = _drop_inherited_retired_mappings(_BRAND_RATCHET_KEY, base, current, brand_mappings, inherited_rename_keys)
            base = _apply_rename_mappings(_BRAND_RATCHET_KEY, base, current, brand_mappings)
        comparison_current = _without_new_file_entries(repo_root, rev, base, current)
    except RatchetError as exc:
        print(f"ratchet-baseline guard: FAILED CLOSED - {baseline_rel}: {exc}", file=sys.stderr)
        return 1
    added, raised = compare(base, comparison_current)
    if added or raised:
        _print_failure(baseline_rel, rev, why, added, raised)
        return 1

    print(
        f"ratchet-baseline guard: OK - {baseline_rel} is not loosened against {rev} ({why}); {len(comparison_current)} entr{'y' if len(comparison_current) == 1 else 'ies'} checked, none added or raised.",
        file=sys.stderr,
    )
    return 0


def _print_unreadable_base(ratchet_key: str, rev: str, why: str, exc: RatchetError) -> None:
    """The base is unusable as a baseline: say so loudly and skip, never fail.

    An unreadable WORKING TREE is a defect in this change and fails closed (see
    the callers). An unreadable BASE is not this change's doing and cannot be
    compared against, so the only honest behaviour is to skip that ratchet with
    a warning that names it and the base revision.
    """
    print(
        f"ratchet-baseline guard: WARNING - [{ratchet_key}] the base revision {rev} ({why}) "
        f"cannot be read as a baseline: {exc}. SKIPPING this ratchet - an unreadable base "
        "is not a comparison, and it is not a defect in this change. The working tree was "
        "still checked for a malformed file, and every other ratchet is still compared.",
        file=sys.stderr,
    )


def _read_working_tree_texts(repo_root: Path, ratchet: Ratchet) -> dict[str, str]:
    """Read every file belonging to *ratchet* from the working tree."""
    return {path: _read_working_tree(repo_root, path) for path in ratchet.paths}


def _parse_ratchet_texts(ratchet: Ratchet, texts: dict[str, str], source: str) -> Any:
    """Parse *ratchet*'s text(s) with its single-file or coupled parser."""
    if ratchet.parse_files is not None:
        return ratchet.parse_files(texts, source=source)
    parser = ratchet.parse
    if parser is None:
        raise RatchetError(f"ratchet {ratchet.key!r} has no parser configured (neither parse nor parse_files)")
    return parser(texts[ratchet.path], source=source)


def _compare_ratchet_against_base(
    repo_root: Path,
    rev: str,
    ratchet: Ratchet,
    base: Any,
    current: Any,
    mappings: tuple[RenameMapping, ...],
    inherited_rename_keys: frozenset[tuple[str, Any, Any]],
) -> tuple[list[str], list[str]]:
    """Apply rename mappings and compare one parsed ratchet against its base."""
    mappings = _drop_inherited_retired_mappings(ratchet.key, base, current, mappings, inherited_rename_keys)
    base = _apply_rename_mappings(ratchet.key, base, current, mappings)
    comparison_current = _without_new_file_entries(repo_root, rev, base, current) if ratchet.allow_new_file_entries else current
    if ratchet.context_check is not None:
        return ratchet.context_check(repo_root, rev, base, comparison_current)
    return ratchet.loosenings(base, comparison_current), []


def _check_ratchet(
    repo_root: Path,
    rev: str,
    why: str,
    ratchet: Ratchet,
    rename_mappings: dict[str, tuple[RenameMapping, ...]] | None = None,
    inherited_rename_keys: frozenset[tuple[str, Any, Any]] = frozenset(),
) -> tuple[str, list[str]]:
    """Classify one ratchet against the base, isolating its fail/skip branches.

    Returns ``(status, findings)`` where status is one of ``"fatal"`` (already
    reported; the caller must fail), ``"introduced"``, ``"skipped"``, ``"ok"``
    or ``"loosened"``.
    """
    mappings = tuple((rename_mappings or {}).get(ratchet.key, ()))
    # A malformed WORKING-TREE file is this change's doing: fail closed.
    try:
        current = _parse_ratchet_texts(ratchet, _read_working_tree_texts(repo_root, ratchet), source=ratchet.path)
    except RatchetError as exc:
        print(f"ratchet-baseline guard: FAILED CLOSED - [{ratchet.key}] {ratchet.path}: {exc}", file=sys.stderr)
        return "fatal", []

    # A git failure reading a resolved base is a hard failure.
    try:
        raw_base = {path: read_baseline_at_rev(repo_root, rev, path) for path in ratchet.paths}
    except RatchetError as exc:
        print(f"ratchet-baseline guard: FAILED CLOSED - [{ratchet.key}] {ratchet.path}: {exc}", file=sys.stderr)
        return "fatal", []

    if raw_base[ratchet.path] is None:
        if mappings:
            print(f"ratchet-baseline guard: FAILED CLOSED - [{ratchet.key}] {ratchet.path}: rename mapping(s) declared but the ratchet does not exist at base {rev}; old keys cannot be proved", file=sys.stderr)
            return "fatal", []
        return "introduced", []

    # A malformed BASE file (or a companion file absent at the base) is not
    # this change's doing: warn and skip - unless a rename mapping targets it,
    # in which case the required base proof is impossible.
    try:
        absent_companions = sorted(path for path, text in raw_base.items() if text is None)
        if absent_companions:
            raise RatchetError(f"companion ratchet file(s) {absent_companions} are absent at {rev!r} while {ratchet.path!r} exists; the base is not a complete baseline")
        base = _parse_ratchet_texts(ratchet, {path: text for path, text in raw_base.items() if text is not None}, source=f"{ratchet.path}@{rev}")
    except RatchetError as exc:
        if mappings:
            print(f"ratchet-baseline guard: FAILED CLOSED - [{ratchet.key}] {ratchet.path}: rename mapping(s) declared but the base {rev} is unreadable: {exc}", file=sys.stderr)
            return "fatal", []
        _print_unreadable_base(ratchet.key, rev, why, exc)
        return "skipped", []

    try:
        findings, evidence = _compare_ratchet_against_base(repo_root, rev, ratchet, base, current, mappings, inherited_rename_keys)
    except RatchetError as exc:
        # A working-tree-side comparison failure (e.g. an unclassified mypy
        # option polarity) is the change's own defect: still fail closed.
        print(f"ratchet-baseline guard: FAILED CLOSED - [{ratchet.key}] {ratchet.path}: {exc}", file=sys.stderr)
        return "fatal", []

    for line in evidence:
        print(f"ratchet-baseline guard: [{ratchet.key}] {line}", file=sys.stderr)

    if findings:
        return "loosened", findings
    print(f"ratchet-baseline guard: OK - [{ratchet.key}] {ratchet.path} is not loosened against {rev}.", file=sys.stderr)
    return "ok", []


def _run_all(repo_root: Path, explicit_base: str | None) -> int:
    """Check every enabled ratchet against one base revision."""
    try:
        rev, why = _resolve_base(repo_root, explicit_base)
        rename_mappings = _load_rename_mappings(repo_root)
        inherited_rename_keys = _load_inherited_rename_keys(repo_root, rev)
    except RatchetError as exc:
        print(f"ratchet-baseline guard: FAILED CLOSED - {exc}", file=sys.stderr)
        return 1

    print(f"ratchet-baseline guard: base revision {rev} ({why}); checking {len(RATCHETS)} ratchets.", file=sys.stderr)
    failures: list[tuple[Ratchet, list[str]]] = []
    introduced: list[Ratchet] = []
    skipped: list[Ratchet] = []

    for ratchet in RATCHETS:
        status, findings = _check_ratchet(repo_root, rev, why, ratchet, rename_mappings, inherited_rename_keys)
        if status == "fatal":
            return 1
        if status == "introduced":
            introduced.append(ratchet)
        elif status == "skipped":
            skipped.append(ratchet)
        elif status == "loosened":
            failures.append((ratchet, findings))

    _print_introduced(introduced, rev)
    _print_skipped(skipped, rev)

    if failures:
        _print_all_failures(failures, rev, why)
        return 1

    skipped_note = f" ({len(skipped)} skipped: unreadable base)" if skipped else ""
    print(
        f"ratchet-baseline guard: OK - none of the checked ratchets is loosened against {rev} ({why}){skipped_note}.",
        file=sys.stderr,
    )
    return 0


def _print_introduced(introduced: list[Ratchet], rev: str) -> None:
    for ratchet in introduced:
        print(
            f"ratchet-baseline guard: OK - [{ratchet.key}] {ratchet.path} does not exist at {rev}; this change introduces the ratchet, so there is nothing to compare yet.",
            file=sys.stderr,
        )


def _print_skipped(skipped: list[Ratchet], rev: str) -> None:
    for ratchet in skipped:
        print(
            f"ratchet-baseline guard: WARNING - [{ratchet.key}] {ratchet.path} SKIPPED: the base revision {rev} is unreadable as a baseline (see the warning above).",
            file=sys.stderr,
        )


def _print_all_failures(failures: list[tuple[Ratchet, list[str]]], rev: str, why: str) -> None:
    print(f"\nratchet-baseline guard: {len(failures)} ratchet(s) LOOSENED against {rev} ({why}):", file=sys.stderr)
    for ratchet, findings in failures:
        print(f"  [{ratchet.key}] {ratchet.path} - {ratchet.description}", file=sys.stderr)
        for finding in findings:
            print(f"      {finding}", file=sys.stderr)
    print(
        "\nA shrink-only ratchet may only be tightened. Fix the drift instead of weakening the gate; if the change is deliberate, get a human decision and record it with the change.",
        file=sys.stderr,
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when a shrink-only ratchet is loosened against the base revision.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help=(f"Legacy single-ratchet mode: compare this counted baseline only (default when omitted: every enabled ratchet). Example: {DEFAULT_BASELINE}."),
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Base revision to compare against (e.g. origin/main). Resolved automatically when omitted.",
    )
    args = parser.parse_args(argv)

    repo_root = _resolve_repo_root()

    if args.baseline is not None:
        baseline_path = Path(args.baseline)
        if not baseline_path.is_absolute():
            baseline_path = repo_root / baseline_path
        try:
            baseline_rel = _relative_to_repo(repo_root, baseline_path)
        except RatchetError as exc:
            print(f"ratchet-baseline guard: FAILED CLOSED - {exc}", file=sys.stderr)
            return 1
        return _run_counted(repo_root, baseline_rel, args.base)

    return _run_all(repo_root, args.base)


if __name__ == "__main__":
    sys.exit(_main())
