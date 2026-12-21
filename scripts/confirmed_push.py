#!/usr/bin/env python3
"""Push through the local pre-push confirmation checklist.

``git push`` cannot accept custom flags, so this wrapper carries the
confirmation flags, sets the matching environment variables for that one push
(and clears any inherited value for unconfirmed items), and forwards every
other argument unchanged to ``git push``:

    python3 scripts/confirmed_push.py --confirm-tests --confirm-coverage --confirm-reviewed <git push arguments>

The flags may appear before or after the git arguments. Arguments after a
``--`` separator are forwarded unchanged and never parsed as wrapper flags.
``--no-verify`` is refused so the wrapper can never be used to bypass hooks.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence

CONFIRM_FLAGS: dict[str, str] = {
    "--confirm-tests": "FARNA_PUSH_CONFIRM_TESTS",
    "--confirm-coverage": "FARNA_PUSH_CONFIRM_COVERAGE",
    "--confirm-reviewed": "FARNA_PUSH_CONFIRM_REVIEWED",
}

USAGE = """Usage:
  python3 scripts/confirmed_push.py [--confirm-tests] [--confirm-coverage] [--confirm-reviewed] <git push arguments>

Confirmation flags (anywhere before `--`; each sets one pre-push checklist env var to 1 for this push):
  --confirm-tests      set FARNA_PUSH_CONFIRM_TESTS=1
  --confirm-coverage   set FARNA_PUSH_CONFIRM_COVERAGE=1
  --confirm-reviewed   set FARNA_PUSH_CONFIRM_REVIEWED=1

All other arguments (including everything after `--`) are forwarded unchanged to `git push`.
Unconfirmed env vars are cleared from the child environment, even if inherited.
`--no-verify` is refused: the wrapper must not bypass git hooks.
`--help` prints this message and exits without pushing.
"""


def parse_args(argv: Sequence[str]) -> tuple[set[str], list[str], bool]:
    """Split argv into confirmed env var names, git args and a help request.

    Parsed manually so git flags (``--force-with-lease=...``, ``--`` and
    anything else) are forwarded byte-for-byte; nothing is consumed by an
    argument parser. Parsing of wrapper flags stops at the first ``--``.
    """
    confirmed: set[str] = set()
    git_args: list[str] = []
    help_requested = False
    parsing_flags = True
    for arg in argv:
        if parsing_flags and arg == "--":
            parsing_flags = False
            git_args.append(arg)
            continue
        if parsing_flags and arg in CONFIRM_FLAGS:
            confirmed.add(CONFIRM_FLAGS[arg])
            continue
        if parsing_flags and arg in ("--help", "-h"):
            help_requested = True
            continue
        git_args.append(arg)
    return confirmed, git_args, help_requested


def build_env(environ: Mapping[str, str], confirmed: set[str]) -> dict[str, str]:
    """Environment for the child ``git push``.

    Confirmed checklist vars are set to ``"1"``; every unconfirmed checklist
    var is removed, including an inherited value.
    """
    env = dict(environ)
    for env_var in CONFIRM_FLAGS.values():
        if env_var in confirmed:
            env[env_var] = "1"
        else:
            env.pop(env_var, None)
    return env


def dispatch(git_args: Sequence[str], env: Mapping[str, str]) -> int:
    """Run ``git push`` with the given args/environment and return its exit code."""
    completed = subprocess.run(["git", "push", *git_args], env=dict(env), check=False)
    return int(completed.returncode)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Run the wrapper and return the exit code to propagate."""
    args = list(sys.argv[1:] if argv is None else argv)
    confirmed, git_args, help_requested = parse_args(args)
    if help_requested:
        print(USAGE, end="")
        return 0
    if "--no-verify" in git_args:
        print(
            "confirmed_push: refusing --no-verify - the wrapper must not bypass git hooks; remove --no-verify and push again.",
            file=sys.stderr,
        )
        return 2
    env = build_env(os.environ if environ is None else environ, confirmed)
    return dispatch(git_args, env)


if __name__ == "__main__":
    sys.exit(main())
