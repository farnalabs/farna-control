#!/usr/bin/env python3
"""Merge-train fingerprint workflow steps, executable outside GitHub Actions.

Two subcommands the merge-queue workflow calls directly:

``compute``
    Reads the train state, orders the validated PR heads by the ADMISSION order
    (``merged_prs``, oldest first - never by PR number), reads the composed
    branch tree from git, hashes the workflow/script assets and records the
    environment the caller actually observed, then writes the fingerprint JSON.

``guard``
    Evaluates a current fingerprint against the recorded failure-fingerprint
    comments and writes the bounded revalidation decision.

Keeping the logic in a script (rather than inline workflow shell) lets the
tests exercise the actual computation against a real temporary git repository.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import train_evidence as te  # noqa: E402

#: The files whose content shapes validation. Their content hashes are part of
#: the fingerprint, so a change to any of them invalidates a recorded failure.
#: The merge-queue build step passes the same list explicitly; a test pins the
#: two in sync.
FINGERPRINT_ASSETS: tuple[str, ...] = (
    ".github/workflows/merge-queue.yml",
    ".github/workflows/merge-validate.yml",
    ".github/workflows/merge-diagnose.yml",
    "scripts/train_evidence.py",
    ".github/scripts/merge_train_build.py",
    ".github/scripts/merge_train_admit.py",
    ".github/scripts/merge_train_eligibility.py",
    ".github/scripts/merge_train_triage.py",
    ".github/scripts/merge_train_fingerprint.py",
)


def observe_environment() -> dict[str, str]:
    """Observe the runner environment through the shared fingerprint source.

    Both the admission job and the build fingerprint step call this function
    without ``--env`` overrides: admission from ``park_known_failing_composition``
    and build from the ``compute`` CLI default. Both jobs run the same pinned
    ``setup-uv`` Python version, so the observed ``python`` value is derived
    identically in each job.
    """
    return {
        "runner_os": os.environ.get("RUNNER_OS") or "unknown",
        "runner_arch": os.environ.get("RUNNER_ARCH") or "unknown",
        # GitHub's hosted-runner variables are mixed-case (not UPPER_CASE).
        "image_os": os.environ.get("ImageOS") or "unknown",  # noqa: SIM112
        "image_version": os.environ.get("ImageVersion") or "unknown",  # noqa: SIM112
        "python": platform.python_version() or "unknown",
    }


def composition_fingerprint(
    *,
    base_sha: str,
    heads: Sequence[Sequence[Any]],
    repo_root: Path,
    assets: Sequence[str] | None = None,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute the pre-build composition inputs fingerprint.

    Used by admission to consult the recorded known-failing state before the
    train branch is composed. ``assets`` defaults to :data:`FINGERPRINT_ASSETS`
    and ``environment`` to the observed runner environment.
    """
    return te.compute_inputs_fingerprint(
        base_sha=base_sha,
        heads=heads,
        repo_root=repo_root,
        assets=FINGERPRINT_ASSETS if assets is None else assets,
        environment=observe_environment() if environment is None else environment,
    )


def ordered_heads(state: dict[str, Any]) -> list[list[Any]]:
    """Return ``[[pr_number, head_sha], ...]`` in admission order (merged_prs)."""
    merged = [int(num) for num in (state.get("merged_prs") or [])]
    if not merged:
        raise ValueError("train state records no merged_prs")
    heads = state.get("validated_heads") or {}
    ordered: list[list[Any]] = []
    for num in merged:
        sha = heads.get(str(num)) or heads.get(num)
        if not sha:
            raise ValueError(f"train state records no validated head for PR #{num}")
        ordered.append([num, str(sha)])
    return ordered


def resolve_tree(repo_root: Path, branch: str) -> str:
    """Return the tree SHA of the local train branch."""
    result = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}^{{tree}}"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    tree = result.stdout.strip()
    if not tree:
        raise ValueError(f"could not resolve the tree of branch {branch!r}")
    return tree


def parse_env_entries(entries: Sequence[str]) -> dict[str, str]:
    environment: dict[str, str] = {}
    for item in entries:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"invalid --env entry: {item!r}")
        environment[key] = value
    return environment


def compute(
    *,
    state_path: Path,
    branch: str,
    repo_root: Path,
    assets: Sequence[str],
    environment: dict[str, str],
) -> dict[str, Any]:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("train state is not a JSON object")
    base_sha = str(state.get("base_sha") or "").strip()
    if not base_sha:
        raise ValueError("train state records no base_sha")
    heads = ordered_heads(state)
    tree_sha = resolve_tree(repo_root, branch)
    return te.compute_fingerprint(
        base_sha=base_sha,
        tree_sha=tree_sha,
        heads=heads,
        repo_root=repo_root,
        assets=assets,
        environment=environment,
    )


def guard(*, current_path: Path, comments_path: Path, ttl_minutes: int, now_epoch: int | None) -> dict[str, Any]:
    current = json.loads(current_path.read_text(encoding="utf-8"))
    raw_comments = json.loads(comments_path.read_text(encoding="utf-8"))
    if isinstance(raw_comments, dict):
        raw_comments = raw_comments.get("comments") or []
    comments = [comment for comment in raw_comments if isinstance(comment, dict)]
    if now_epoch is None:
        import datetime as dt

        now_epoch = int(dt.datetime.now(dt.UTC).timestamp())
    return te.check_fingerprint_guard(current, comments, ttl_minutes=ttl_minutes, now_epoch=now_epoch)


def _load_comments(comments_path: Path) -> list[dict[str, Any]]:
    """Read the PR comment list, failing open to an empty list."""
    if not comments_path.is_file():
        return []
    try:
        raw_comments = json.loads(comments_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(raw_comments, dict):
        raw_comments = raw_comments.get("comments") or []
    if not isinstance(raw_comments, list):
        return []
    return [comment for comment in raw_comments if isinstance(comment, dict)]


def preflight_plan(*, current_path: Path, comments_path: Path) -> dict[str, Any]:
    """Decide whether a targeted preflight should run before full validation.

    The selection comes from the latest durable failure record on the admitted
    PRs (the failing-files marker written beside the failure fingerprint) and is
    used even when the composition inputs changed (moved main, new push, asset
    change, TTL expiry) - that is exactly the re-admission case a targeted
    preflight saves a full validation on. A cached ``passed`` preflight outcome
    is honoured ONLY when its inputs fingerprint matches the current composition
    (a changed input invalidates it). Unreadable or missing comment state is
    treated as "no selection", so the full required validation runs (fail open).
    """
    current = json.loads(current_path.read_text(encoding="utf-8"))
    if not isinstance(current, dict):
        raise ValueError("train fingerprint is not a JSON object")
    inputs_fingerprint = str(current.get("inputs_fingerprint") or "").strip()
    if len(inputs_fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in inputs_fingerprint):
        raise ValueError("train fingerprint records no valid inputs_fingerprint")
    comments = _load_comments(comments_path)
    selection_record = te.latest_failing_selection(comments)
    selection = list(selection_record["files"]) if selection_record else []
    origin_jobs = list(selection_record.get("origin_jobs") or []) if selection_record else []
    cached = te.latest_preflight_outcome(comments, inputs_fingerprint)
    cached_outcome = str(cached["outcome"]) if cached else ""
    if not selection:
        return {
            "schema_version": 1,
            "inputs_fingerprint": inputs_fingerprint,
            "required": False,
            "selection": [],
            "origin_jobs": [],
            "cached_outcome": cached_outcome,
            "reason": "no recorded failing test selection for the admitted PRs; full validation runs",
        }
    environment_reason = te.preflight_environment_reason(selection, origin_jobs)
    if environment_reason is not None:
        return {
            "schema_version": 1,
            "inputs_fingerprint": inputs_fingerprint,
            "required": False,
            "selection": [],
            "origin_jobs": origin_jobs,
            "cached_outcome": cached_outcome,
            "reason": environment_reason,
        }
    if cached_outcome == "passed":
        return {
            "schema_version": 1,
            "inputs_fingerprint": inputs_fingerprint,
            "required": False,
            "selection": selection,
            "origin_jobs": origin_jobs,
            "cached_outcome": cached_outcome,
            "reason": f"targeted preflight already passed for this exact composition ({inputs_fingerprint[:12]}); proceeding to the full required validation",
        }
    return {
        "schema_version": 1,
        "inputs_fingerprint": inputs_fingerprint,
        "required": True,
        "selection": selection,
        "origin_jobs": origin_jobs,
        "cached_outcome": cached_outcome,
        "reason": f"previously observed failing test selection recorded ({len(selection)} file(s)); running a targeted preflight before full validation",
    }


def _cli_preflight_plan(args: argparse.Namespace) -> int:
    plan = preflight_plan(current_path=Path(args.current), comments_path=Path(args.comments))
    text = json.dumps(plan, indent=2, sort_keys=True)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    te.append_github_output(
        args.github_output,
        [
            ("preflight_required", "true" if plan["required"] else "false"),
            ("preflight_selection", " ".join(plan["selection"])),
            ("preflight_cached_outcome", plan["cached_outcome"]),
            ("preflight_reason", " ".join(str(plan["reason"]).split())),
        ],
    )
    print(json.dumps({"required": plan["required"], "selection": plan["selection"], "cached_outcome": plan["cached_outcome"]}, sort_keys=True))
    return 0


def _cli_compute(args: argparse.Namespace) -> int:
    environment = parse_env_entries(args.env)
    payload = compute(
        state_path=Path(args.state),
        branch=args.branch,
        repo_root=Path(args.repo_root),
        assets=args.asset,
        environment=environment or observe_environment(),
    )
    text = json.dumps(payload, indent=2, sort_keys=True)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n", encoding="utf-8")
    te.append_github_output(
        args.github_output,
        [
            ("inputs_fingerprint", payload["inputs_fingerprint"]),
            ("train_fingerprint", payload["train_fingerprint"]),
        ],
    )
    print(json.dumps({k: payload[k] for k in ("inputs_fingerprint", "train_fingerprint")}, sort_keys=True))
    return 0


def _cli_guard(args: argparse.Namespace) -> int:
    result = guard(
        current_path=Path(args.current),
        comments_path=Path(args.comments),
        ttl_minutes=args.ttl_minutes,
        now_epoch=args.now,
    )
    te.append_github_output(
        args.github_output,
        [("blocked", "true" if result["blocked"] else "false"), ("reason", str(result["reason"]))],
    )
    print(json.dumps(result, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge-train fingerprint workflow helper")
    sub = parser.add_subparsers(dest="command", required=True)

    compute_parser = sub.add_parser("compute", help="Compute the train fingerprint")
    compute_parser.add_argument("--state", required=True)
    compute_parser.add_argument("--branch", required=True)
    compute_parser.add_argument("--repo-root", default=".")
    compute_parser.add_argument("--asset", action="append", default=[])
    compute_parser.add_argument("--env", action="append", default=[])
    compute_parser.add_argument("--out", required=True)
    compute_parser.add_argument("--github-output", default="")
    compute_parser.set_defaults(func=_cli_compute)

    guard_parser = sub.add_parser("guard", help="Evaluate a recorded failure fingerprint")
    guard_parser.add_argument("--current", required=True)
    guard_parser.add_argument("--comments", required=True)
    guard_parser.add_argument("--ttl-minutes", type=int, default=120)
    guard_parser.add_argument("--now", type=int, default=None)
    guard_parser.add_argument("--github-output", default="")
    guard_parser.set_defaults(func=_cli_guard)

    preflight_parser = sub.add_parser("preflight-plan", help="Plan a targeted preflight from recorded failing tests")
    preflight_parser.add_argument("--current", required=True)
    preflight_parser.add_argument("--comments", required=True)
    preflight_parser.add_argument("--out", default="")
    preflight_parser.add_argument("--github-output", default="")
    preflight_parser.set_defaults(func=_cli_preflight_plan)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"merge_train_fingerprint: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
