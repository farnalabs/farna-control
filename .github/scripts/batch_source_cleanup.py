#!/usr/bin/env python3
"""Close landed source PRs and clean up their branches after a batch merges.

FAR-3472: the merge train lands a validated batch through one reserved batch PR
instead of merging each source PR individually. GitHub records only the batch PR
as merged, so the source PRs stay open forever unless closed explicitly, and the
FAR-917 branch sweep only enumerates merged PRs. This module closes each landed
source PR with a batch-landing comment and deletes its same-repo head branch once
no open PR still uses that branch as its head or base.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
MAX_SOURCE_PRS = 8


class BatchSourceCleanupError(Exception):
    """The landed-source cleanup could not be completed safely (fail closed)."""


def validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or not REPO_SLUG_RE.match(repo):
        raise BatchSourceCleanupError(f"repo must be an owner/name slug: {repo!r}")
    return repo


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise BatchSourceCleanupError(f"{field} must be a 40 or 64 character lowercase hex commit SHA")
    return value


def _validate_pr_number(value: object, field: str = "pr_number") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise BatchSourceCleanupError(f"{field} must be a positive integer")
    return value


def parse_source_prs(text: object) -> list[int]:
    if not isinstance(text, str):
        raise BatchSourceCleanupError("source PR list must be a string")
    numbers: list[int] = []
    for token in re.split(r"[\s,]+", text.strip()):
        if not token:
            continue
        if not token.isdigit():
            raise BatchSourceCleanupError(f"source PR list contains a non-numeric token: {token!r}")
        number = _validate_pr_number(int(token), "source_prs")
        if number not in numbers:
            numbers.append(number)
    if not numbers:
        raise BatchSourceCleanupError("at least one landed source PR is required")
    if len(numbers) > MAX_SOURCE_PRS:
        raise BatchSourceCleanupError(f"at most {MAX_SOURCE_PRS} source PRs may be cleaned up at once")
    return numbers


def landing_comment(*, batch_pr: int, landing_commit: str) -> str:
    batch_pr = _validate_pr_number(batch_pr, "batch_pr")
    landing_commit = _validate_sha(landing_commit, "landing_commit")
    return f"Landed via merge train batch PR #{batch_pr} (landing commit {landing_commit}). The merge queue validated and merged this batch as a single protected unit, so this source PR is closed as landed and its branch is removed once no open PR uses it."


def _gh(*args: str) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise BatchSourceCleanupError(f"gh {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _parse_json_object(raw: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BatchSourceCleanupError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchSourceCleanupError(f"{label} is not a JSON object")
    return data


def _parse_paginated_list(raw: str, label: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    items: list[Any] = []
    index = 0
    while index < len(raw):
        while index < len(raw) and raw[index] in " \t\r\n":
            index += 1
        if index >= len(raw):
            break
        try:
            document, index = decoder.raw_decode(raw, index)
        except json.JSONDecodeError as exc:
            raise BatchSourceCleanupError(f"{label} is not valid JSON: {exc}") from exc
        if isinstance(document, list):
            items.extend(document)
        else:
            raise BatchSourceCleanupError(f"{label} response is not a JSON list")
    if not all(isinstance(item, dict) for item in items):
        raise BatchSourceCleanupError(f"{label} response contains a malformed entry")
    return [item for item in items if isinstance(item, dict)]


def _pull_head_ref(pull: dict[str, Any], number: int) -> tuple[str, str]:
    head = pull.get("head")
    if not isinstance(head, dict):
        raise BatchSourceCleanupError(f"pull request #{number} response has no head object")
    ref = head.get("ref")
    if not isinstance(ref, str) or not ref:
        raise BatchSourceCleanupError(f"pull request #{number} head ref is missing")
    repo = head.get("repo")
    repo_full_name = repo.get("full_name") if isinstance(repo, dict) else None
    if not isinstance(repo_full_name, str) or not repo_full_name:
        raise BatchSourceCleanupError(f"pull request #{number} head repo is unavailable")
    return ref, repo_full_name


def _open_pull_refs(repo: str) -> tuple[set[str], set[str]]:
    raw = _gh("api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100")
    open_heads: set[str] = set()
    open_bases: set[str] = set()
    for pull in _parse_paginated_list(raw, "open pull requests"):
        head = pull.get("head")
        base = pull.get("base")
        head_ref = head.get("ref") if isinstance(head, dict) else None
        base_ref = base.get("ref") if isinstance(base, dict) else None
        base_repo = base.get("repo") if isinstance(base, dict) else None
        base_repo_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
        if isinstance(head_ref, str) and head_ref:
            open_heads.add(head_ref)
        if isinstance(base_ref, str) and base_ref and (base_repo_name in (None, repo)):
            open_bases.add(base_ref)
    return open_heads, open_bases


def _remote_branches(repo: str) -> set[str]:
    raw = _gh("api", "--paginate", f"repos/{repo}/branches?per_page=100")
    branches: set[str] = set()
    for entry in _parse_paginated_list(raw, "remote branches"):
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise BatchSourceCleanupError("remote branches response contains a malformed name")
        branches.add(name)
    return branches


def _protected_branch_reason(branch: str, *, open_heads: set[str], open_bases: set[str]) -> str | None:
    if branch == "main":
        return "default branch"
    if branch.startswith("merge-train-"):
        return "reserved merge-train branch"
    if branch in open_heads:
        return "head of another open PR"
    if branch in open_bases:
        return "base of an open stacked PR"
    return None


def cleanup_landed_sources(
    *,
    repo: str,
    source_prs: Sequence[int] | str,
    batch_pr: int,
    landing_commit: str,
) -> dict[str, Any]:
    repo = validate_repo(repo)
    batch_pr = _validate_pr_number(batch_pr, "batch_pr")
    landing_commit = _validate_sha(landing_commit, "landing_commit")
    numbers = parse_source_prs(source_prs) if isinstance(source_prs, str) else [_validate_pr_number(n, "source_prs") for n in source_prs]
    if not numbers:
        raise BatchSourceCleanupError("at least one landed source PR is required")
    comment = landing_comment(batch_pr=batch_pr, landing_commit=landing_commit)

    closed: list[int] = []
    already_closed: list[int] = []
    branch_candidates: dict[str, int] = {}
    for number in numbers:
        pull = _parse_json_object(_gh("api", f"repos/{repo}/pulls/{number}"), f"pull request #{number}")
        head_ref, head_repo = _pull_head_ref(pull, number)
        state = pull.get("state")
        if state == "open":
            _gh("api", "--method", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={comment}")
            _gh("api", "--method", "PATCH", f"repos/{repo}/pulls/{number}", "-f", "state=closed")
            closed.append(number)
        elif state == "closed":
            already_closed.append(number)
        else:
            raise BatchSourceCleanupError(f"pull request #{number} state {state!r} cannot be cleaned up as landed")
        if head_repo == repo:
            branch_candidates[head_ref] = number

    open_heads, open_bases = _open_pull_refs(repo)
    remote_branches = _remote_branches(repo) if branch_candidates else set()
    branches_deleted: list[str] = []
    branches_skipped: list[str] = []
    for branch in sorted(branch_candidates):
        reason = _protected_branch_reason(branch, open_heads=open_heads, open_bases=open_bases)
        if reason is not None:
            branches_skipped.append(f"{branch} ({reason})")
            continue
        if branch not in remote_branches:
            branches_skipped.append(f"{branch} (already absent)")
            continue
        _gh("api", "--method", "DELETE", f"repos/{repo}/git/refs/heads/{branch}")
        branches_deleted.append(branch)

    return {
        "closed": closed,
        "already_closed": already_closed,
        "branches_deleted": branches_deleted,
        "branches_skipped": branches_skipped,
    }


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Close landed merge-train source PRs and clean up their branches")
    parser.add_argument("--repo", required=True, help="GitHub repository slug owner/name")
    parser.add_argument("--batch-pr", required=True, type=int)
    parser.add_argument("--landing-commit", required=True)
    parser.add_argument("--source-prs", required=True, help="space-separated landed source PR numbers")
    parser.add_argument("--github-output", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = cleanup_landed_sources(
            repo=args.repo,
            source_prs=args.source_prs,
            batch_pr=args.batch_pr,
            landing_commit=args.landing_commit,
        )
    except (BatchSourceCleanupError, OSError, ValueError) as exc:
        print(f"::error::batch_source_cleanup: {exc}", file=sys.stderr)
        return 1
    _write_github_output(
        args.github_output,
        [
            ("closed_count", str(len(result["closed"]))),
            ("already_closed_count", str(len(result["already_closed"]))),
            ("branches_deleted_count", str(len(result["branches_deleted"]))),
            ("branches_skipped_count", str(len(result["branches_skipped"]))),
        ],
    )
    print(f"batch_source_cleanup: closed={result['closed']} already_closed={result['already_closed']} branches_deleted={result['branches_deleted']} branches_skipped={result['branches_skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
