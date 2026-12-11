#!/usr/bin/env python3
"""Merge-queue approval guard (FAR-455).

Reads the GitHub API responses for a PR's reviews and commits (as written by
`gh api --paginate`, which emits ONE JSON document PER PAGE, concatenated with no
separator) plus the current head SHA, and prints exactly one verdict line to
stdout::

    ok|<reason>     -> the PR carries an APPROVED review; merge allowed
    stale|<reason>  -> no APPROVED review (or unverifiable); DO NOT merge (fail closed)

An approval PERSISTS across later pushes: a fix commit landed after the approval
does NOT clear it, and neither does a missing or malformed committer date. That
is the owner's directive -- a new push must not clear the approval -- and it
replaces the old commit-after-approval TOCTOU rule that went stale every time
the Branch Fixer pushed a fix. A later CHANGES_REQUESTED is caught by the
separate ``reviewDecision == "APPROVED"`` gate at admission and again
immediately before the merge in merge-queue.yml, not here.

The guard still merges the ``gh api --paginate`` pages into a single list FIRST,
so the >100-item (multi-page) large-PR path -- which the prior bash
implementation failed OPEN on (jq saw only the first page, the count became
multi-line, and the ``-gt 0`` test silently evaluated false) -- is handled
correctly. Any parse/IO error returns ``stale`` (fail closed), never ``ok``.

This is THE review rule (FAR-2871): ``pr-review-dedup.py`` and
``merge_train_admit.py`` import this module rather than carrying a copy. The
logic lives in versioned, unit-tested Python rather than bash.

Unit tests: backend/tests/unit/scripts/test_merge_queue_approve_guard.py.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path


def parse_iso(ts: str) -> int:
    """Parse a GitHub ISO-8601 timestamp (UTC, 'Z' suffix) to a unix epoch."""
    return int(datetime.fromisoformat(ts).timestamp())


def load_concatenated(path: str):
    """Load a file that may contain multiple concatenated JSON documents.

    ``gh api --paginate`` writes each page as a separate top-level JSON array,
    concatenated directly (e.g. ``[page1][page2]``). A naive ``json.load`` only
    sees the first page -- exactly the multi-page bug this script must avoid.
    We walk the text with ``raw_decode`` and flatten every top-level array/dict
    into a single list.
    """
    # ``path`` is a CLI argument supplied by the calling workflow
    # (.github/workflows/merge-queue.yml passes an ``mktemp`` path); it is never
    # user- or model-supplied, so this S8707 taint flow is a false positive.
    with Path(path).open(encoding="utf-8") as fh:  # NOSONAR pythonsecurity:S8707
        text = fh.read()
    return parse_concatenated(text)


def parse_concatenated(text: str) -> list:
    """Flatten concatenated ``gh api --paginate`` JSON documents into one list."""
    decoder = json.JSONDecoder()
    items: list = []
    idx, n = 0, len(text)
    while idx < n:
        while idx < n and text[idx] in " \t\r\n":
            idx += 1
        if idx >= n:
            break
        obj, end = decoder.raw_decode(text, idx)
        if isinstance(obj, list):
            items.extend(obj)
        elif isinstance(obj, dict):
            items.append(obj)
        idx = end
    return items


def committed_after(c: dict, epoch: int) -> bool:
    """Return True when *c* (merge or not) was committed after *epoch*.

    A missing or malformed committer date is unverifiable, so it fails closed
    (counts as after), for callers that treat an unverifiable commit as newer
    than the review they are comparing against.
    """
    cd = (c.get("commit") or {}).get("committer", {}).get("date")
    if not cd:
        return True
    try:
        ce = parse_iso(cd)
    except Exception:
        return True
    return ce > epoch


def decide(reviews, commits, head_sha: str | None = None):
    """Return (verdict, reason). verdict is ``'ok'`` or ``'stale'``.

    An APPROVED review is valid regardless of any commits pushed after it: a
    later push does NOT clear the approval (the owner's directive), so the
    commit list plays no part in the verdict and no committer date is consulted.
    ``commits`` is accepted for signature stability and ignored; ``head_sha``
    only decorates the reason string. A later CHANGES_REQUESTED is caught by the
    separate ``reviewDecision == "APPROVED"`` gate at admission and merge time,
    not here.
    """
    approved = [r for r in reviews if r.get("state") == "APPROVED"]
    if not approved:
        return "stale", "no APPROVED review found - treat as not-approved (fail closed)"
    last = approved[-1]  # GitHub returns reviews oldest-first
    approve_commit = last.get("commit_id") or "?"
    head = head_sha or "?"
    return "ok", f"approval persists across later pushes (approve commit_id={approve_commit}, head={head})"


def main(argv):
    if len(argv) < 3:
        print(
            "stale|usage: merge-queue-approve-guard.py <reviews.json> <commits.json> [head_sha]",
            flush=True,
        )
        return 2
    try:
        reviews = load_concatenated(argv[1])
        commits = load_concatenated(argv[2])
    except Exception as exc:  # fail closed on any I/O or JSON error
        print(f"stale|error loading inputs: {exc} - fail closed", flush=True)
        return 1
    head_sha = argv[3] if len(argv) > 3 else None
    verdict, reason = decide(reviews, commits, head_sha)
    print(f"{verdict}|{reason}", flush=True)
    return 0 if verdict == "ok" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
