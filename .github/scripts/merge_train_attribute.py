#!/usr/bin/env python3
"""Attribute a failed merge train to the admitted PRs that can be implicated.

Why this exists
===============

The merge train (``.github/workflows/merge-queue.yml``) admits several approved
PRs, composes them onto one train branch and validates that combined tree. When
the combined tree fails to type-check or test - while every PR is green alone -
the failure triage used to label EVERY admitted PR ``merge-queue-failed``, a
one-hour admission cool-down. One bad pair therefore froze the whole batch,
innocent PRs included (FAR-2915: PR #3707 removed
``_require_library_collection_flag`` from ``library.py`` and PR #3704 added calls
to it; each green alone, composed they fail mypy with
``src/farna/api/routes/library.py:3642: error: Name ... is not defined``).

This module turns the failing job logs into a set of repo-relative file paths,
intersects that set with each admitted PR's changed files, and reports the PRs
that can actually be implicated. It is deliberately small, deterministic and
dependency-free: a pure function over (log text, PR -> files mapping).

Three outcomes are distinguished (the ``mode`` field), because "we could not
parse the failure" and "the failure is in code no admitted PR touches" are
different facts with different safe responses:

* ``attributed``   - failure paths were parsed AND at least one admitted PR
  changes a failing path. Only those PRs are implicated.
* ``main-red``     - failure paths were parsed, but NONE belongs to any admitted
  PR: the composed tree failed in code the batch never touched, i.e. ``main``
  itself is red. No admitted PR is at fault, so none may be labelled; the fix
  belongs on ``main``, not in this batch (2026-11-30: main was red, batches
  kept failing, and each failure labelled the whole batch - including the PRs
  that fix main - until the queue deadlocked on its own cool-down labels).
  The rule is file-path based: a composed failure whose log names only files no
  admitted PR changes (for example a shared fixture the batch exercises but does
  not edit) is also ``main-red``. That false negative is the accepted cost of a
  deterministic rule; the loud ``::error::`` and non-zero exit keep it visible
  rather than silent, and a file it does name re-attributes the batch next pass.
* ``unattributed`` - nothing could be parsed, OR the PR evidence is incomplete
  (no PR file map at all, or any admitted PR's file list could not be fetched
  and so is empty). A failure we cannot locate must NOT be assumed to be main's,
  so an incomplete evidence map forces the caller's safe whole-batch fallback
  rather than ``main-red``.

Recognised failure shapes
=========================

* ``path/to/file.py:LINE: error: ...``      (mypy / compiler style)
* ``path/to/file.py:LINE:COL: ...``         (ruff / pytest assertion / compiler)
* ``File "path/to/file.py", line N``        (Python traceback)
* ``path/to/file.py::Test::test_name``      (pytest node id)

Paths are compared in a normalised form: a leading ``./`` is dropped, a leading
``backend/`` is dropped on BOTH sides (the repo's backend tests report
``src/...`` while a PR's file list holds ``backend/src/...``), and a failure path
may be an absolute CI-workspace path as long as it ends with the PR file path.

Usage
=====

    python3 .github/scripts/merge_train_attribute.py \
        --log-file /tmp/train_attr_log.txt \
        --pr-files /tmp/pr_files.json

``--pr-files`` is a JSON object mapping PR number -> list of changed filenames.
The command prints one JSON object on stdout::

    {
      "attributed_prs": [3707],
      "failure_paths": ["src/farna/api/routes/library.py"],
      "shapes": ["file-line-error"],
      "matched": {"3707": ["src/farna/api/routes/library.py"]},
      "file_prs": {"src/farna/api/routes/library.py": [3704, 3707]},
      "attributed": true,
      "mode": "attributed"
    }

``mode`` is exactly one of ``attributed``, ``main-red`` or ``unattributed``,
derived from the parse result first (empty failure-path set -> ``unattributed``)
and then the intersection (no matched PR -> ``main-red``).

Exit codes: 0 = analysed (whether or not anything was attributed), 2 = bad
usage / unreadable input. The workflow treats any non-zero exit as "nothing
attributed" and takes the safe (``unattributed``) whole-batch fallback, so a
broken helper never silently blames - or clears - a PR.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _system_temp_marker() -> str:
    """Posix form of the system temp root, used only to DROP log paths.

    A failure location under the temp dir is never a repo file an admitted PR can
    change, so it is filtered before matching. The root is derived from
    ``tempfile.gettempdir()`` rather than a hard-coded world-writable literal:
    nothing is ever written here, and deriving it keeps the marker honest about
    the actual temp root.
    """
    return tempfile.gettempdir().replace("\\", "/").rstrip("/") + "/"


#: File extensions a failure location may carry. Kept explicit so a URL or a
#: free-text sentence cannot masquerade as a path.
_PATH_EXTENSIONS = "py|pyi|ts|tsx|js|jsx|mjs|cjs|vue|sh|bash|sql|ya?ml|toml|json|jsonc|md|rst|cfg|ini|txt|go|rs|java|kt|kts|rb|php"

#: One path token. Must start with a word character so ``./`` and absolute-path
#: fragments cannot start a match mid-token, and may contain ``/`` and ``-``.
_PATH = rf"[A-Za-z0-9_.][A-Za-z0-9_./\-]*\.(?:{_PATH_EXTENSIONS})"

#: A severity token, case-insensitive, that mypy/ruff/compilers print.
_SEVERITY = r"(?i:error|warning|note|fatal)"

#: Preceding character must not be part of a path/URL/word, so ``https://x`` or
#: a suffix of a longer token never matches. The CI log prefix (``job\tstep\tTS``)
#: is whitespace, which is allowed.
_BOUNDARY = r"(?<![\w:/.\\-])"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # mypy / compiler: file.py:12: error: message
    ("file-line-error", re.compile(rf"{_BOUNDARY}(?P<path>{_PATH}):\d+:\s*{_SEVERITY}\b")),
    # ruff / pytest / compiler: file.py:12:5: message
    ("file-line-col", re.compile(rf"{_BOUNDARY}(?P<path>{_PATH}):\d+:\d+:(?!\d)")),
    # Python traceback: File "/abs/path/file.py", line 12
    ("python-traceback", re.compile(r'File "(?P<path>[^"\n]+)", line \d+')),
    # pytest node id: file.py::Test::test_name (also the FAILED summary line)
    ("pytest-node-id", re.compile(rf"{_BOUNDARY}(?P<path>{_PATH})::[A-Za-z0-9_\[]")),
)

#: Paths under these roots are never a repo file we can attribute to a PR, so
#: they are dropped before matching (they only create noise).
_NON_REPO_MARKERS = (
    "site-packages/",
    "node_modules/",
    "/usr/",
    "/opt/",
    _system_temp_marker(),
    ".venv/",
    "/proc/",
)

#: Hard bound on parsed paths so a pathological log cannot blow up memory/time.
_MAX_PATHS = 200

#: The repository root, used to contain CLI-supplied input reads (S8707).
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _allowed_input_roots() -> tuple[Path, ...]:
    """Roots a CLI-supplied input file may live under.

    Feedback loops pass repo-relative files; CI writes its log/PR-file scratch
    to the system temp dir. Both are fixed, known roots, so containing the read
    to them rejects a ``..`` or absolute escape without breaking legitimate use.
    """
    return (_REPO_ROOT, Path(tempfile.gettempdir()).resolve())


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_input_path(raw: str | Path, label: str) -> Path:
    """Resolve ``raw`` and require it stays inside a permitted input root.

    Fails closed (raises ``ValueError``) on any path that resolves outside the
    repo root and the system temp dir - an absolute escape or a ``..`` traversal.
    The check runs on the fully resolved path, so a symlink pointing outside an
    allowed directory cannot smuggle a read through it.
    """
    resolved = Path(raw).expanduser().resolve()
    roots = _allowed_input_roots()
    if not any(_is_within(root, resolved) for root in roots):
        permitted = ", ".join(str(root) for root in roots)
        raise ValueError(f"{label} {str(raw)!r} resolves outside the permitted roots ({permitted})")
    return resolved


@dataclass(frozen=True)
class Attribution:
    """The result of intersecting failure paths with the admitted PRs' files."""

    attributed_prs: tuple[int, ...] = ()
    failure_paths: tuple[str, ...] = ()
    shapes: tuple[str, ...] = ()
    matched: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    file_prs: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    #: False when the PR evidence cannot rule out a match: an empty PR-file map
    #: (no PRs), or any PR whose changed-file list is empty because its
    #: ``pulls/<n>/files`` fetch failed. In that case "no matched PR" must be
    #: read as "we cannot locate it" (``unattributed``), never as ``main-red``.
    evidence_complete: bool = True

    @property
    def attributed(self) -> bool:
        return bool(self.attributed_prs)

    @property
    def mode(self) -> str:
        """One of ``attributed``, ``main-red`` or ``unattributed``.

        Parse-result emptiness is checked FIRST: an empty failure-path set means
        we could not locate the failure at all (``unattributed``), which must
        never be read as "main is red". Incomplete PR evidence is checked next:
        when we do not hold every admitted PR's file list, an unmatched failure
        path cannot be proven to belong to ``main``, so it is ``unattributed``
        too. Only a parsed, unmatched failure set with COMPLETE evidence is
        ``main-red``.
        """
        if not self.failure_paths:
            return "unattributed"
        if not self.evidence_complete:
            return "unattributed"
        if not self.attributed_prs:
            return "main-red"
        return "attributed"

    def as_dict(self) -> dict[str, Any]:
        return {
            "attributed_prs": list(self.attributed_prs),
            "failure_paths": list(self.failure_paths),
            "shapes": list(self.shapes),
            "matched": {str(pr): list(paths) for pr, paths in self.matched.items()},
            "file_prs": {path: list(prs) for path, prs in self.file_prs.items()},
            "attributed": self.attributed,
            "evidence_complete": self.evidence_complete,
            "mode": self.mode,
        }


def normalise_path(raw: str) -> str:
    """Return the comparison form of a repo path.

    Drops a leading ``./`` and a leading ``backend/`` so the backend test tree's
    ``src/...`` and a PR file list's ``backend/src/...`` compare equal. Slashes
    are normalised so a Windows-style path still matches.
    """
    path = raw.strip().strip('"').replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.removeprefix("backend/")


def extract_failure_paths(log_text: str) -> tuple[list[str], list[str]]:
    """Return ``(paths, shapes)`` found in ``log_text``.

    ``paths`` are the raw matched paths in first-seen order (deduplicated),
    ``shapes`` names every parser shape that produced at least one path.
    """
    paths: list[str] = []
    seen: set[str] = set()
    shapes: list[str] = []
    for line in log_text.splitlines():
        for shape, pattern in _PATTERNS:
            for match in pattern.finditer(line):
                raw = match.group("path")
                if any(marker in raw for marker in _NON_REPO_MARKERS):
                    continue
                if raw in seen:
                    continue
                seen.add(raw)
                paths.append(raw)
                if shape not in shapes:
                    shapes.append(shape)
                if len(paths) >= _MAX_PATHS:
                    return paths, shapes
    return paths, shapes


def _path_implicates(failure_path: str, pr_file: str) -> bool:
    """True when ``failure_path`` and ``pr_file`` name the same file.

    Both sides are normalised, and an absolute CI-workspace failure path matches
    a repo-relative PR file when it ends with ``/<pr_file>``.
    """
    failure = normalise_path(failure_path)
    candidate = normalise_path(pr_file)
    if not failure or not candidate:
        return False
    return failure == candidate or failure.endswith("/" + candidate)


def _as_files(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def attribute_failure(
    log_text: str,
    pr_files: Mapping[int | str, Sequence[str]],
) -> Attribution:
    """Attribute ``log_text``'s failure locations to the PRs that touch them.

    ``pr_files`` maps a PR number to its changed filenames (as ``gh api
    .../pulls/<n>/files`` reports them). A PR is attributed when at least one
    parsed failure path names one of its changed files. An empty PR-file map, or
    any PR with an empty file list (a failed fetch), marks the evidence
    incomplete, so a parsed-but-unmatched failure becomes ``unattributed``
    rather than ``main-red``. This is a pure function: no I/O, no subprocess.
    """
    failure_paths, shapes = extract_failure_paths(log_text)
    files_by_pr: dict[int, list[str]] = {}
    for raw_number, files in pr_files.items():
        try:
            number = int(raw_number)
        except (TypeError, ValueError):
            continue
        files_by_pr[number] = _as_files(files)

    # The evidence is complete only when we hold a non-empty file list for every
    # PR we can see. An empty map means no PR evidence at all, and an empty list
    # is what the triage step writes when `pulls/<n>/files` failed for that PR -
    # neither can prove an unmatched failure path belongs to `main`.
    evidence_complete = bool(files_by_pr) and all(files for files in files_by_pr.values())

    matched: dict[int, tuple[str, ...]] = {}
    file_prs: dict[str, set[int]] = {}
    if failure_paths and files_by_pr:
        for number in sorted(files_by_pr):
            hit_paths = [failure for failure in failure_paths if any(_path_implicates(failure, pr_file) for pr_file in files_by_pr[number])]
            if not hit_paths:
                continue
            matched[number] = tuple(normalise_path(path) for path in hit_paths)
            for normalised in matched[number]:
                file_prs.setdefault(normalised, set()).add(number)

    attributed_prs = tuple(sorted(matched))
    return Attribution(
        attributed_prs=attributed_prs,
        failure_paths=tuple(failure_paths),
        shapes=tuple(shapes),
        matched=matched,
        file_prs={path: tuple(sorted(prs)) for path, prs in file_prs.items() if prs},
        evidence_complete=evidence_complete,
    )


def _load_pr_files(path: Path) -> dict[int | str, Sequence[str]]:
    safe = _safe_input_path(path, "--pr-files")
    data = json.loads(safe.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{safe} must hold a JSON object mapping PR number -> changed files")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Attribute a failed merge train to the PRs that can be implicated.")
    parser.add_argument("--log-file", required=True, help="file holding the failing job log text (use '-' for stdin)")
    parser.add_argument("--pr-files", required=True, help="JSON file mapping PR number to its changed filenames")
    args = parser.parse_args(argv)

    try:
        log_text = sys.stdin.read() if args.log_file == "-" else _safe_input_path(args.log_file, "--log-file").read_text(encoding="utf-8", errors="replace")
        pr_files = _load_pr_files(Path(args.pr_files))
    except (OSError, ValueError) as exc:
        print(f"::error::merge_train_attribute: {exc}", file=sys.stderr)
        return 2

    attribution = attribute_failure(log_text, pr_files)
    print(json.dumps(attribution.as_dict()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
