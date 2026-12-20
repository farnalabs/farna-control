#!/usr/bin/env python3
"""Close landed source PRs and clean up their branches after a batch lands.

FAR-3472 / ADR 074 decision 8: the merge train lands a validated batch through
one reserved batch PR instead of merging each source PR individually, and the
batch PR body carries no closing keywords. The source PRs are therefore closed
explicitly from the durable batch manifest by
``batch_promotion.close_landed_source_prs``, which this module exposes as the
workflow's post-landing cleanup entry point.

The durable-manifest behaviour (only landed sources of a landed/partially landed
batch, pinned-head check, newer-commit and stacked-branch preservation,
idempotent delivery comment marker) lives in ``batch_promotion.py`` and is
unit-tested there; this module only parses the CLI arguments and emits the
GitHub step outputs. FAR-3473 extends the delivery record on top of that
closure rather than replacing it.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any


def _load_promotion() -> Any:
    """Load the sibling batch_promotion module (its name is not importable)."""
    path = Path(__file__).with_name("batch_promotion.py")
    loader = SourceFileLoader("batch_promotion_for_cleanup", str(path))
    spec = spec_from_loader("batch_promotion_for_cleanup", loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load batch_promotion.py from {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:  # NOSONAR pythonsecurity:S8707 - --github-output is the workflow-provided $GITHUB_OUTPUT path
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Close landed merge-train source PRs and clean up their branches")
    parser.add_argument("--state", required=True, help="local durable state file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default="merge-train-state")
    parser.add_argument("--path-in-branch", default="batch_state.json")
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--repo", required=True, help="GitHub repository slug owner/name")
    parser.add_argument("--github-output", default="")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    promotion = _load_promotion()
    try:
        result: dict[str, Any] = promotion.close_landed_source_prs(
            repo=args.repo,
            batch_id=args.batch_id,
            state_path=args.state,
            ref_path=args.ref_file,
            repo_root=args.repo_root,
            remote=args.remote,
            state_branch=args.state_branch,
            path_in_branch=args.path_in_branch,
        )
    except (promotion.BatchPromotionError, promotion.batch_state.BatchStateError, OSError, ValueError) as exc:
        print(f"::error::batch_source_cleanup: {exc}", file=sys.stderr)
        return 1
    closed = " ".join(str(number) for number in result["closed_prs"])
    preserved = " ".join(str(item["number"]) for item in result["preserved_prs"])
    deleted = " ".join(result["deleted_branches"])
    _write_github_output(
        args.github_output,
        [
            ("closed_prs", closed),
            ("preserved_prs", preserved),
            ("deleted_branches", deleted),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(f"batch_source_cleanup: closed {len(result['closed_prs'])} landed source PR(s) ({closed or 'none'}), preserved {len(result['preserved_prs'])} ({preserved or 'none'}), deleted {len(result['deleted_branches'])} branch(es) ({deleted or 'none'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
