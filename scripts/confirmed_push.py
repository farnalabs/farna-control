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
from scripts.git_hook_env import (
    PIPELINE_EXEMPTION_ENV,
    PIPELINE_EXEMPTIONS,
    PREPUSH_CONFIRM_FLAGS,
)

NO_VERIFY_ACCEPTED_FLAGS: frozenset[str] = frozenset({"--no-veri", "--no-verif", "--no-verify"})
EXEMPT_FLAG = "--exempt"
EXEMPTIONS_USAGE = ", ".join(PIPELINE_EXEMPTIONS)

FLAGS_USAGE = " ".join(f"[{flag}]" for flag in PREPUSH_CONFIRM_FLAGS)

USAGE = (
    "Usage:\n"
    f"  python3 scripts/confirmed_push.py {FLAGS_USAGE} [{EXEMPT_FLAG} <reason>] <git push arguments>\n"
    "\n"
    "Confirmation flags (anywhere before `--`; each sets one pre-push checklist env var to 1 for this push):\n" + "".join(f"  {flag:<20}set {env_var}=1\n" for flag, env_var in PREPUSH_CONFIRM_FLAGS.items()) + "\n"
    f"Exemption flag (anywhere before `--`; sets {PIPELINE_EXEMPTION_ENV}=<reason> for this push):\n"
    f"  {EXEMPT_FLAG} <reason>      allowed reasons: {EXEMPTIONS_USAGE}\n"
    f"  {EXEMPT_FLAG}=<reason>      same as above\n"
    "Documented pipeline exemptions are accepted only in an E2B sandbox (HOME=/home/user); never set one outside those documented pipeline paths.\n"
    "All other arguments (including everything after `--`) are forwarded unchanged to `git push`.\n"
    "Unconfirmed env vars and an unused pipeline exemption are cleared from the child environment, even if inherited.\n"
    "`--no-verify` is refused: the wrapper must not bypass git hooks.\n"
    "`--help` prints this message and exits without pushing.\n"
)


class ParsedArgs:
    __slots__ = ("confirmed", "error", "exemption", "git_args", "help_requested")

    def __init__(self, confirmed: set[str], exemption: str | None, git_args: list[str], help_requested: bool, error: str | None) -> None:
        self.confirmed = confirmed
        self.exemption = exemption
        self.git_args = git_args
        self.help_requested = help_requested
        self.error = error


def parse_args(argv: Sequence[str]) -> ParsedArgs:
    confirmed: set[str] = set()
    exemption: str | None = None
    git_args: list[str] = []
    help_requested = False
    error: str | None = None
    parsing_flags = True
    index = 0
    while index < len(argv):
        arg = argv[index]
        if parsing_flags and arg == "--":
            parsing_flags = False
            git_args.append(arg)
        elif parsing_flags and arg in PREPUSH_CONFIRM_FLAGS:
            confirmed.add(PREPUSH_CONFIRM_FLAGS[arg])
        elif parsing_flags and arg in ("--help", "-h"):
            help_requested = True
        elif parsing_flags and arg == EXEMPT_FLAG:
            if index + 1 >= len(argv):
                error = f"{EXEMPT_FLAG} requires a reason (allowed: {EXEMPTIONS_USAGE})"
            else:
                index += 1
                exemption = argv[index]
        elif parsing_flags and arg.startswith(f"{EXEMPT_FLAG}="):
            exemption = arg.split("=", 1)[1]
        else:
            git_args.append(arg)
        index += 1
    return ParsedArgs(confirmed, exemption, git_args, help_requested, error)


def build_env(environ: Mapping[str, str], confirmed: set[str], exemption: str | None) -> dict[str, str]:
    env = dict(environ)
    for env_var in PREPUSH_CONFIRM_FLAGS.values():
        if env_var in confirmed:
            env[env_var] = "1"
        else:
            env.pop(env_var, None)
    if exemption is None:
        env.pop(PIPELINE_EXEMPTION_ENV, None)
    else:
        env[PIPELINE_EXEMPTION_ENV] = exemption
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
    parsed = parse_args(args)
    if parsed.help_requested:
        print(USAGE, end="")
        return 0
    if parsed.error is not None:
        print(f"confirmed_push: {parsed.error}", file=sys.stderr)
        return 2
    if parsed.exemption is not None and parsed.exemption not in PIPELINE_EXEMPTIONS:
        print(
            f"confirmed_push: rejecting {EXEMPT_FLAG} reason '{parsed.exemption}': allowed reasons are {EXEMPTIONS_USAGE}",
            file=sys.stderr,
        )
        return 2
    if _has_no_verify_bypass(args):
        print(
            "confirmed_push: refusing --no-verify - the wrapper must not bypass git hooks; remove --no-verify and push again.",
            file=sys.stderr,
        )
        return 2
    env = build_env(os.environ if environ is None else environ, parsed.confirmed, parsed.exemption)
    return dispatch(parsed.git_args, env)


if __name__ == "__main__":
    sys.exit(main())
