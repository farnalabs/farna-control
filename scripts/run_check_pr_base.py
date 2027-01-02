#!/usr/bin/env python3
"""Reject a pull request whose base branch is not ``main`` or an open PR head.

A PR may target ``main``, or the head branch of another open pull request when
it is stacked on unmerged work. A synthetic integration branch is never a valid
base: PR #4724 targeted ``dist/far-3529-base`` (a branch merged together from
prerequisite branches but never itself a PR), the prerequisite PRs later merged
to main, and #4724 stayed approved and excluded from the merge queue because
its base was not a PR head. The base branch also has no merged PR to delete it.
This check enforces the rule structurally, both in CI (``pr-base-guard.yml`` for
a PR opened with any tool) and in ``scripts/pr_ready.py`` before a PR exists.

The check queries GitHub for open pull requests whose head branch is the
candidate base branch, using the ``gh`` CLI (``GH_TOKEN`` / ``GITHUB_TOKEN`` or
stored ``gh`` auth). Any API, auth or parse failure exits 2: the guard never
reports a pass when it could not verify the base branch.

Usage::

    python scripts/run_check_pr_base.py --repo owner/name --base main
    python scripts/run_check_pr_base.py --repo owner/name --base dist/far-3529-base --head feat/x --number 4724

Exit codes: ``0`` the base branch is allowed, ``1`` the base branch is rejected,
``2`` usage error or the open-PR lookup failed (fail closed).
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

MAIN_BRANCH = "main"
EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_ERROR = 2
OPEN_PR_LIMIT = 500

_REPO_ARG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_BRANCH_ARG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
_PR_ARG_RE = re.compile(r"\d+")


class PrBaseGuardError(RuntimeError):
    """The guard could not determine whether the PR base branch is allowed."""


@dataclass(frozen=True)
class OpenPullRequest:
    """An open pull request whose head branch may back a stacked PR."""

    number: int
    head_ref: str
    base_ref: str = ""


@dataclass(frozen=True)
class BaseVerdict:
    """The guard's decision for one candidate PR base branch."""

    allowed: bool
    message: str
    stacked_on: int | None = None


def _safe_arg(value: str, pattern: re.Pattern[str], label: str) -> str:
    matched = pattern.fullmatch(value or "")
    if matched is None:
        raise PrBaseGuardError(f"invalid {label} {value!r}")
    return matched.group(0)


def _safe_repo(repo: str) -> str:
    return _safe_arg(repo, _REPO_ARG_RE, "repository slug")


def _safe_branch(branch: str, label: str) -> str:
    return _safe_arg(branch, _BRANCH_ARG_RE, label)


def _safe_pr(number: int | str) -> int:
    matched = _safe_arg(str(number), _PR_ARG_RE, "PR number")
    value = int(matched)
    if value <= 0:
        raise PrBaseGuardError(f"invalid PR number {number!r}")
    return value


def _run_gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PrBaseGuardError(f"could not run `gh`: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise PrBaseGuardError(f"`gh {' '.join(args[:3])}` failed (exit {result.returncode}): {detail or 'no output'}")
    return result


def _head_matches_repo(item: dict[str, object], owner: str, name: str) -> bool:
    repository = item.get("headRepository")
    if isinstance(repository, dict):
        full_name = repository.get("nameWithOwner")
        if isinstance(full_name, str) and full_name.lower() != f"{owner}/{name}".lower():
            return False
        repo_name = repository.get("name")
        if isinstance(repo_name, str) and repo_name.lower() != name.lower():
            return False
    owner_block = item.get("headRepositoryOwner")
    if isinstance(owner_block, dict):
        login = owner_block.get("login")
        if isinstance(login, str) and login.lower() != owner.lower():
            return False
    return True


def _open_pr_from_item(item: object, owner: str, name: str) -> OpenPullRequest | None:
    if not isinstance(item, dict):
        raise PrBaseGuardError("could not parse the open-PR list: each entry must be an object")
    number = item.get("number")
    head_ref = item.get("headRefName")
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(head_ref, str) or not head_ref:
        raise PrBaseGuardError("could not parse the open-PR list: an entry is missing number or headRefName")
    if not _head_matches_repo(item, owner, name):
        return None
    base_ref = item.get("baseRefName")
    return OpenPullRequest(number=number, head_ref=head_ref, base_ref=base_ref if isinstance(base_ref, str) else "")


def list_open_pull_requests(repo: str, base: str) -> list[OpenPullRequest]:
    """Open pull requests in ``repo`` whose head branch is ``base``."""
    safe_repo = _safe_repo(repo)
    safe_base = _safe_branch(base, "base branch")
    owner, name = safe_repo.split("/", 1)
    result = _run_gh(
        [
            "pr",
            "list",
            "--repo",
            safe_repo,
            "--state",
            "open",
            "--head",
            safe_base,
            "--limit",
            str(OPEN_PR_LIMIT),
            "--json",
            "number,headRefName,baseRefName,headRepositoryOwner,headRepository",
        ]
    )
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise PrBaseGuardError(f"could not parse the open-PR list returned by gh: {exc}") from exc
    if not isinstance(payload, list):
        raise PrBaseGuardError("could not parse the open-PR list returned by gh: expected a JSON array")
    if len(payload) >= OPEN_PR_LIMIT:
        raise PrBaseGuardError(f"gh returned {len(payload)} open PRs for head {safe_base!r}, the search limit; refusing to guess from a truncated list")
    matched: list[OpenPullRequest] = []
    for entry in payload:
        pr = _open_pr_from_item(entry, owner, name)
        if pr is not None and pr.head_ref == safe_base:
            matched.append(pr)
    return matched


def _stacked_candidates(base: str, open_prs: Iterable[OpenPullRequest], pr_number: int | None) -> list[OpenPullRequest]:
    return sorted(
        (pr for pr in open_prs if pr.head_ref == base and pr.number != pr_number),
        key=lambda pr: pr.number,
    )


def _rejected_message(base: str, repo: str, pr_number: int | None) -> str:
    target_repo = repo or "<owner>/<repo>"
    if pr_number is not None:
        action = f"retarget it at '{MAIN_BRANCH}' with `gh api -X PATCH repos/{target_repo}/pulls/{pr_number} -F base={MAIN_BRANCH}` (or edit the base branch in the PR)"
    else:
        action = f"target '{MAIN_BRANCH}' when opening the PR (edit the base branch in the PR to retarget an existing one)"
    return f"PR base branch {base!r} is not '{MAIN_BRANCH}' and is not the head branch of any open pull request. A PR must target '{MAIN_BRANCH}' or the head branch of an open PR (a stacked PR): {action}, or stack it on the head branch of an open PR. Never target a synthetic integration branch."


def evaluate_base(
    base: str,
    open_prs: Iterable[OpenPullRequest],
    *,
    head: str = "",
    pr_number: int | None = None,
    repo: str = "",
) -> BaseVerdict:
    """Decide whether ``base`` may back a PR given the open PRs whose head is ``base``."""
    if base == MAIN_BRANCH:
        return BaseVerdict(True, f"PR base branch '{MAIN_BRANCH}' is allowed")
    if head and base == head:
        return BaseVerdict(False, f"PR base branch {base!r} is the PR's own head branch; a PR cannot target itself")
    stacked = _stacked_candidates(base, open_prs, pr_number)
    if stacked:
        numbers = ", ".join(f"#{pr.number}" for pr in stacked)
        return BaseVerdict(True, f"PR base branch {base!r} is the head branch of open pull request(s) {numbers}; stacked PR allowed", stacked_on=stacked[0].number)
    return BaseVerdict(False, _rejected_message(base, repo, pr_number))


def check_pr_base(
    base: str,
    *,
    repo: str | None = None,
    head: str = "",
    pr_number: int | None = None,
    lister: Callable[[str, str], list[OpenPullRequest]] | None = None,
) -> BaseVerdict:
    """Validate a candidate PR base branch against ``main`` and open PR heads."""
    safe_base = _safe_branch(base, "base branch")
    safe_head = _safe_branch(head, "head branch") if head else ""
    safe_number = _safe_pr(pr_number) if pr_number is not None else None
    if safe_base == MAIN_BRANCH or (safe_head and safe_base == safe_head):
        return evaluate_base(safe_base, (), head=safe_head, pr_number=safe_number, repo=repo or "")
    if not repo:
        raise PrBaseGuardError(f"a GitHub repository (owner/name) is required to verify non-main base branch {safe_base!r}")
    safe_repo = _safe_repo(repo)
    listed = (lister or list_open_pull_requests)(safe_repo, safe_base)
    return evaluate_base(safe_base, listed, head=safe_head, pr_number=safe_number, repo=safe_repo)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fail when a PR's base branch is neither main nor the head branch of an open PR.")
    parser.add_argument("--repo", default=None, help="Repository owner/name (default: $GITHUB_REPOSITORY).")
    parser.add_argument("--base", required=True, help="PR base branch (the target branch).")
    parser.add_argument("--head", default="", help="PR head branch; rejects a base equal to the head and is shown in the verdict.")
    parser.add_argument("--number", type=int, default=None, help="PR number; excluded from open-PR candidates and named in the retarget hint.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY") or None
    try:
        verdict = check_pr_base(args.base, repo=repo, head=args.head or "", pr_number=args.number)
    except PrBaseGuardError as exc:
        print(f"::error::pr-base-guard: {exc}; refusing to pass without verifying the PR base branch")
        return EXIT_ERROR
    if verdict.allowed:
        print(f"pr-base-guard: {verdict.message}")
        return EXIT_OK
    print(f"::error::pr-base-guard: {verdict.message}")
    return EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
