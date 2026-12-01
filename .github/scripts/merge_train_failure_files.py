#!/usr/bin/env python3
"""Extract the repo-relative file paths named by a failing CI log.

Pure and deliberately small: one function, ``extract_paths(log_text)``, that
turns job output into the set of files it implicates. There is no PR mapping and
no mode here - the merge-train triage decides which admitted PRs touch these
paths, and only then attributes the failure.

Recognised shapes (see the regex table below):

  * ``path:line: error: ...``          (a compiler / type-checker diagnostic)
  * ``path:line:col: ...``             (a linter diagnostic)
  * ``File "path", line N``            (a Python traceback frame)
  * ``path::test_name``                (a pytest node id)
  * ``path:NNN  asserts ...``          (a test-runner assertion line)
  * ``path (N)``                       (a bare "file (count)" summary line)

Every emitted path is normalised: an absolute CI workspace prefix is reduced to
its repo-relative tail and a leading ``backend/`` is stripped. The caller must
strip the same ``backend/`` prefix from PR changed-file names before comparing,
so a path named in the log as ``backend/src/x.py`` matches a PR that changed
``backend/src/x.py`` and one named as ``src/x.py`` matches it too.

Reads stdin when run directly and prints one path per line, so the workflow can
do ``python3 merge_train_failure_files.py < failing.log``.
"""

from __future__ import annotations

import re
import sys

#: A repo file: word-ish path segments ending in a known extension. Keeping the
#: extension list explicit stops a bare word or a timestamp from matching.
_FILE = r"[A-Za-z0-9_./\\-]+\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|vue|yml|yaml|json|toml|md|sql|sh|ps1|cfg|ini|txt|css|scss|html)"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    # path:line: / path:line:col: / path:NNN  asserts ...
    re.compile(rf"(?P<path>{_FILE}):\d+(?=:|\s|$)"),
    # File "path", line N
    re.compile(rf'File "(?P<path>{_FILE})", line \d+'),
    # pytest node id: path::test_name
    re.compile(rf"(?P<path>{_FILE})::"),
    # bare summary line: path (N)
    re.compile(rf"(?P<path>{_FILE})\s+\(\d+\)"),
)

#: An absolute runner workspace path, e.g. ``/home/runner/work/r/r/backend/x.py``.
_WORKSPACE_PREFIX = re.compile(r"^.*?/(?=backend/)")


def _normalise(raw: str) -> str:
    """Return ``raw`` as a repo-relative path with any ``backend/`` stripped."""
    path = raw.strip().strip("`'\"").replace("\\", "/")
    path = _WORKSPACE_PREFIX.sub("", path)
    while path.startswith("./"):
        path = path[2:]
    return path.removeprefix("backend/")


def _plausible(path: str) -> bool:
    """Reject URLs, absolute paths, parent escapes and extension-less tokens."""
    if not path or "://" in path or path.startswith("/"):
        return False
    return ".." not in path.split("/")


def extract_paths(log_text: str) -> set[str]:
    """Return the set of repo-relative paths ``log_text`` names."""
    found: set[str] = set()
    for line in log_text.splitlines():
        for pattern in _PATTERNS:
            for match in pattern.finditer(line):
                path = _normalise(match.group("path"))
                if _plausible(path):
                    found.add(path)
    return found


def main() -> int:
    for path in sorted(extract_paths(sys.stdin.read())):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
