"""Representative excerpt of scripts/run_check_migration_heads.py at PR 4676."""

import re
import subprocess
from pathlib import Path


def _changed_names(diff_range: str | None) -> list[str]:
    if diff_range:
        if not re.match(r"^[A-Za-z0-9._~^/\-]+$", diff_range):
            raise SystemExit(1)
        result = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", diff_range],
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        result = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            capture_output=True,
            text=True,
            check=False,
        )
    prefix = "backend/src/farna/db/migrations/versions/"
    names: list[str] = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if line.startswith(prefix) and line.endswith(".py"):
            names.append(Path(line).name)
    if diff_range is None:
        merge_head = subprocess.run(
            ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if merge_head.returncode == 0:
            vs_merge = subprocess.run(
                ["git", "diff", "--cached", "--name-only", "MERGE_HEAD", "--", prefix],
                capture_output=True,
                text=True,
                check=False,
            )
            if vs_merge.returncode == 0:
                names = [name for name in names if name]
    return names


def _is_merge_commit() -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0
