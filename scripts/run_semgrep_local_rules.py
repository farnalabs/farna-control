#!/usr/bin/env python3
"""Run the local Sonar-mirror semgrep rules on changed files (FAR-3617).

The main semgrep hook (``scripts/run_semgrep.py``) scans ``backend/src`` only.
The two rules added for recurring Sonar findings also apply to
``frontend/src`` (super-linear regex, typescript:S8786) and ``scripts`` /
``.github/scripts`` (duplicate string literals, python:S1192), so this wrapper
selects the changed files for those families and invokes semgrep on just them:

* super-linear regex rule (``.semgrep/super-linear-regex.yml``) on changed
  ``frontend/src/**/*.{ts,tsx,js,vue}``;
* duplicate string literal rule (``.semgrep/duplicate-string-literal.yml``) on
  changed ``backend/src/**/*.py``, ``scripts/**/*.py`` and
  ``.github/scripts/**/*.py``.

Changed files are derived from ``git diff --name-only --diff-filter=ACMR
<base>...HEAD`` (committed branch, matching the pre-push stage). No changed
matching file -> no-op exit 0. A finding, invalid config or git/semgrep failure
-> exit 1 (fail closed; unlike the legacy wrapper's Windows fail-open tool
warning, a new fast gate should never report a skipped scan as clean).

Usage::

    python scripts/run_semgrep_local_rules.py
    python scripts/run_semgrep_local_rules.py --base origin/main
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SUPER_LINEAR_RULE = ".semgrep/super-linear-regex.yml"
DUPLICATE_LITERAL_RULE = ".semgrep/duplicate-string-literal.yml"

SUPER_LINEAR_SUFFIXES = (".ts", ".tsx", ".js", ".vue")
DUPLICATE_PY_PREFIXES = ("backend/src/", "scripts/", ".github/scripts/")


def _git_diff_names(repo_root: Path, base: str) -> list[str]:
    completed = subprocess.run(  # NOSONAR S8705 - fixed git argv, no shell; base is a local CLI ref
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"git diff {base}...HEAD failed: {detail or 'exit ' + str(completed.returncode)}")
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def select_files(changed: list[str]) -> tuple[list[str], list[str]]:
    """Return ``(super_linear_files, duplicate_literal_files)`` for a diff list."""
    super_linear = sorted(path for path in changed if path.startswith("frontend/src/") and path.endswith(SUPER_LINEAR_SUFFIXES) and not path.endswith((".spec.ts", ".test.ts")))
    duplicate = sorted(path for path in changed if path.startswith(DUPLICATE_PY_PREFIXES) and path.endswith(".py"))
    return super_linear, duplicate


def _run_rule(repo_root: Path, rule: str, files: list[str], baseline: str | None = None) -> int:
    if not files:
        return 0
    cmd = [
        "uv",
        "run",
        "--project",
        "backend",
        "--no-sync",
        "--frozen",
        "semgrep",
        "scan",
        f"--config={rule}",
        "--error",
        "--timeout",
        "60",
    ]
    if baseline:
        cmd.extend(["--baseline-commit", baseline])
    cmd.extend(files)
    try:
        completed = subprocess.run(cmd, cwd=str(repo_root), check=False, timeout=180)
    except FileNotFoundError:
        print(f"semgrep-local-rules: FAILED - uv/semgrep executable not found while running {rule}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print(f"semgrep-local-rules: FAILED - semgrep timed out after 180s while running {rule}", file=sys.stderr)
        return 1
    if completed.returncode != 0:
        print(f"semgrep-local-rules: FAILED - {rule} reported findings or failed (exit {completed.returncode})", file=sys.stderr)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local Sonar-mirror semgrep rules on changed files.")
    parser.add_argument("--base", default="origin/main", help="Base ref to diff against (default: origin/main).")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root to check (default: this checkout).")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    try:
        changed = _git_diff_names(repo_root, args.base)
    except (RuntimeError, OSError) as exc:
        print(f"semgrep-local-rules: FAILED - {exc}", file=sys.stderr)
        return 1
    super_linear, duplicate = select_files(changed)
    if not super_linear and not duplicate:
        print("semgrep-local-rules: no changed files for the local Sonar rules — nothing to scan")
        return 0
    rc = 0
    if super_linear:
        print(f"semgrep-local-rules: scanning {len(super_linear)} frontend file(s) with {SUPER_LINEAR_RULE}")
        rc = _run_rule(repo_root, SUPER_LINEAR_RULE, super_linear, args.base) or rc
    if duplicate:
        print(f"semgrep-local-rules: scanning {len(duplicate)} Python file(s) with {DUPLICATE_LITERAL_RULE}")
        rc = _run_rule(repo_root, DUPLICATE_LITERAL_RULE, duplicate, args.base) or rc
    if rc:
        print("semgrep-local-rules: FAILED - local Sonar rules reported findings or could not complete", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
