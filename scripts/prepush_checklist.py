#!/usr/bin/env python3
"""Local pre-push confirmation checklist hook.

Runs as the first ``pre-push`` pre-commit hook. Prints the three things an
agent must have completed before pushing (affected tests, changed-lines
coverage, local pre-PR review) and refuses the push until each completed item
is explicitly confirmed through the wrapper ``scripts/confirmed_push.py``.

The check is local-clone opt-in: it enforces only when the marker file
``<git-common-dir>/info/prepush-checklist-enabled`` exists. Linked worktrees
share the common git dir, so one marker covers every worktree of the clone.
When the marker is absent the hook prints one skip note and exits 0, which
keeps automated E2B sandbox pipelines (whose clones never get the marker)
unaffected.

The hook reads three environment variables set by ``scripts/confirmed_push.py``
for one push:

- ``FARNA_PUSH_CONFIRM_TESTS``
- ``FARNA_PUSH_CONFIRM_COVERAGE``
- ``FARNA_PUSH_CONFIRM_REVIEWED``

Each must be exactly ``"1"`` to count as confirmed. ``git push`` rejects
custom flags, so ``confirmed_push.py`` carries the flags and sets the
environment for the push.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

SKIP_NOTE = "prepush-checklist: skipped (local opt-in marker .git/info/prepush-checklist-enabled is absent in this clone)"

WRAPPER_COMMAND = "python3 scripts/confirmed_push.py --confirm-tests --confirm-coverage --confirm-reviewed <your normal git push arguments>"

NEVER_LIE_WARNING = "Only pass a confirmation flag for an item you actually completed. Passing a flag without doing the work is a delivery-contract breach and does not make the gate pass."

CONFIRM_FLAGS_BY_KEY: dict[str, str] = {
    "tests": "--confirm-tests",
    "coverage": "--confirm-coverage",
    "reviewed": "--confirm-reviewed",
}

# (key, environment variable, checklist item summary, remedy lines)
ITEMS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "tests",
        "FARNA_PUSH_CONFIRM_TESTS",
        "tests: affected tests were run and pass (only the affected test files, NOT the full backend unit suite)",
        (
            "run: uv run --project backend --no-sync --frozen python scripts/run_affected_tests.py --base origin/main",
            "do NOT run `pytest tests/unit` at pre-push - the full backend unit suite takes 35-40 minutes and CI runs it.",
        ),
    ),
    (
        "coverage",
        "FARNA_PUSH_CONFIRM_COVERAGE",
        "coverage: changed-lines coverage passes: 98% line AND 98% branch on changed executable lines (`scripts/run_coverage_gate.py`), or the diff adds no executable lines (the gate reports the exemption)",
        (
            "fast local check (only the selected tests): python3 scripts/check_changed_coverage.py --modules <changed-module>[,<more>] [--tests <affected-test-path>]",
            "add --modules / --tests until no unmeasured changed lines remain.",
            "frontend changes: run the affected Vitest specs with coverage (or `pnpm run test:unit:coverage` when the change is broad) and the changed-lines gate.",
            "do NOT run the full backend `tests/unit` suite (35-40 min) at pre-push; CI runs it.",
            "a docs-only diff, or a diff with no executable lines, is exempt - the gate reports the exemption.",
        ),
    ),
    (
        "reviewed",
        "FARNA_PUSH_CONFIRM_REVIEWED",
        "reviewed: the local pre-PR Reviewer gate ran on the committed branch tip and passed with a parseable `Critical: 0 / Major: 0` (qa-reviewer local Mode B / `/pre-pr-review`)",
        (
            "run: /pre-pr-review --worktree <this worktree>",
            "an empty or unparseable verdict fails closed; fix critical/major findings and re-run the full gate.",
        ),
    ),
)


def git_common_dir(argv: Sequence[str] | None = None) -> Path | None:
    """Resolve the shared git dir with ``git rev-parse --git-common-dir``.

    Returns an absolute path, or ``None`` when git cannot be invoked or fails.
    A relative answer (the main tree prints ``.git``) resolves against the
    current working directory, which is what git itself resolves it against.
    """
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
    """The opt-in marker path inside a git common dir."""
    return common_dir / "info" / "prepush-checklist-enabled"


def confirmation_state(environ: Mapping[str, str]) -> dict[str, bool]:
    """Whether each checklist item is confirmed (env var exactly ``"1"``)."""
    return {key: environ.get(var) == "1" for key, var, _summary, _remedy in ITEMS}


def render_checklist(confirmed: Mapping[str, bool]) -> str:
    """Render the full checklist with ``[x]`` / ``[ ]`` and remedies."""
    lines: list[str] = ["prepush-checklist: local pre-push confirmation checklist"]
    for key, env_var, summary, remedy in ITEMS:
        box = "x" if confirmed.get(key, False) else " "
        lines.append(f"[{box}] {summary}")
        if not confirmed.get(key, False):
            lines.extend(f"    {line}" for line in remedy)
        flag = CONFIRM_FLAGS_BY_KEY[key]
        lines.append(f"    (confirmed for one push by {flag} / {env_var}=1)")
    lines.append("")
    lines.append("Confirm completed items with (git push itself rejects custom --confirm-* flags; the wrapper sets the confirmation env for that push):")
    lines.append(f"  {WRAPPER_COMMAND}")
    lines.append("")
    lines.append(NEVER_LIE_WARNING)
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    common_dir: Path | None = None,
) -> int:
    """Run the checklist. Exit 0 when marker is absent or all items confirmed."""
    del argv  # hook carries no arguments; accepted for testability
    env = os.environ if environ is None else environ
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
