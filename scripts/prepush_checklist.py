#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from scripts.git_hook_env import (
    PIPELINE_EXEMPTION_ENV,
    PIPELINE_EXEMPTIONS,
    PREPUSH_CONFIRM_ENV,
    PREPUSH_CONFIRM_FLAGS,
)

E2B_SANDBOX_HOME = "/home/user"
SKIP_NOTE = "prepush-checklist: skipped (local opt-in marker .git/info/prepush-checklist-enabled is absent in this clone)"

WRAPPER_COMMAND = "python3 scripts/confirmed_push.py --confirm-tests --confirm-coverage --confirm-reviewed <your normal git push arguments>"

NEVER_LIE_WARNING = "Only pass a confirmation flag for an item you actually completed. Passing a flag without doing the work is a delivery-contract breach and does not make the gate pass."

FLAG_BY_ENV = {env_var: flag for flag, env_var in PREPUSH_CONFIRM_FLAGS.items()}

ITEMS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "tests",
        PREPUSH_CONFIRM_ENV["tests"],
        "tests: affected tests were run and pass (only the affected test files, NOT the full backend unit suite)",
        (
            "run: uv run --project backend --no-sync --frozen python scripts/run_affected_tests.py --base origin/main --prepush",
            "frontend changes (from frontend/): pnpm exec vitest run <affected-spec-path> - only the affected Vitest specs, not the full suite when a targeted selection suffices.",
            "do NOT run `pytest tests/unit` at pre-push - the full backend unit suite takes 35-40 minutes and CI runs it.",
            "test-style scanner (changed test files only): uv run --project backend --no-sync --frozen python scripts/run_test_suite_quality.py --changed-files origin/main",
        ),
    ),
    (
        "coverage",
        PREPUSH_CONFIRM_ENV["coverage"],
        "coverage: changed-lines coverage passes: 98% line AND 98% branch on changed executable lines (`scripts/run_coverage_gate.py`), or the diff adds no executable lines (the gate reports the exemption)",
        (
            "fast local check (only the selected tests): python3 scripts/check_changed_coverage.py --modules <changed-module>[,<more>] [--tests <affected-test-path>]",
            "add --modules / --tests until no unmeasured changed lines remain.",
            "frontend changes: run the affected Vitest specs with coverage (or `pnpm run test:unit:coverage` when the change is broad) and the changed-lines gate.",
            "do NOT run the full backend `tests/unit` suite (35-40 min) at pre-push; CI runs it.",
            "docs-only diff or a diff with no executable lines: run `python3 scripts/run_coverage_gate.py --compare-branch origin/main` directly (it reports the exemption).",
        ),
    ),
    (
        "reviewed",
        PREPUSH_CONFIRM_ENV["reviewed"],
        "reviewed: the local pre-PR Reviewer gate ran on the committed branch tip and passed with a parseable `Critical: 0 / Major: 0` (qa-reviewer local Mode B / `/pre-pr-review`)",
        (
            "run: /pre-pr-review --worktree <this worktree>",
            "an empty or unparseable verdict fails closed; fix critical/major findings and re-run the full gate.",
        ),
    ),
)


def git_common_dir() -> Path | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def marker_path(common_dir: Path) -> Path:
    return common_dir / "info" / "prepush-checklist-enabled"


def is_e2b_sandbox(env: Mapping[str, str]) -> bool:
    return env.get("HOME") == E2B_SANDBOX_HOME


def exemption_outcome(exemption: str, sandbox: bool) -> int:
    if not sandbox:
        print(
            f"prepush-checklist: rejected pipeline exemption '{exemption}': {PIPELINE_EXEMPTION_ENV} is accepted only in an E2B sandbox (HOME={E2B_SANDBOX_HOME})",
            file=sys.stderr,
        )
        return 1
    if exemption not in PIPELINE_EXEMPTIONS:
        print(
            f"prepush-checklist: rejected pipeline exemption '{exemption}': allowed values are {', '.join(PIPELINE_EXEMPTIONS)}",
            file=sys.stderr,
        )
        return 1
    print(f"prepush-checklist: ACCEPTED documented pipeline exemption: {exemption} (confirmations not evaluated, E2B sandbox only)")
    return 0


def confirmation_state(environ: Mapping[str, str]) -> dict[str, bool]:
    return {key: environ.get(var) == "1" for key, var, _summary, _remedy in ITEMS}


def render_checklist(confirmed: Mapping[str, bool]) -> str:
    lines: list[str] = ["prepush-checklist: local pre-push confirmation checklist"]
    for key, env_var, summary, remedy in ITEMS:
        box = "x" if confirmed.get(key, False) else " "
        lines.append(f"[{box}] {summary}")
        if not confirmed.get(key, False):
            lines.extend(f"    {line}" for line in remedy)
        flag = FLAG_BY_ENV[env_var]
        lines.append(f"    (confirmed for one push by {flag} / {env_var}=1)")
    lines.extend(
        (
            "",
            "Confirm completed items with (git push itself rejects custom --confirm-* flags; the wrapper sets the confirmation env for that push):",
            f"  {WRAPPER_COMMAND}",
            "",
            NEVER_LIE_WARNING,
        )
    )
    return "\n".join(lines)


def main(
    environ: Mapping[str, str] | None = None,
    common_dir: Path | None = None,
) -> int:
    env = os.environ if environ is None else environ
    sandbox = is_e2b_sandbox(env)
    exemption = env.get(PIPELINE_EXEMPTION_ENV)
    if exemption is not None:
        return exemption_outcome(exemption, sandbox)
    if not sandbox:
        resolved = common_dir if common_dir is not None else git_common_dir()
        if resolved is None:
            print(
                "prepush-checklist: skipped (could not resolve the git common dir with `git rev-parse --git-common-dir`)",
                file=sys.stderr,
            )
            return 0
        if not marker_path(resolved).exists():
            print(SKIP_NOTE, file=sys.stderr)
            return 0

    confirmed = confirmation_state(env)
    print(render_checklist(confirmed))
    unconfirmed = [key for key, _env_var, _summary, _remedy in ITEMS if not confirmed[key]]
    if unconfirmed:
        print(
            "prepush-checklist: push rejected - unconfirmed item(s): " + ", ".join(unconfirmed) + ". Complete each item above and push with scripts/confirmed_push.py.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
