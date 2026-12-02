#!/usr/bin/env python3
"""Decide which admitted PRs are culpable for a changed-lines coverage failure.

An admitted PR is culpable when an uncovered ``(file, line)`` report entry falls
inside one of the added line ranges of a file that PR changed. The merge train
holds only those PRs (``merge-queue-failed`` plus the exact uncovered locations)
and tells every other admitted PR it is not implicated, so three innocent PRs no
longer lose a cycle to the one that broke the gate (FAR-2949).

The intersection is a pure function, ``find_culprits(uncovered, added_ranges)``,
so it is unit testable without GitHub. Paths are normalised by stripping a
leading ``backend/`` (and ``./``) on BOTH sides, because the coverage artifact
and ``gh api`` may spell the same file either way.

Running it directly reads one JSON payload from stdin::

    {"uncovered": [{"file": "src/farna/x.py", "line": 12, "kind": "line"}],
     "prs": {"123": [{"filename": "backend/src/farna/x.py",
                      "patch": "@@ -1,3 +1,5 @@ ..."}]}}

and prints the decision to stdout::

    {"culprits": {"123": [{"file": ..., "line": 12, "kind": "line"}]},
     "innocent": ["124"], "matched": true}
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping

#: A unified-diff hunk header: ``@@ -a,b +c,d @@`` (either count may be omitted;
#: an omitted count means 1). Only the NEW-file side (``+c,d``) matters here.
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

#: An inclusive ``(start, end)`` added-line range in the new file.
Range = tuple[int, int]


def normalise_path(path: str) -> str:
    """Normalise a repo path so the two spellings of the same file compare equal.

    A leading ``./`` and a leading ``backend/`` are stripped and backslashes are
    turned into forward slashes. A path without ``backend/`` is left otherwise
    intact.
    """
    normalised = path.strip().replace("\\", "/")
    while normalised.startswith("./"):
        normalised = normalised[2:]
    return normalised.removeprefix("backend/")


def _contiguous_ranges(lines: Iterable[int]) -> list[Range]:
    """Collapse ascending added line numbers into inclusive contiguous ranges."""
    ranges: list[Range] = []
    for line in lines:
        if ranges and line == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], line)
        else:
            ranges.append((line, line))
    return ranges


def parse_added_ranges(patch: str) -> list[Range]:
    """Return the exact new-file line ranges a unified diff ``patch`` adds.

    The hunk BODY is walked, not just the header. The header's ``+c`` field gives
    the first new-side line number; each subsequent raw line advances or records
    against it:

    * a line beginning with ``+`` (never the ``+++`` file header) is an added
      line, recorded at the current new-side number;
    * a context line (a leading space) advances the new-side number without
      recording anything;
    * a deletion (``-``) advances nothing on the new side;
    * the ``\\ No newline at end of file`` marker is ignored.

    Returning only truly added lines is what stops an uncovered CONTEXT line
    inside a hunk from implicating the PR that owns the hunk. A hunk that adds
    zero lines (a pure deletion) contributes no range.
    """
    added_lines: list[int] = []
    new_line = 0
    in_hunk = False
    for line in patch.splitlines():
        header = _HUNK.match(line)
        if header is not None:
            new_line = int(header.group(1))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_lines.append(new_line)
            new_line += 1
        elif line.startswith(("-", "\\")):
            continue
        elif line.startswith(" ") or line == "":
            new_line += 1
        else:
            # Anything else (a new file header, etc.) ends this hunk's body.
            in_hunk = False
    return _contiguous_ranges(added_lines)


def added_ranges_from_files(files: Iterable[object]) -> dict[str, list[Range]]:
    """Build ``{normalised file: added ranges}`` from a PR's ``files`` API list.

    Each entry is expected to carry ``filename`` and ``patch``. An entry with no
    patch (a binary or rename-only file) contributes nothing, which is safe: it
    cannot claim an uncovered line either.
    """
    ranges: dict[str, list[Range]] = {}
    for entry in files:
        if not isinstance(entry, dict):
            continue
        filename = entry.get("filename")
        patch = entry.get("patch")
        if not isinstance(filename, str) or not isinstance(patch, str):
            continue
        ranges.setdefault(normalise_path(filename), []).extend(parse_added_ranges(patch))
    return ranges


def _as_ranges(ranges: Iterable[object]) -> list[Range]:
    """Coerce ``[[start, end], ...]`` into validated inclusive ``(start, end)``."""
    coerced: list[Range] = []
    for item in ranges:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            start = int(item[0])  # type: ignore[arg-type]
            end = int(item[1])  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if end >= start:
            coerced.append((start, end))
    return coerced


def _entry_file_line_kind(entry: object) -> tuple[str, int, str] | None:
    """Read ``(file, line, kind)`` from a dict entry or a ``(file, line[, kind])`` pair."""
    if isinstance(entry, dict):
        file = entry.get("file")
        line = entry.get("line")
        kind = entry.get("kind", "line")
    elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
        file = entry[0]
        line = entry[1]
        kind = entry[2] if len(entry) >= 3 else "line"
    else:
        return None
    if not isinstance(file, str):
        return None
    try:
        line_number = int(line)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return file, line_number, str(kind)


def _in_ranges(ranges: Iterable[Range], line: int) -> bool:
    """Whether *line* falls inside any inclusive range."""
    return any(start <= line <= end for start, end in ranges)


def find_culprits(
    uncovered: Iterable[object],
    added_ranges: Mapping[object, Mapping[str, Iterable[object]]],
) -> dict[str, object]:
    """Return which admitted PRs the uncovered locations implicate.

    ``uncovered`` is an iterable of ``{"file", "line", "kind"}`` dicts (or
    ``(file, line[, kind])`` pairs); ``added_ranges`` is a mapping of PR number to
    ``{file: [[start, end], ...]}``. Both sides are path-normalised before the
    intersection. The result carries every culprit with the entries that
    implicated it, the PRs that are not implicated, and whether any match was
    found at all (no match means the caller must fall back to holding the whole
    batch).
    """
    normalised_added: dict[str, dict[str, list[Range]]] = {}
    for pr, files in added_ranges.items():
        per_file: dict[str, list[Range]] = {}
        for file, ranges in files.items():
            per_file.setdefault(normalise_path(file), []).extend(_as_ranges(ranges))
        normalised_added[str(pr)] = per_file

    culprits: dict[str, list[dict[str, object]]] = {}
    for entry in uncovered:
        parsed = _entry_file_line_kind(entry)
        if parsed is None:
            continue
        file, line, kind = parsed
        normalised_file = normalise_path(file)
        for pr, per_file in normalised_added.items():
            if _in_ranges(per_file.get(normalised_file, []), line):
                culprits.setdefault(pr, []).append({"file": file, "line": line, "kind": kind})

    innocent = [pr for pr in normalised_added if pr not in culprits]
    return {"culprits": culprits, "innocent": innocent, "matched": bool(culprits)}


def main() -> int:
    """Read the payload from stdin, print the decision, and exit 0 on success."""
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"merge_train_coverage_culprits: unreadable JSON payload: {exc}", file=sys.stderr)
        return 2
    uncovered = payload.get("uncovered") if isinstance(payload, dict) else None
    prs = payload.get("prs") if isinstance(payload, dict) else None
    if not isinstance(uncovered, list) or not isinstance(prs, dict):
        print("merge_train_coverage_culprits: payload needs an 'uncovered' list and a 'prs' object", file=sys.stderr)
        return 2
    added_ranges: dict[str, dict[str, list[Range]]] = {}
    for pr, files in prs.items():
        if isinstance(files, list):
            added_ranges[str(pr)] = added_ranges_from_files(files)
    print(json.dumps(find_culprits(uncovered, added_ranges)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
