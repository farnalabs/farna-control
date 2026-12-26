#!/usr/bin/env python3
"""Cross-platform pre-commit wrapper for the Alembic migration collision check.

Replaces `powershell -NoProfile -File tools/check-migration-heads.ps1`.

Two Workers developing in parallel worktrees can independently create a
migration with the same sequential number (e.g. both add "0062_*.py"), which
doesn't show up as a git merge conflict (different filenames) but corrupts the
migration chain — two files claiming the same numeric slot, or two files with
the same `down_revision`, creating a branch in what should be a single linear
history.

This repo's history already has pre-existing pairs of colliding migration
numbers/down_revisions from before this check existed, so it ONLY evaluates
files that are staged/changed in the current commit — it flags a collision only
when a file being committed right now shares a number, revision, or
down_revision with another file (new or old). Pre-existing collisions between
two files neither of which is part of this commit are left alone.

Intentional forks are exempt: a migration whose own `revision` id appears as a
parent in any merge migration's tuple-form `down_revision` is an intentional
branch, not a collision — those files are excluded from the duplicate-number,
duplicate-revision, and duplicate-down_revision checks.

Also runs `alembic heads` and prints a non-fatal WARNING if more than one head
exists, purely for visibility.

Supports ``--diff-range`` (e.g. "main...HEAD"); when given, the set of
"changed" migration files is taken from `git diff --name-only <range>` instead
of the staged files. Exit 0 clean, 1 collision.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
VERSIONS_DIR = str(Path(REPO_ROOT, "backend", "src", "farna", "db", "migrations", "versions"))

_RE_REVISION = re.compile(r"(?m)^revision:\s*str\s*=\s*\"([^\"]+)\"")
_RE_DOWN_STRING = re.compile(r"(?m)^down_revision:.*=\s*\"([^\"]+)\"")
_RE_PREFIX = re.compile(r"^(\d{4})_")
#: A git revision-range argument: never starts with ``-`` and admits only
#: revision-name characters, so a caller-supplied range can never be parsed by
#: git as an option or smuggled as a second argument (pythonsecurity:S8705).
_DIFF_RANGE_RE = re.compile(r"\w[\w./~^@{}-]*", re.ASCII)


def _resolve_repo_root() -> str:
    # Prefer the git repo containing the current directory (so this works from
    # worktree branches, where the branch's new migration files live); fall
    # back to the repo root (tools/ is one level below the repo root).
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if result.returncode == 0:
        cwd_top = result.stdout.strip()
        if cwd_top and Path(cwd_top, "backend", "src", "farna", "db", "migrations", "versions").is_dir():
            return cwd_top
    return REPO_ROOT


_MIGRATIONS_PREFIX = "backend/src/farna/db/migrations/versions/"


def _migration_names_from_output(stdout: str) -> list[str]:
    names: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith(_MIGRATIONS_PREFIX) and line.endswith(".py"):
            names.append(Path(line).name)
    return names


def _migration_names_from_diff(args: list[str]) -> list[str]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError:
        return []
    return _migration_names_from_output(result.stdout)


def _staged_migration_names() -> list[str]:
    return _migration_names_from_diff(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"])


def _merge_head_present() -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def _safe_diff_range(diff_range: str) -> str | None:
    """Return *diff_range* only when it is a safe git revision-range argument.

    The returned string is the fresh ``fullmatch`` result, so the tainted argv
    value does not reach the ``git diff`` subprocess, and the pattern cannot
    start with ``-`` so the value can never be read as a git option
    (pythonsecurity:S8705).
    """
    matched = _DIFF_RANGE_RE.fullmatch(diff_range or "")
    return matched.group(0) if matched else None


def _diff_range_migration_names(diff_range: str) -> list[str]:
    safe_range = _safe_diff_range(diff_range)
    if safe_range is None:
        print(f"check-migration-heads: invalid --diff-range {diff_range!r}", file=sys.stderr)
        sys.exit(1)
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", "--end-of-options", safe_range],
        capture_output=True,
        text=True,
        check=False,
    )
    return _migration_names_from_output(result.stdout)


def _filter_to_merge_changed(names: list[str]) -> list[str]:
    if not _merge_head_present():
        return names
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "MERGE_HEAD", "--", _MIGRATIONS_PREFIX],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return names
    merge_changed = {Path(raw_line.strip()).name for raw_line in result.stdout.splitlines() if raw_line.strip().startswith(_MIGRATIONS_PREFIX) and raw_line.strip().endswith(".py")}
    return [name for name in names if name in merge_changed]


def _changed_names(diff_range: str | None) -> list[str]:
    if diff_range is not None:
        return _diff_range_migration_names(diff_range)
    return _filter_to_merge_changed(_staged_migration_names())


def _read(path: str) -> str:
    try:
        with Path(path).open(encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _down_revision_line_index(lines: list[str]) -> int | None:
    """Return the index of the ``down_revision`` assignment line, if present."""
    for i, line in enumerate(lines):
        if re.match(r"^down_revision\s*[:=]", line):
            return i
    return None


def _slice_parent_block(lines: list[str], start: int) -> str:
    """Join lines from *start* through the first line containing ``)``."""
    block = ""
    for i in range(start, len(lines)):
        block += lines[i] + "\n"
        if ")" in lines[i]:
            break
    return block


def _merge_parent_revisions(content: str) -> set[str]:
    """Collect quoted revision ids from a tuple-form ``down_revision`` block."""
    # Tuple-form down_revision (merge migration): the parent list opens with
    # '(' on the down_revision line. Slice from that line through the closing
    # ')' and collect every quoted revision id inside.
    if not re.search(r"(?m)^down_revision\s*[:=].*\(", content):
        return set()
    lines = content.splitlines()
    start = _down_revision_line_index(lines)
    if start is None:
        return set()
    return set(re.findall(r"\"([^\"]+)\"", _slice_parent_block(lines, start)))


def _versions_files(versions_dir: Path) -> list[str]:
    return sorted(p.name for p in versions_dir.iterdir() if p.name.endswith(".py") and p.name != "__init__.py")


def _collect_merge_parent_revisions(files: list[str], versions_dir: Path | None = None) -> tuple[set[str], dict[str, str]]:
    """Return (merge_parent_revisions, file_revisions)."""
    root = versions_dir if versions_dir is not None else Path(VERSIONS_DIR)
    merge_parent_revisions: set[str] = set()
    file_revisions: dict[str, str] = {}
    for name in files:
        content = _read(str(root / name))
        m = _RE_REVISION.search(content)
        if m:
            file_revisions[name] = m.group(1)
        merge_parent_revisions.update(_merge_parent_revisions(content))
    return merge_parent_revisions, file_revisions


def _print_names(names: list[str]) -> None:
    """Print one indented bullet per migration filename to stderr."""
    for name in names:
        print(f"  - {name}", file=sys.stderr)


def _duplicate_groups(
    by_value: dict[str, list[str]],
    changed: list[str],
    non_exempt: Callable[[list[str]], list[str]],
    kind: str,
) -> list[tuple[str, str, list[str]]]:
    groups: list[tuple[str, str, list[str]]] = []
    for value, raw_names in sorted(by_value.items()):
        names = non_exempt(raw_names)
        if len(names) > 1 and any(name in changed for name in names):
            groups.append((kind, value, names))
    return groups


def _revision_maps(versions_dir: Path, files: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    revisions: dict[str, list[str]] = {}
    down_revisions: dict[str, list[str]] = {}
    for name in files:
        content = _read(str(versions_dir / name))
        revision = _RE_REVISION.search(content)
        if revision:
            revisions.setdefault(revision.group(1), []).append(name)
        down = _RE_DOWN_STRING.search(content)
        if down:
            down_revisions.setdefault(down.group(1), []).append(name)
    return revisions, down_revisions


def _collision_groups(versions_dir: Path, changed: list[str]) -> list[tuple[str, str, list[str]]]:
    """Return (kind, value, names) collisions involving changed migration files.

    Intentional forks whose own revision appears as a parent in a merge
    migration's tuple-form down_revision are exempt from every collision arm.
    """
    files = _versions_files(versions_dir)
    merge_parent_revisions, file_revisions = _collect_merge_parent_revisions(files, versions_dir=versions_dir)

    def non_exempt(names: list[str]) -> list[str]:
        return [name for name in names if not (name in file_revisions and file_revisions[name] in merge_parent_revisions)]

    by_prefix: dict[str, list[str]] = {}
    for name in files:
        prefix = _RE_PREFIX.match(name)
        if prefix:
            by_prefix.setdefault(prefix.group(1), []).append(name)
    revisions, down_revisions = _revision_maps(versions_dir, files)
    return _duplicate_groups(by_prefix, changed, non_exempt, "prefix") + _duplicate_groups(revisions, changed, non_exempt, "revision") + _duplicate_groups(down_revisions, changed, non_exempt, "down_revision")


def collision_problems(versions_dir: Path, changed: list[str]) -> list[tuple[str, str]]:
    """Return (migration filename, problem) for each changed colliding file."""
    problems: list[tuple[str, str]] = []
    for kind, value, names in _collision_groups(versions_dir, changed):
        if kind == "prefix":
            message = f"duplicate migration number {value!r} also used by {', '.join(names)}"
        elif kind == "revision":
            message = f"duplicate revision id {value!r} also declared by {', '.join(names)}"
        else:
            message = f"down_revision {value!r} is already the parent of {', '.join(names)}"
        problems.extend((name, message) for name in names if name in changed)
    return problems


def _print_collision_group(kind: str, value: str, names: list[str]) -> None:
    if kind == "prefix":
        print(f"FAIL: duplicate migration number '{value}' used by:", file=sys.stderr)
        _print_names(names)
        print(
            "  > Renumber the one you're adding to the next free sequential number and fix its down_revision.",
            file=sys.stderr,
        )
    elif kind == "revision":
        print(f"FAIL: duplicate revision id '{value}' declared in:", file=sys.stderr)
        _print_names(names)
    else:
        print(
            f"FAIL: two migrations both declare down_revision '{value}' - this is an unintended branch:",
            file=sys.stderr,
        )
        _print_names(names)
        print(
            "  > The one you're adding needs to be rebased on top of the other (renumber + fix down_revision).",
            file=sys.stderr,
        )


def _check_multiple_heads(repo_root: str) -> None:
    """Check 3: warn (non-fatally) when alembic reports more than one head."""
    backend_dir = str(Path(repo_root, "backend"))
    try:
        result = subprocess.run(
            ["uv", "run", "--frozen", "python", "-m", "alembic", "heads"],
            cwd=backend_dir,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        head_count = sum(1 for line in result.stdout.splitlines() if "(head)" in line or "(effective head)" in line)
        if head_count > 1:
            print(
                f"WARNING: alembic reports {head_count} migration heads (expected 1):",
                file=sys.stderr,
            )
            for line in result.stdout.splitlines():
                print(f"  {line}", file=sys.stderr)
            print(
                "  This is a non-fatal warning - existing multi-head history is tracked separately.",
                file=sys.stderr,
            )
    except Exception as exc:
        print(
            f"check-migration-heads: could not run 'alembic heads' to check for multiple heads (non-fatal): {exc}",
            file=sys.stderr,
        )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Alembic migration number/revision collisions.")
    parser.add_argument(
        "--diff-range",
        default=None,
        help="Optional git diff range (e.g. main...HEAD) for the changed-file set.",
    )
    args = parser.parse_args(argv)

    repo_root = _resolve_repo_root()
    versions_dir = str(Path(repo_root, "backend", "src", "farna", "db", "migrations", "versions"))

    if not Path(versions_dir).is_dir():
        print(f"check-migration-heads: versions dir not found at {versions_dir} - skipping", file=sys.stderr)
        return 0

    files = sorted(p.name for p in Path(versions_dir).iterdir() if p.name.endswith(".py") and p.name != "__init__.py")

    changed_names = _changed_names(args.diff_range)
    if not changed_names:
        if args.diff_range:
            print(
                f"check-migration-heads: no migration files changed in '{args.diff_range}' - OK",
                file=sys.stderr,
            )
            return 0
        if _merge_head_present():
            # A merge commit whose migration tree matches MERGE_HEAD inherits
            # main's migrations unchanged (including any pre-existing numeric
            # prefix pairs on main); nothing in this merge needs renumbering.
            print(
                "check-migration-heads: no migration files differ from MERGE_HEAD - OK",
                file=sys.stderr,
            )
            return 0
        # Nothing staged under versions/ (e.g. running standalone) — fall back to
        # checking every file so the script is still useful ad hoc.
        changed_names = files

    # ---- 1/2. Collisions (intentional forks exempt) ----
    groups = _collision_groups(Path(versions_dir), changed_names)
    if groups:
        for kind, value, names in groups:
            _print_collision_group(kind, value, names)
        print(
            "\ncheck-migration-heads: FAILED - resolve the migration collisions above before committing.",
            file=sys.stderr,
        )
        return 1

    # ---- 3. Non-fatal: multiple alembic heads ----
    _check_multiple_heads(repo_root)

    print("check-migration-heads: OK - no migration number/revision collisions", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
