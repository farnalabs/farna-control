#!/usr/bin/env python3
"""Forbid NEW bracketed Linear ticket ids in production comments/docstrings.

A ticket id baked into a code comment or docstring rots: the ticket closes, the
comment stays, and the next reader cannot tell whether the reference still
explains the code. FAR-3189 began removing the pattern (``(FAR-1472)``,
``(FAR-1385)``, ``(FAR-1517 / FAR-1538 ...)``) by hand; this guard stops it from
re-accumulating.

Mechanism: a shrink-only baseline ratchet. The current set of
``(relative-path, ticket-id)`` occurrences is frozen in
``backend/tests/architecture/ticket_id_comment_baseline.txt``. The checker fails
ONLY when an occurrence appears that is not in the baseline; it never needs to
parse a diff, so it is immune to the fragility of changed-line scanning (rename
detection, whitespace churn, an id split across a wrapped comment). A baseline
entry that no longer exists is a tightening and simply stops matching; the
updater (``--update-baseline``) prunes it.

Scope: ``backend/src`` and ``frontend/src`` production files only. Excluded:
tests, Alembic migrations and ``.github``. Only *comments and docstrings* are
read - a ticket id inside a normal string literal (a user-facing message, a test
name) is not this gate's concern. ADR / architecture-decision references
(``ADR 047``) carry no ``FAR-\\d+`` token and are therefore never flagged; the
match is specifically a bracket immediately followed by a Linear ticket id
(``(FAR-1234)`` or ``[FAR-1234]``), which is the form the sweep removed.

Why a bracket-prefixed match and not a bare ``FAR-\\d+``: the brief scopes the
gate to *bracketed* ticket ids, and matching the bracket keeps the ratchet
honest - a bare mention such as ``see FAR-1234`` in a URL fragment or a code
sample is not the pattern being retired. The exact swept forms all begin with
``(FAR-``.

Usage
-----
    # Checker (the pre-commit hook): fail on any NEW bracketed ticket id.
    python scripts/run_check_ticket_id_comments.py

    # Updater: recompute the baseline from the current tree (prune stale
    # entries, freeze new ones). Review the diff before committing.
    python scripts/run_check_ticket_id_comments.py --update-baseline

Exit 0 clean, 1 a new bracketed ticket id appeared (or the baseline is
unreadable, or a scanned source file cannot be parsed), 2 a usage error.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Roots scanned for production source. Re-pointed by the unit tests.
SCAN_ROOTS: list[Path] = [
    REPO_ROOT / "backend" / "src",
    REPO_ROOT / "frontend" / "src",
]

#: The shrink-only baseline. Re-pointed by the unit tests.
BASELINE_PATH = REPO_ROOT / "backend" / "tests" / "architecture" / "ticket_id_comment_baseline.txt"

#: A bracket immediately followed by a Linear ticket id: ``(FAR-1234)``,
#: ``[FAR-1234]``, and the swept multi-id / annotated forms ``(FAR-1 / FAR-2 ...)``
#: and ``(FAR-3: reason)``. ADR references never contain ``FAR-\\d+``.
TICKET_RE = re.compile(r"[([](FAR-\d+)")

#: Source suffixes whose comments/docstrings are scanned.
PYTHON_SUFFIX = ".py"
JS_SUFFIXES = frozenset({".ts", ".js", ".mjs"})
VUE_SUFFIX = ".vue"
SCAN_SUFFIXES = frozenset({PYTHON_SUFFIX, VUE_SUFFIX}) | JS_SUFFIXES

#: Directory components never scanned (Alembic migrations and colocated tests
#: are out of scope; the brief scopes the gate to production files).
EXCLUDED_DIR_PARTS = frozenset({"migrations", "__pycache__", "__tests__"})

#: Colocated frontend test files (``Foo.spec.ts`` / ``foo.test.ts``) are tests.
TEST_FILE_RE = re.compile(r"\.(spec|test)\.(ts|js|mjs)$")


@dataclass(frozen=True)
class Occurrence:
    """One bracketed ticket id found in a comment/docstring line."""

    relpath: str
    lineno: int
    ticket: str

    @property
    def key(self) -> tuple[str, str]:
        """The baseline identity: a (file, ticket) pair, not the raw line."""
        return (self.relpath, self.ticket)


def _relpath(path: Path) -> str:
    """Repo-relative POSIX path for stable, machine-independent identity."""
    return path.relative_to(REPO_ROOT).as_posix()


def _is_excluded(path: Path) -> bool:
    """True for a path under an excluded directory or a colocated test file."""
    if any(part in EXCLUDED_DIR_PARTS for part in path.parts):
        return True
    return TEST_FILE_RE.search(path.name) is not None


def iter_scan_files() -> list[Path]:
    """Every scannable production source file, sorted for determinism."""
    files: list[Path] = []
    for root in SCAN_ROOTS:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or _is_excluded(path):
                continue
            suffix = path.suffix.lower()
            if suffix in SCAN_SUFFIXES:
                files.append(path)
    return sorted(files)


def _match_tickets(text: str) -> Iterator[str]:
    """Yield each bracketed Linear ticket id in *text*."""
    for match in TICKET_RE.finditer(text):
        yield match.group(1)


class UnparseableSourceError(Exception):
    """A scanned Python source file could not be tokenized or parsed.

    Failing closed here is deliberate. A gate that silently skips a file it
    cannot parse reports a false clean and would miss a NEW ticket id in that
    file - exactly what happened when a 3.12-only-syntax file was scanned by a
    3.11 interpreter and its docstrings (and any new ids in them) vanished. The
    caller collects every such file and fails the run instead of passing.
    """


def _python_comment_texts(text: str, *, source: str) -> Iterator[tuple[int, str]]:
    """Yield ``(lineno, comment_text)`` for each ``#`` comment in Python source.

    ``tokenize`` extracts comments precisely, so a ``#`` inside a string literal
    is never mistaken for a comment and vice versa. A file that cannot be
    tokenized raises :class:`UnparseableSourceError` rather than yielding
    nothing - a silent skip would be a false clean.
    """
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError) as exc:
        raise UnparseableSourceError(f"{source}: cannot tokenize Python source ({exc})") from exc
    for token in tokens:
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def _python_docstring_spans(text: str, *, source: str) -> list[tuple[int, int]]:
    """The ``(start_line, end_line)`` span of every docstring in Python source.

    A docstring is the first statement of a module, class or function and is a
    bare string constant. Regular string literals are deliberately not returned:
    a ticket id in an error message or a query is not a comment. A file that
    cannot be parsed raises :class:`UnparseableSourceError` rather than
    returning an empty span list - a silent skip would be a false clean.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise UnparseableSourceError(f"{source}: cannot parse Python source ({exc})") from exc
    spans: list[tuple[int, int]] = []
    docstring_holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, docstring_holders) or not node.body:
            continue
        first = node.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            spans.append((first.lineno, first.end_lineno or first.lineno))
    return spans


def _python_occurrences(rel: str, text: str) -> Iterator[Occurrence]:
    """Bracketed ticket ids in Python *text* comments and docstrings, keyed by *rel*."""
    for lineno, comment in _python_comment_texts(text, source=rel):
        for ticket in _match_tickets(comment):
            yield Occurrence(rel, lineno, ticket)
    lines = text.splitlines()
    for start, end in _python_docstring_spans(text, source=rel):
        for lineno in range(start, end + 1):
            if 1 <= lineno <= len(lines):
                for ticket in _match_tickets(lines[lineno - 1]):
                    yield Occurrence(rel, lineno, ticket)


def _comment_span(text: str, index: int, *, html_comments: bool) -> tuple[int, int] | None:
    """Return ``(start, stop)`` for a comment beginning at *index*, else ``None``.

    Recognises an HTML ``<!-- ... -->`` comment when *html_comments* is set, and
    JS/TS ``//`` line and ``/* ... */`` block comments. A lone ``/`` (division,
    or a URL inside code) opens no comment and yields ``None``.
    """
    length = len(text)
    if html_comments and text.startswith("<!--", index):
        end = text.find("-->", index + 4)
        return index, (length if end == -1 else end + 3)
    if text[index] != "/" or index + 1 >= length:
        return None
    marker = text[index + 1]
    if marker == "/":
        end = text.find("\n", index)
        return index, (length if end == -1 else end)
    if marker == "*":
        end = text.find("*/", index + 2)
        return index, (length if end == -1 else end + 2)
    return None


def _js_comment_texts(text: str, *, html_comments: bool) -> Iterator[tuple[int, str]]:
    """Yield ``(lineno, comment_text)`` for JS/TS (and optionally HTML) comments.

    A small state machine skips string literals (single, double and template
    quotes, honouring backslash escapes) so a ``//`` inside ``"https://..."`` is
    never read as a line comment. Regex literals are not modelled - a ``/`` that
    is not followed by ``/`` or ``*`` is treated as ordinary code, so a URL regex
    cannot fabricate a comment. When ``html_comments`` is set (``.vue``), HTML
    ``<!-- ... -->`` comments are also captured.
    """
    index = 0
    length = len(text)
    while index < length:
        if text[index] in {'"', "'", "`"}:
            index = _skip_string(text, index)
            continue
        span = _comment_span(text, index, html_comments=html_comments)
        if span is not None:
            start, stop = span
            yield text.count("\n", 0, start) + 1, text[start:stop]
            index = stop
            continue
        index += 1


def _skip_string(text: str, index: int) -> int:
    """Return the index just past the string literal starting at *index*."""
    quote = text[index]
    index += 1
    length = len(text)
    while index < length:
        current = text[index]
        if current == "\\":
            index += 2
            continue
        if current == quote:
            return index + 1
        index += 1
    return length


def _js_occurrences(rel: str, text: str, *, html_comments: bool) -> Iterator[Occurrence]:
    """Bracketed ticket ids in JS/TS (and optionally HTML) *text* comments, keyed by *rel*."""
    for lineno, comment in _js_comment_texts(text, html_comments=html_comments):
        for ticket in _match_tickets(comment):
            yield Occurrence(rel, lineno, ticket)


def occurrences_in_text(text: str, *, relpath: str, suffix: str) -> Iterator[Occurrence]:
    """Yield every bracketed ticket id in *text*'s comments/docstrings.

    Dispatches on *suffix* exactly as :func:`scan_file` does, using *relpath* as
    the identity. Callers that hold a file's text but not a worktree path (e.g.
    ``run_check_ratchet_baseline.py`` reading a ``git show`` blob at the base
    revision) derive membership through the SAME comment-only / docstring-only
    extraction the checker itself uses, so an id that appears only inside a
    normal string literal is never mistaken for a comment occurrence.
    """
    normalized = suffix.lower()
    if normalized == PYTHON_SUFFIX:
        yield from _python_occurrences(relpath, text)
    elif normalized == VUE_SUFFIX:
        yield from _js_occurrences(relpath, text, html_comments=True)
    elif normalized in JS_SUFFIXES:
        yield from _js_occurrences(relpath, text, html_comments=False)


def scan_file(path: Path) -> Iterator[Occurrence]:
    """Yield every bracketed ticket id in *path*'s comments/docstrings."""
    text = path.read_text(encoding="utf-8", errors="replace")
    yield from occurrences_in_text(text, relpath=_relpath(path), suffix=path.suffix)


def collect_occurrences() -> list[Occurrence]:
    """Every bracketed ticket id in the scanned tree, in file/line order.

    A source file that cannot be parsed is collected rather than skipped: a
    silent skip reports a false clean and would miss a new ticket id in it. If
    any file fails, every failure is reported together in one
    :class:`UnparseableSourceError` so the caller can fail the run.
    """
    occurrences: list[Occurrence] = []
    failures: list[str] = []
    for path in iter_scan_files():
        try:
            occurrences.extend(scan_file(path))
        except UnparseableSourceError as exc:
            failures.append(str(exc))
    if failures:
        details = "\n  ".join(failures)
        raise UnparseableSourceError(f"{len(failures)} scanned source file(s) could not be parsed; refusing to report a false clean. Fix the parse error, or run the checker with the interpreter the project targets:\n  {details}")
    return occurrences


def parse_baseline(text: str, *, source: str) -> set[tuple[str, str]]:
    """Parse ``<relpath>\\t<FAR-id>`` lines; blank and ``#`` lines are ignored."""
    entries: set[tuple[str, str]] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        relpath, separator, ticket = line.rpartition("\t")
        if not separator or not relpath or not ticket:
            raise ValueError(f"{source}:{lineno}: malformed entry (expected '<relpath>\\t<FAR-id>'): {raw!r}")
        if not re.fullmatch(r"FAR-\d+", ticket):
            raise ValueError(f"{source}:{lineno}: {ticket!r} is not a Linear ticket id (FAR-<digits>): {raw!r}")
        entries.add((relpath, ticket))
    return entries


def format_baseline(occurrences: list[Occurrence]) -> str:
    """Render the baseline text: header, then one sorted ``<relpath>\\t<id>`` line per pair."""
    pairs = sorted({occ.key for occ in occurrences})
    lines = [
        "# Bracketed ticket-id comment baseline (FAR-3191).",
        "#",
        "# A shrink-only ratchet: this freezes the (file, ticket-id) pairs that",
        "# already carry a bracketed Linear ticket id in a production comment or",
        "# docstring. The checker (scripts/run_check_ticket_id_comments.py) fails",
        "# only when a NEW pair appears. Remove the bracketed id from the comment",
        "# rather than adding an entry here; regenerate with --update-baseline only",
        "# to prune stale entries or to freeze a reviewed, justified exception.",
        "#",
        f"# entries: {len(pairs)}",
    ]
    lines.extend(f"{relpath}\t{ticket}" for relpath, ticket in pairs)
    return "\n".join(lines) + "\n"


def _confined_baseline_path(path: Path) -> Path:
    """Resolve *path* and refuse anything outside the repository root.

    The ``--baseline`` value is an operator-chosen local path, never HTTP or model
    input, but confining it to the repository root keeps a mistyped or malicious
    path from reading or rewriting a file elsewhere on the host.
    """
    resolved = path.resolve()
    if not resolved.is_relative_to(REPO_ROOT.resolve()):
        raise SystemExit(f"ERROR: baseline path {path} resolves outside the repository root {REPO_ROOT}; refusing.")
    return resolved


def _load_baseline(path: Path) -> set[tuple[str, str]]:
    """Read the baseline, or an empty set (with a warning) when it is absent."""
    path = _confined_baseline_path(path)
    if not path.exists():
        print(f"WARNING: baseline {path} not found; treating it as empty. Run --update-baseline.", file=sys.stderr)
        return set()
    try:
        return parse_baseline(path.read_text(encoding="utf-8"), source=str(path))
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc


def _report_new(occurrences: list[Occurrence], baseline: set[tuple[str, str]]) -> int:
    """Print NEW occurrences and return the exit code (0 clean, 1 new ids)."""
    new = [occ for occ in occurrences if occ.key not in baseline]
    distinct_new = {occ.key for occ in new}
    files_scanned = {occ.relpath for occ in occurrences}
    if not new:
        print(
            f"Ticket-id comment lint clean: {len(occurrences)} occurrence(s) in {len(files_scanned)} file(s) across {len(baseline)} baseline entr(ies); no new bracketed ticket ids.",
            file=sys.stderr,
        )
        return 0
    print(
        f"New bracketed Linear ticket id(s) in production comments/docstrings ({len(distinct_new)} new pair(s)):",
        file=sys.stderr,
    )
    for occ in new:
        print(f"  {occ.relpath}:{occ.lineno}: ({occ.ticket})", file=sys.stderr)
    print(
        "\nRemove the bracketed ticket id from the comment/docstring. A ticket id in a comment rots once the ticket closes; state WHY in prose, or cite an ADR. If the reference is a reviewed, permanent exception, freeze it with:\n  python scripts/run_check_ticket_id_comments.py --update-baseline",
        file=sys.stderr,
    )
    return 1


def _write_baseline(occurrences: list[Occurrence], path: Path) -> int:
    """Rewrite the baseline from the current tree; return 0 on success."""
    path = _confined_baseline_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Force LF to match .gitattributes (``* text=auto eol=lf``) and the sibling
    # baselines, so a Windows checkout does not introduce CRLF churn.
    path.write_text(format_baseline(occurrences), encoding="utf-8", newline="\n")
    pairs = {occ.key for occ in occurrences}
    print(
        f"Wrote baseline {path} with {len(pairs)} entr(ies) from {len(occurrences)} occurrence(s).",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point: check the tree against the baseline, or update it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        type=Path,
        default=BASELINE_PATH,
        help="Path to the baseline file (default: the committed baseline).",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Recompute and rewrite the baseline from the current tree.",
    )
    args = parser.parse_args(argv)

    try:
        occurrences = collect_occurrences()
    except UnparseableSourceError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.update_baseline:
        return _write_baseline(occurrences, args.baseline)
    baseline = _load_baseline(args.baseline)
    return _report_new(occurrences, baseline)


if __name__ == "__main__":
    sys.exit(main())
