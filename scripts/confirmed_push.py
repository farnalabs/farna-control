#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from scripts.git_hook_env import PREPUSH_CONFIRM_FLAGS

NO_VERIFY_ACCEPTED_FLAGS: frozenset[str] = frozenset({"--no-veri", "--no-verif", "--no-verify"})

FLAGS_USAGE = " ".join(f"[{flag}]" for flag in PREPUSH_CONFIRM_FLAGS)

USAGE = (
    "Usage:\n"
    f"  python3 scripts/confirmed_push.py {FLAGS_USAGE} <git push arguments>\n"
    "\n"
    "Confirmation flags (anywhere before `--`; each sets one pre-push checklist env var to 1 for this push):\n" + "".join(f"  {flag:<20}set {env_var}=1\n" for flag, env_var in PREPUSH_CONFIRM_FLAGS.items()) + "\n"
    "All other arguments (including everything after `--`) are forwarded unchanged to `git push`.\n"
    "Unconfirmed env vars are cleared from the child environment, even if inherited.\n"
    "`--no-verify` is refused: the wrapper must not bypass git hooks.\n"
    "`--help` prints this message and exits without pushing.\n"
)


def parse_args(argv: Sequence[str]) -> tuple[set[str], list[str], bool]:
    confirmed: set[str] = set()
    git_args: list[str] = []
    help_requested = False
    parsing_flags = True
    for arg in argv:
        if parsing_flags and arg == "--":
            parsing_flags = False
            git_args.append(arg)
            continue
        if parsing_flags and arg in PREPUSH_CONFIRM_FLAGS:
            confirmed.add(PREPUSH_CONFIRM_FLAGS[arg])
            continue
        if parsing_flags and arg in ("--help", "-h"):
            help_requested = True
            continue
        git_args.append(arg)
    return confirmed, git_args, help_requested


def build_env(environ: Mapping[str, str], confirmed: set[str]) -> dict[str, str]:
    env = dict(environ)
    for env_var in PREPUSH_CONFIRM_FLAGS.values():
        if env_var in confirmed:
            env[env_var] = "1"
        else:
            env.pop(env_var, None)
    return env


def dispatch(git_args: Sequence[str], env: Mapping[str, str]) -> int:
    completed = subprocess.run(["git", "push", *git_args], env=dict(env), check=False)
    return int(completed.returncode)


def _has_no_verify_bypass(argv: Sequence[str]) -> bool:
    for arg in argv:
        if arg == "--":
            return False
        if arg in NO_VERIFY_ACCEPTED_FLAGS:
            return True
    return False


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    confirmed, git_args, help_requested = parse_args(args)
    if help_requested:
        print(USAGE, end="")
        return 0
    if _has_no_verify_bypass(args):
        print(
            "confirmed_push: refusing --no-verify - the wrapper must not bypass git hooks; remove --no-verify and push again.",
            file=sys.stderr,
        )
        return 2
    env = build_env(os.environ if environ is None else environ, confirmed)
    return dispatch(git_args, env)


if __name__ == "__main__":
    sys.exit(main())
