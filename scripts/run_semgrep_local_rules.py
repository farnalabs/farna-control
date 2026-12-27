#!/usr/bin/env python3
"""Run the local Sonar-mirror checks on changed files (FAR-3617).

The main semgrep hook (``scripts/run_semgrep.py``) scans ``backend/src`` only.
Two recurring Sonar findings get fast, changed-files-only local checks here:

* super-linear regex (typescript:S8786) via semgrep rule
  ``.semgrep/super-linear-regex.yml`` on changed
  ``frontend/src/**/*.{ts,tsx,js,vue}``;
* duplicate string literals (python:S1192) via an AST walk
  (``find_duplicate_string_literals``) on changed ``backend/src/**/*.py``,
  ``scripts/**/*.py`` and ``.github/scripts/**/*.py``.

The duplicate-literal check is AST-based, not a regex. A regex matched across
comments and docstrings and across adjacent string boundaries, and it flagged
word-only literals that Sonar S1192 explicitly exempts (a literal containing
only letters, numbers and underscores). The AST check decodes literals with
``ast.parse``, skips docstrings, decorator expressions and the literal
fragments of an f-string (a fragment split out of one f-string is not a
standalone duplicated literal), ignores single-line literals shorter than 6
characters and word-only values, and flags a decoded value (single or double
quotes merge into the same value) repeated at least 3 times in one file.

Changed files are derived from ``git diff --name-only --diff-filter=ACMR
<base>...HEAD`` (committed branch, matching the pre-push stage). No changed
matching file -> no-op exit 0. A finding, invalid config, parse/read failure
or git/semgrep failure -> exit 1 (fail closed; unlike the legacy wrapper's
Windows fail-open tool warning, a new fast gate should never report a skipped
scan as clean).

Usage::

    python scripts/run_semgrep_local_rules.py
    python scripts/run_semgrep_local_rules.py --base origin/main
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SUPER_LINEAR_RULE = ".semgrep/super-linear-regex.yml"

SUPER_LINEAR_SUFFIXES = (".ts", ".tsx", ".js", ".vue")
DUPLICATE_PY_PREFIXES = ("backend/src/", "scripts/", ".github/scripts/")

DUPLICATE_LITERAL_MIN_LENGTH = 6
DUPLICATE_LITERAL_THRESHOLD = 3
_WORD_ONLY_LITERAL = re.compile(r"[A-Za-z0-9_]+")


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


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            ids.add(id(first.value))
    return ids


def _decorator_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for decorator in node.decorator_list:
            ids.update(id(sub_node) for sub_node in ast.walk(decorator))
    return ids


def _fstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            ids.update(id(sub_node) for sub_node in ast.walk(node))
    return ids


def _is_candidate_literal(value: object, node_id: int, excluded_ids: set[int]) -> bool:
    if not isinstance(value, str) or node_id in excluded_ids:
        return False
    if "\n" in value or len(value) < DUPLICATE_LITERAL_MIN_LENGTH:
        return False
    return _WORD_ONLY_LITERAL.fullmatch(value) is None


def find_duplicate_string_literals(source: str, path: str) -> list[str]:
    """Return deterministic findings for duplicate string literals in one source.

    A finding is emitted for a decoded string value repeated at least
    ``DUPLICATE_LITERAL_THRESHOLD`` times, excluding docstrings, decorator
    expressions, f-string fragments, multi-line literals, values shorter than
    ``DUPLICATE_LITERAL_MIN_LENGTH`` and word-only values (Sonar S1192
    exception). Raises ``SyntaxError`` when ``source`` cannot be parsed.
    """
    tree = ast.parse(source, filename=path)
    excluded_ids = _docstring_constant_ids(tree) | _decorator_node_ids(tree) | _fstring_node_ids(tree)
    occurrences: dict[str, list[int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant):
            continue
        if _is_candidate_literal(node.value, id(node), excluded_ids):
            line = int(getattr(node, "lineno", 0))
            occurrences.setdefault(node.value, []).append(line)
    findings: list[str] = []
    for value, lines in sorted(occurrences.items(), key=lambda item: (min(item[1]), item[0])):
        if len(lines) < DUPLICATE_LITERAL_THRESHOLD:
            continue
        line_list = ", ".join(str(line) for line in sorted(lines))
        findings.append(f"{path}: duplicate string literal {value!r} repeated {len(lines)} times at lines {line_list} (Sonar python:S1192)")
    return findings


def check_duplicate_literals(repo_root: Path, files: list[str]) -> int:
    """AST-check ``files`` (repo-relative) for duplicate literals; return an exit code.

    Findings are printed to stderr. Any read or parse failure fails closed
    (return 1) with a clear message rather than reporting the file clean.
    """
    failed = False
    for rel_path in files:
        try:
            source = (repo_root / rel_path).read_text(encoding="utf-8")
            findings = find_duplicate_string_literals(source, rel_path)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            print(f"semgrep-local-rules: FAILED - could not check duplicate string literals in {rel_path}: {exc}", file=sys.stderr)
            failed = True
            continue
        for finding in findings:
            print(f"semgrep-local-rules: {finding}", file=sys.stderr)
        if findings:
            failed = True
    return 1 if failed else 0


def _run_rule(repo_root: Path, rule: str, files: list[str]) -> int:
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
        *files,
    ]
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
    parser = argparse.ArgumentParser(description="Run local Sonar-mirror checks on changed files.")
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
        rc = _run_rule(repo_root, SUPER_LINEAR_RULE, super_linear) or rc
    if duplicate:
        print(f"semgrep-local-rules: checking {len(duplicate)} Python file(s) for duplicate string literals (AST, python:S1192)")
        rc = check_duplicate_literals(repo_root, duplicate) or rc
    if rc:
        print("semgrep-local-rules: FAILED - local Sonar rules reported findings or could not complete", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
