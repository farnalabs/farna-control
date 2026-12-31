"""Parse changed new-file line ranges from a ``git diff --unified=0``."""

from __future__ import annotations

import re

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$")


def diff_line_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        match = _DIFF_FILE_RE.match(line)
        if match:
            current = match.group(1)
            ranges.setdefault(current, [])
            continue
        if line.startswith("+++ /dev/null"):
            current = None
            continue
        hunk = _HUNK_RE.match(line)
        if hunk is None or current is None:
            continue
        start = int(hunk.group(1))
        count = int(hunk.group(2) or 1)
        if count == 0:
            ranges[current].append((start, start))
            ranges[current].append((start + 1, start + 1))
        else:
            ranges[current].append((start, start + count - 1))
    return {path: spans for path, spans in ranges.items() if spans}
