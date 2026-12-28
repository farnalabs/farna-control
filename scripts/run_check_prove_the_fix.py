#!/usr/bin/env python3
"""Require a proving test for a PR that changes product code (FAR-2701).

A PR that touches ``backend/src/**`` or ``frontend/src/**`` must name at least
one test that proves the change, in its body::

    Proves: backend/tests/unit/api/test_health.py::test_liveness_ok
    Proves: frontend/src/__tests__/Badge.spec.ts::defaults to the neutral variant

The check is deterministic and uses no model: it reads the PR body and the
changed-file list, then verifies each named reference resolves to a test that
EXISTS, that this PR actually changes the module holding it, and that the test is
not skipped or expected to fail. That closes the "green PR proves nothing" gap -
a reviewer could previously only infer proof from the diff, and an unchanged or
skipped test proves nothing about the change.

Why a marker rather than a diff heuristic? Mapping "this line of src changed" to
"this test exercises it" is a judgement call no deterministic tool can make
honestly. Asking the author to name the test is one line of prose, and it is
checkable: the test must exist, must be touched by the same PR, and (by review
convention) must fail without the change. ``docs/product-map/README.md``
documents the convention.

A COMMENT-only edit to product source is the one case no test can prove: comments
never enter the AST, so nothing a test asserts can fail without them, and naming a
test would be a false claim. A docstring edit is NOT exempt - a docstring is an
AST node and is runtime-observable (``__doc__``, doctests, FastAPI endpoint
descriptions), so a test can assert on it. Rather than demand a test for a
comment-only diff, the gate compares each changed Python file's executable
structure at the diff's base and head via the AST (comments ignored, docstrings
compared). Frontend JavaScript/TypeScript and Vue files use syntax-aware lexical
scanners that remove comments only outside strings, regex literals (tracking the
previous token to tell a regex from a division slash), template literals
(including nested ``${...}`` expressions), Vue attribute values and the raw text
of RCDATA elements (``<textarea>``, ``<title>``) and ``<style>`` blocks. An
ambiguous slash or unterminated literal fails the whole file closed, as does an
unterminated RCDATA or ``<style>`` closing tag. ``.jsx``/``.tsx`` stay
fail-closed because the JavaScript lexer is not JSX-aware. Unsupported file types
(including HTML and CSS) fail closed and stay executable: a comment marker there
can occur inside a string, an attribute value, or a template literal, where a
text-level strip would swallow a real change confined to that literal. When
nothing executable changed the gate passes with an explicit
``no executable change ... not gated`` message; any genuine executable change
keeps the marker requirement exactly as before. The base side
is read at the diff's MERGE-BASE (``git merge-base <base_ref> HEAD``) - the same commit
``git diff <base_ref>...HEAD`` compares against - through the shared ratchet
reader, which rejects an option-like ref before it reaches git; ``--base-ref``
overrides the workflow's ``BASE_SHA``.

Fenced code blocks and HTML comments are stripped before the ``Proves:`` lines
are read, so *documenting* the convention inside a PR body (the README example is
itself a fenced block) can never satisfy it.

A frontend title declared with a template literal (``test(`authenticated ${path}
has ...`)``) - or with an ``each``/``for`` printf (``%s``) or ``$var`` placeholder
- is captured exactly as declared and matched exactly as declared, placeholders
and all. A ref must therefore be written VERBATIM. That is a governance gate, not
a naming inconvenience: the named test must EXIST, and a substituted title is a
string no test declares. When a ref matches nothing the failure quotes the nearest
declared titles to copy, so the first round trip tells the author the exact text
to paste.

Usage
-----
    # CI (the changed-file list and the PR body are handed in by the workflow)
    python scripts/run_check_prove_the_fix.py \\
        --pr-body /tmp/pr-body.md --changed-files /tmp/changed-files.txt

    # Locally, against a branch
    git diff --name-only origin/main...HEAD > /tmp/changed.txt
    echo "Proves: backend/tests/unit/api/test_health.py::test_liveness_ok" > /tmp/body.md
    python scripts/run_check_prove_the_fix.py --pr-body /tmp/body.md --changed-files /tmp/changed.txt

Exit 0 when the rule is satisfied (or when the diff needs no marker), 1 when it
is violated, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import os
import re
import string
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import ModuleType

#: A change to these trees changes product behaviour and needs a proving test.
PRODUCT_PREFIXES = (
    "backend/src/",
    "frontend/src/",
)

#: The only roots a proving test may live in. Anything else (a src module, a doc,
#: a path outside the repo) is rejected even if it happens to exist.
BACKEND_TEST_ROOT = "backend/tests/"
FRONTEND_TEST_ROOTS = ("frontend/src/", "frontend/tests/")

#: The marker line. Tolerates a markdown bullet and surrounding backticks; the
#: remainder is captured whole so a malformed marker (several refs, prose) is
#: reported as malformed rather than as absent, and it is stripped by the caller.
#: Dropping the trailing ``\s*`` removes two adjacent quantifiers over overlapping
#: characters, which made a long marker line backtrack super-linearly
#: (SonarCloud python:S8786).
_MARKER_RE = re.compile(r"^\s*(?:[-*+]\s+)?proves:(?P<rest>.*)$", re.IGNORECASE)

#: ``<test module>::[<Class>::]<test name>`` - a pytest node id under backend/tests.
_NODE_RE = re.compile(r"^(?P<file>backend/tests/[A-Za-z0-9_./-]+\.py)::(?:(?P<owner>\w+)::)?(?P<name>test_\w+)$")

#: ``frontend/(src|tests)/.../*.spec.ts::<test title>`` - a Vitest or Playwright node.
_SPEC_RE = re.compile(r"^(?P<file>frontend/(?:src|tests)/[A-Za-z0-9_./-]+\.spec\.ts)::(?P<name>[^,]+)$")

#: A JS/TS test-call head (``it`` / ``test``). The modifier chain and the title
#: string that follow it are consumed by :func:`_scan_spec_call` in Python: the
#: one-pattern version needed a nested-parenthesis argument matcher (for
#: ``it.each(Object.entries(X))(...)``), which pushed the pattern past
#: SonarCloud's regex-complexity limit (python:S5843). Restricting the pattern to
#: the head keeps it linear and trivially readable.
_TS_TEST_CALL_RE = re.compile(r"\b(?:it|test)")

#: The characters a modifier name may start with / continue with (``.skip``,
#: ``.each``); the first character must be ASCII, the rest is word-ish, exactly
#: as the previous pattern's ``[A-Za-z_$][\w$]*`` allowed.
_TS_MODIFIER_FIRST = frozenset(string.ascii_letters + "_$")
_TS_MODIFIER_PUNCT = frozenset("_$")
_TS_QUOTES = frozenset("'\"`")

#: A ``describe`` block that is disabled as a whole. Vitest/Playwright skip every
#: test inside it, so a test call inside one proves nothing even though the call
#: itself carries no ``.skip`` modifier.
_DESCRIBE_SKIP_RE = re.compile(r"\bdescribe\s*\.\s*(?:skip|skipIf)\s*\(")

#: A test-call modifier that tells Vitest/Playwright not to run the test. The
#: prove-the-fix gate and the product-map binding resolver share this so neither
#: can treat a skipped/fixme/todo test as proof.
_SPEC_SKIP_MODIFIER_RE = re.compile(r"\.(?:skip|fixme|todo)\b")

#: Fenced markdown code blocks and HTML comments: documenting the convention
#: must not satisfy it.
_FENCE_RE = re.compile(r"(?P<fence>```|~~~).*?(?P=fence)", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

#: Decorators and body openers that mean "this test does not run (or is expected
#: to fail)", so it cannot prove anything. Covers the pytest spelling AND the
#: ``unittest`` spelling (``@unittest.skip`` / ``skipIf`` / ``skipUnless`` /
#: ``expectedFailure``), which the class-based suites use and which the
#: pytest-only pattern silently missed. ``expectedFailure`` passes whether or not
#: the fix exists, so it is exactly as vacuous as ``xfail``.
_SKIP_MARKER_RE = re.compile(r"^(?:pytest\.mark\.(?:skip|skipif|xfail)|unittest\.skip(?:If|Unless)?|unittest\.expectedFailure)\b")
_PYTEST_SKIP = "pytest.skip"
_SKIP_BODY_CALLS = frozenset({_PYTEST_SKIP, "pytest.xfail"})

#: Calls made at module scope that skip collection of the whole module, so every
#: test in it is vacuous however clean its own decorators and body are.
_MODULE_SKIP_CALLS = frozenset({_PYTEST_SKIP, "pytest.importorskip"})


#: Allow-list for a caller-supplied input path.  The value is derived through
#: ``fullmatch(...).group(0)`` and then resolved, so the taint analyser sees a
#: string bounded to safe path characters before it reaches the filesystem
#: (pythonsecurity:S8707).
_PATH_CHARS_RE = re.compile(r"[A-Za-z0-9._/\\:-]+", re.ASCII)

#: A Windows absolute path (drive-letter, or a leading UNC ``\\\\server``). On a
#: POSIX host ``Path`` does not treat it as absolute - the whole string is one
#: relative filename component - so ``resolve()`` would land it inside the
#: checkout and slip past the root-confined check. Detected explicitly instead.
_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def _allowed_read_roots(repo_root: Path) -> tuple[Path, ...]:
    """The only roots the gate may read its two inputs from.

    The workflow writes the PR body and the changed-file list into the system
    temp directory (``/tmp`` in CI) and runs the gate from the checkout, so those
    two roots are the whole legitimate surface.
    """
    return (Path(tempfile.gettempdir()).resolve(), repo_root.resolve())


def _sanitize_read_path(value: str, name: str, repo_root: Path) -> Path:
    """Bound a CLI-supplied input path and confine it to an allowed root.

    Rejects disallowed characters, a leading ``-``, and any ``.``/``..`` segment,
    then resolves the path and requires it to sit under the repo or the temp
    directory before it is opened (pythonsecurity:S8707).
    """
    matched = _PATH_CHARS_RE.fullmatch(value)
    if matched is None:
        raise ValueError(f"invalid {name}: {value!r} is not a plain file path")
    safe = matched.group(0)
    if safe.startswith("-") or any(part in {".", ".."} for part in re.split(r"[\\/]", safe)):
        raise ValueError(f"invalid {name}: {value!r} contains a traversal segment or a leading '-'")
    candidate = Path(safe)
    if _WINDOWS_ABSOLUTE_RE.match(safe) and not candidate.is_absolute():
        # A Windows drive/UNC absolute path cannot name a file under a POSIX
        # root: ``Path`` treats the whole string as one relative component, so
        # ``resolve()`` would land it inside the checkout and pass the check
        # below. Refuse it rather than accept it by accident (S8707).
        raise ValueError(f"invalid {name}: {value!r} resolves outside the repository and the temp directory")
    resolved = candidate.resolve()
    if not any(resolved.is_relative_to(root) for root in _allowed_read_roots(repo_root)):
        raise ValueError(f"invalid {name}: {value!r} resolves outside the repository and the temp directory")
    return resolved


def _read_text(path: Path, name: str, repo_root: Path) -> str:
    """Read an input file after confining its path (see :func:`_sanitize_read_path`)."""
    return _sanitize_read_path(str(path), name, repo_root).read_text(encoding="utf-8")


def _read_lines(path: Path, repo_root: Path) -> list[str]:
    try:
        text = _read_text(path, "changed-files", repo_root)
    except OSError as exc:
        raise SystemExit(f"prove-the-fix: cannot read {path}: {exc}") from exc
    return [line.strip() for line in text.splitlines() if line.strip()]


def strip_documentation(pr_body: str) -> str:
    """Blank out fenced code blocks and HTML comments before reading markers."""
    without_fences = _FENCE_RE.sub("\n", pr_body)
    return _HTML_COMMENT_RE.sub("\n", without_fences)


def product_changes(changed_files: list[str]) -> list[str]:
    """The changed files that live under a product-code prefix."""
    return sorted(path for path in _normalised(changed_files) if path.startswith(PRODUCT_PREFIXES))


def _normalised(changed_files: list[str]) -> list[str]:
    return [path.replace("\\", "/") for path in changed_files]


#: Upper bound on the ``git merge-base`` call, so a wedged git cannot hang CI.
_GIT_TIMEOUT_SECONDS = 60


def _python_signature(source: str) -> str | None:
    """The AST dump of *source*, or ``None`` if it will not parse.

    Comments never enter the AST, so a comment-only edit leaves the dump
    unchanged. A docstring IS an AST node, so a docstring edit changes the dump
    and stays an executable change - a docstring is runtime-observable (``__doc__``,
    doctests, FastAPI endpoint descriptions), so it cannot be exempted.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    return ast.dump(tree, include_attributes=False)


_QUOTE_CHARS = "'\"`"
_SCRIPT_OPEN = "<script"
#: Characters that end a ``<script`` / ``</script`` tag name. A hyphen or
#: identifier character makes it a different tag (``<script-editor>``).
_SCRIPT_TAG_BOUNDARY = " \t\r\n\f/>"
#: HTML/Vue elements whose contents are verbatim text rather than markup:
#: RCDATA (``<textarea>``, ``<title>``) holds literal rendered text and
#: ``<style>`` holds raw CSS, so comment and script markup inside them is not
#: stripped.
_VERBATIM_TAG_NAMES = ("textarea", "title", "style")


def _script_tag_boundary(source: str, index: int) -> bool:
    """True when *index* ends a ``<script`` / ``<tag`` name, not ``<script-editor>``."""
    return index >= len(source) or source[index] in _SCRIPT_TAG_BOUNDARY


def _is_tag_open_at(source: str, index: int, tag: str) -> bool:
    """True when a ``<tag`` opening tag starts at *index* with a name boundary."""
    opening = "<" + tag
    if source[index : index + len(opening)].lower() != opening:
        return False
    return _script_tag_boundary(source, index + len(opening))


def _is_script_open_at(source: str, index: int) -> bool:
    """True when a ``<script`` opening tag starts at *index* with a name boundary."""
    return _is_tag_open_at(source, index, "script")


def _verbatim_open_at(source: str, index: int) -> str | None:
    """The verbatim-content element name opening at *index*, or ``None``.

    ``<textarea>`` and ``<title>`` are HTML/Vue RCDATA elements whose contents
    are literal rendered text, and ``<style>`` holds raw CSS; comment markers and
    ``<script>`` inside any of them are text rather than comments or script.
    """
    for tag in _VERBATIM_TAG_NAMES:
        if _is_tag_open_at(source, index, tag):
            return tag
    return None


def _find_tag_end(source: str, start: int) -> int | None:
    """Return the index of the ``>`` ending a tag, honouring quoted values.

    Scans from *start* (just past the tag name) so a ``>`` inside a quoted
    attribute value does not end the tag early. Returns ``None`` when the tag
    has no closing ``>`` or ends with an unterminated quote, so the caller fails
    closed instead of guessing where the markup ends.
    """
    index = start
    quote: str | None = None
    while index < len(source):
        char = source[index]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == ">":
            return index
        index += 1
    return None


def _find_tag_close(source: str, start: int, tag: str) -> tuple[int, int] | None:
    """Locate the closing ``</<tag> ...>`` tag at/after *start*.

    Returns ``(tag_start, index_after_gt)`` or ``None`` when no complete closing
    tag follows. The tag-name boundary keeps ``</script-editor>`` from closing a
    script block or ``</title-card>`` a title, and the tag end honours quoted
    attribute values.
    """
    cursor = start
    while True:
        found = source.find("<", cursor)
        if found == -1:
            return None
        if _is_tag_close_at(source, found, tag):
            after_name = found + len(tag) + 2
            close_angle = _find_tag_end(source, after_name)
            if close_angle is None:
                return None
            return found, close_angle + 1
        cursor = found + 1


def _is_tag_close_at(source: str, index: int, tag: str) -> bool:
    """True when a ``</<tag>`` closing tag starts at *index* with a name boundary.

    Compares a slice of the ORIGINAL string so characters whose lowercase expands
    (such as ``İ``) cannot skew the index against the rest of the source.
    """
    closing = "</" + tag
    if source[index : index + len(closing)].lower() != closing:
        return False
    return _script_tag_boundary(source, index + len(closing))


#: Keywords after which a ``/`` begins a regex literal rather than division.
#: ``break``/``continue``/``debugger`` are ASI-restricted statements, so a slash
#: on the next line starts a new statement and can be a regex.
_JS_REGEX_PREFIX_KEYWORDS = frozenset(
    {
        "return",
        "throw",
        "case",
        "delete",
        "void",
        "typeof",
        "new",
        "in",
        "of",
        "instanceof",
        "yield",
        "await",
        "else",
        "do",
        "break",
        "continue",
        "debugger",
        "export",
        "default",
        "extends",
    }
)

#: Keywords whose following parenthesised condition can be followed by a regex
#: statement (``if (x) /re/.test(s)``).
_JS_CONTROL_KEYWORDS = frozenset({"if", "while", "for", "with", "switch", "catch"})

#: Operator and opening punctuation after which an expression (and so a regex
#: literal) may start.
_JS_REGEX_PREFIX_CHARS = frozenset("=([{,;:?+-*%!~&|^<>")

#: JavaScript line terminators, after which ASI may end a statement.
_JS_LINE_TERMINATORS = "\n\r\u2028\u2029"


def _copy_quoted(source: str, index: int, output: list[str]) -> int:
    """Copy a quoted string starting at *index* and return the next index."""
    quote = source[index]
    output.append(quote)
    index += 1
    while index < len(source):
        next_index, next_quote = _consume_quoted(source, index, quote)
        output.append(source[index:next_index])
        index = next_index
        if next_quote is None:
            break
    return index


def _comment_end(source: str, index: int) -> int | None:
    """Index just past a ``//`` or ``/* */`` comment at *index*, else ``None``.

    Line comments end at the earliest JavaScript line terminator - ``\\r``,
    ``\\n``, U+2028 or U+2029 - not only ``\\n``. A CR-only file or a Unicode
    line separator must not let a ``//`` comment swallow the rest of the file.
    """
    if source.startswith("//", index):
        end = len(source)
        for terminator in _JS_LINE_TERMINATORS:
            position = source.find(terminator, index)
            if position != -1 and position < end:
                end = position
        return end
    if source.startswith("/*", index):
        end = source.find("*/", index + 2)
        return len(source) if end == -1 else end + 2
    return None


def _regex_end(source: str, index: int) -> int | None:
    """Index just past a JavaScript regex literal at *index*, else ``None``.

    A regex literal ends at the first ``/`` outside a character class, honouring
    backslash escapes. Returns ``None`` when no closing ``/`` appears on the same
    line, so the caller treats the slash as ordinary punctuation (division)
    rather than swallowing code - leaving a comment in the output is fail-closed.
    The caller decides whether a slash can open a regex at all from the previous
    significant token.
    """
    cursor = index + 1
    in_class = False
    while cursor < len(source):
        char = source[cursor]
        if char in _JS_LINE_TERMINATORS:
            return None
        if char == "\\":
            cursor += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            return cursor + 1
        cursor += 1
    return None


def _is_js_word_char(char: str) -> bool:
    """True when *char* continues a JavaScript identifier or number token."""
    return char.isalnum() or char in "_$"


def _scan_template(source: str, index: int, output: list[str]) -> int | None:
    """Copy a template literal (including nested ``${...}``) into *output*.

    Template text is preserved verbatim, so URLs containing ``//`` or ``/*``
    stay executable data. Nested template literals inside ``${...}`` are handled
    recursively; ``None`` means an unterminated or ambiguous literal, so the
    caller fails closed.
    """
    output.append("`")
    index += 1
    while index < len(source):
        char = source[index]
        if char == "\\":
            output.append(source[index : index + 2])
            index += 2
            continue
        if char == "`":
            output.append("`")
            return index + 1
        if char == "$" and source.startswith("${", index):
            output.append("${")
            index = _scan_javascript(source, index + 2, output, stop_at_brace=True)
            if index is None:
                return None
            continue
        output.append(char)
        index += 1
    return None


_SCAN_CONTINUE = 0
_SCAN_FAILED = 1
_SCAN_FINISHED = 2


class _JavaScriptScanner:
    """Lexical scanner that strips JavaScript comments into *output*.

    Tracks the previous significant token so a regex literal is not confused
    with division (``a / /[//]old/``), consumes template literals with nested
    expressions whole, and fails closed when a slash is genuinely ambiguous or a
    literal is unterminated. ``stop_at_brace`` ends at the ``}`` that closes a
    template ``${...}``.
    """

    def __init__(
        self,
        source: str,
        output: list[str],
        *,
        stop_at_brace: bool,
        stop_at_mustache_close: bool = False,
    ) -> None:
        self.source = source
        self.output = output
        self.stop_at_brace = stop_at_brace
        self.stop_at_mustache_close = stop_at_mustache_close
        self.index = 0
        self.state: bool | None = True
        self.paren_stack: list[bool] = []
        self.pending_control = False
        self.brace_depth = 1 if stop_at_brace else 0

    def scan(self, index: int) -> int | None:
        """Scan from *index*, returning the next index or ``None`` to fail closed."""
        self.index = index
        while self.index < len(self.source):
            status = self._consume(self.source[self.index])
            if status == _SCAN_FAILED:
                return None
            if status == _SCAN_FINISHED:
                return self.index
        if self.stop_at_brace or self.stop_at_mustache_close:
            return None
        return self.index

    def _consume(self, char: str) -> int:
        if self.stop_at_mustache_close and self.brace_depth == 0 and self.source.startswith("}}", self.index):
            self.output.append("}}")
            self.index += 2
            return _SCAN_FINISHED
        if char.isspace():
            self.output.append(char)
            if char in _JS_LINE_TERMINATORS:
                self._fail_closed_after_line_break()
            self.index += 1
            return _SCAN_CONTINUE
        comment_end = _comment_end(self.source, self.index)
        if comment_end is not None:
            comment = self.source[self.index : comment_end]
            self.output.append(" " + "\n" * comment.count("\n"))
            if any(terminator in comment for terminator in _JS_LINE_TERMINATORS):
                self._fail_closed_after_line_break()
            self.index = comment_end
            return _SCAN_CONTINUE
        return self._consume_token(char)

    def _fail_closed_after_line_break(self) -> None:
        """Make a slash after a line break ambiguous instead of assuming division.

        Automatic semicolon insertion can end a statement at a line break (for
        example after ``var x``, ``import x from 'y'`` or ``break outer``), so a
        slash on the next line may start a regex statement rather than continue
        division. A value-ending token cannot tell the two apart, so leave the
        state ambiguous and fail closed if a slash appears.
        """
        if self.state is False:
            self.state = None

    def _consume_token(self, char: str) -> int:
        if char in "'\"":
            self.index = _copy_quoted(self.source, self.index, self.output)
            self.state = False
            self.pending_control = False
            return _SCAN_CONTINUE
        if char == "`":
            next_index = _scan_template(self.source, self.index, self.output)
            if next_index is None:
                return _SCAN_FAILED
            self.index = next_index
            self.state = False
            self.pending_control = False
            return _SCAN_CONTINUE
        if char == "/":
            return self._consume_slash()
        if self.source.startswith(("++", "--"), self.index):
            self.output.append(self.source[self.index : self.index + 2])
            self.index += 2
            self.state = self.state is not False
            self.pending_control = False
            return _SCAN_CONTINUE
        if self.source.startswith("...", self.index):
            self.output.append("...")
            self.index += 3
            self.state = True
            self.pending_control = False
            return _SCAN_CONTINUE
        if _is_js_word_char(char):
            self._consume_word()
            return _SCAN_CONTINUE
        return self._consume_punctuation(char)

    def _consume_slash(self) -> int:
        if self.state is None:
            return _SCAN_FAILED
        regex_end = _regex_end(self.source, self.index) if self.state is not False else None
        if self.state is False or regex_end is None:
            self.output.append("/")
            self.index += 1
            self.state = True
        else:
            self.output.append(self.source[self.index : regex_end])
            self.index = regex_end
            self.state = False
        self.pending_control = False
        return _SCAN_CONTINUE

    def _consume_word(self) -> None:
        end = self.index + 1
        while end < len(self.source) and _is_js_word_char(self.source[end]):
            end += 1
        word = self.source[self.index : end]
        self.output.append(word)
        self.index = end
        is_control = word in _JS_CONTROL_KEYWORDS
        # ``for await (...)`` keeps the control-header context across ``await``
        # so the slash after the head is still read as a regex literal.
        self.pending_control = is_control or (word == "await" and self.pending_control)
        self.state = is_control or word in _JS_REGEX_PREFIX_KEYWORDS

    def _consume_punctuation(self, char: str) -> int:
        if char == "(":
            self.output.append(char)
            self.paren_stack.append(self.pending_control)
            self.pending_control = False
            self.state = True
            self.index += 1
            return _SCAN_CONTINUE
        if char == ")":
            self.output.append(char)
            self.state = self.paren_stack.pop() if self.paren_stack else False
            self.pending_control = False
            self.index += 1
            return _SCAN_CONTINUE
        if char == "}":
            return self._consume_close_brace(char)
        if char == "{":
            self.output.append(char)
            self.brace_depth += 1
            self.pending_control = False
            self.state = True
            self.index += 1
            return _SCAN_CONTINUE
        if char in _JS_REGEX_PREFIX_CHARS:
            self.output.append(char)
            self.pending_control = False
            self.state = True
            self.index += 1
            return _SCAN_CONTINUE
        self.output.append(char)
        self.pending_control = False
        self.state = False
        self.index += 1
        return _SCAN_CONTINUE

    def _consume_close_brace(self, char: str) -> int:
        self.output.append(char)
        self.pending_control = False
        self.index += 1
        if self.stop_at_brace:
            self.brace_depth -= 1
            if self.brace_depth == 0:
                return _SCAN_FINISHED
        elif self.brace_depth > 0:
            self.brace_depth -= 1
        self.state = None
        return _SCAN_CONTINUE


def _scan_javascript(
    source: str,
    index: int,
    output: list[str],
    *,
    stop_at_brace: bool,
    stop_at_mustache_close: bool = False,
) -> int | None:
    """Strip comments from JavaScript into *output*, returning the next index.

    Tracks the previous significant token so a regex literal is not confused
    with division (``a / /[//]old/``), consumes template literals with nested
    expressions whole, and returns ``None`` when a slash is genuinely ambiguous
    or a literal is unterminated - failing the file closed rather than guessing.
    ``stop_at_brace`` ends at the ``}`` that closes a template ``${...}``;
    ``stop_at_mustache_close`` ends at a top-level ``}}`` closing a Vue
    interpolation.
    """
    scanner = _JavaScriptScanner(
        source,
        output,
        stop_at_brace=stop_at_brace,
        stop_at_mustache_close=stop_at_mustache_close,
    )
    return scanner.scan(index)


def _consume_vue_mustache(source: str, index: int, output: list[str]) -> int | None:
    """Lex a ``{{ ... }}`` Vue interpolation as JavaScript, returning the next index.

    The expression is scanned with the JavaScript lexer so nested template
    literals keep their contents and regex literals containing ``<!--`` do not
    start an HTML comment. An unterminated interpolation returns ``None`` so the
    caller fails closed rather than guessing where it ends.
    """
    output.append("{{")
    end = _scan_javascript(
        source,
        index + 2,
        output,
        stop_at_brace=False,
        stop_at_mustache_close=True,
    )
    if end is None:
        return None
    return end


def _strip_javascript_comments(source: str) -> str | None:
    """Remove JavaScript comments without treating markers in literals as comments.

    This is a lexical scan rather than a text replacement. Strings, regex
    literals (with the previous token deciding regex vs division) and template
    literals (including nested ``${...}`` expressions) are consumed whole so
    comment markers inside them stay executable data. When a slash is ambiguous
    or a literal is unterminated the scanner returns ``None``, so the caller
    fails the file closed and still requires a proving marker.
    """
    output: list[str] = []
    end = _scan_javascript(source, 0, output, stop_at_brace=False)
    if end is None:
        return None
    return "".join(output)


def _consume_script_block(source: str, index: int, output: list[str]) -> int | None:
    """Strip JavaScript until the closing script tag and return the next index."""
    close = _find_tag_close(source, index, "script")
    close_start = len(source) if close is None else close[0]
    script = source[index:close_start]
    stripped = _strip_javascript_comments(script)
    if stripped is None:
        return None
    output.append(stripped)
    if close is None:
        return len(source)
    _, close_end = close
    output.append(source[close_start:close_end])
    return close_end


def _skip_html_comment(source: str, index: int) -> int:
    """Drop an HTML ``<!-- ... -->`` comment and return the next index."""
    end = source.find("-->", index + 4)
    return len(source) if end == -1 else end + 3


def _consume_verbatim_element(source: str, index: int, tag: str, output: list[str]) -> int | None:
    """Copy a verbatim-content element (RCDATA or style) and return the next index.

    The opening tag end is located quote-aware, then the matching closing tag
    (case-insensitive, with a tag-name boundary). The contents are rendered text
    or raw CSS, so ``<!-- -->`` and ``<script>`` inside them stay literal data. An
    unterminated opening or closing tag returns ``None`` so the caller fails
    closed.
    """
    open_end = _find_tag_end(source, index + len(tag) + 1)
    if open_end is None:
        return None
    close = _find_tag_close(source, open_end + 1, tag)
    if close is None:
        return None
    output.append(source[index : close[1]])
    return close[1]


def _skip_tag_whitespace(source: str, cursor: int, end: int) -> int:
    """Advance *cursor* past tag whitespace, bounded by *end*."""
    while cursor < end and source[cursor].isspace():
        cursor += 1
    return cursor


def _skip_tag_value(source: str, cursor: int, end: int) -> int:
    """Advance past a quoted or unquoted attribute value, bounded by *end*."""
    if cursor >= end:
        return cursor
    if source[cursor] in "'\"":
        quote = source[cursor]
        cursor += 1
        while cursor < end and source[cursor] != quote:
            cursor += 1
        if cursor < end:
            cursor += 1
        return cursor
    while cursor < end and not source[cursor].isspace():
        cursor += 1
    return cursor


def _skip_tag_attribute(source: str, cursor: int, end: int) -> int:
    """Advance past one tag attribute (name plus optional value)."""
    while cursor < end and not source[cursor].isspace() and source[cursor] not in "=/":
        cursor += 1
    cursor = _skip_tag_whitespace(source, cursor, end)
    if cursor < end and source[cursor] == "=":
        cursor = _skip_tag_whitespace(source, cursor + 1, end)
        return _skip_tag_value(source, cursor, end)
    return cursor


def _tag_is_self_closing(source: str, index: int, end: int, tag: str) -> bool:
    """True when the tag from *index* to *end* (before ``>``) is self-closing.

    A slash only closes the tag when it is a standalone token after the
    attributes - a ``/`` inside an unquoted attribute value
    (``<script src=/x/>``) is part of that value, not a self-closing marker.
    """
    cursor = index + 1 + len(tag)
    while cursor < end:
        cursor = _skip_tag_whitespace(source, cursor, end)
        if cursor >= end:
            break
        if source[cursor] == "/":
            return not source[cursor + 1 : end].strip()
        cursor = _skip_tag_attribute(source, cursor, end)
    return False


def _consume_vue_token(source: str, index: int, output: list[str]) -> int | None:
    """Consume one Vue token at *index* into *output* and return the next index.

    Script blocks, verbatim-content elements (RCDATA and style), mustache
    interpolations, quoted attribute values and HTML comments are consumed whole;
    any other character is copied verbatim. A self-closing ``<script ... />`` has
    no body, so the rest of the file stays template markup rather than being
    scanned as JavaScript. Returns ``None`` when a script, mustache or
    verbatim-content element cannot be scanned soundly.
    """
    if _is_script_open_at(source, index):
        end = _find_tag_end(source, index + len(_SCRIPT_OPEN))
        if end is None:
            return None
        output.append(source[index : end + 1])
        if _tag_is_self_closing(source, index, end, "script"):
            return end + 1
        return _consume_script_block(source, end + 1, output)
    verbatim_tag = _verbatim_open_at(source, index)
    if verbatim_tag is not None:
        return _consume_verbatim_element(source, index, verbatim_tag, output)
    if source.startswith("{{", index):
        return _consume_vue_mustache(source, index, output)
    char = source[index]
    if char in _QUOTE_CHARS:
        return _copy_quoted(source, index, output)
    if source.startswith("<!--", index):
        return _skip_html_comment(source, index)
    output.append(char)
    return index + 1


def _strip_vue_comments(source: str) -> str | None:
    """Remove Vue template comments and JavaScript comments in script blocks.

    HTML comment markers inside quoted attributes are preserved. Script tag
    boundaries are scanned quote-aware, so a ``>`` inside a quoted attribute
    value neither ends the opening tag nor the closing tag early. Script contents
    use the JavaScript lexer above, so URLs and strings containing ``//`` or
    ``/*`` remain executable data rather than being stripped. Verbatim-content
    elements (RCDATA ``<textarea>``/``<title>`` and raw-text ``<style>``) are
    copied verbatim because their contents are rendered text or raw CSS, not
    template comments or script. A script or verbatim-content element that
    cannot be scanned soundly returns ``None`` so the caller fails closed.
    """
    output: list[str] = []
    index = 0
    while index < len(source):
        next_index = _consume_vue_token(source, index, output)
        if next_index is None:
            return None
        index = next_index
    return "".join(output)


def _syntax_signature(source: str, suffix: str) -> str | None:
    """Return a comment-free lexical signature for supported frontend sources.

    ``.jsx`` and ``.tsx`` are deliberately unsupported: the JavaScript lexer is
    not JSX-aware, so JSX text containing comment markers would be stripped and
    misread as comment-only. They stay fail-closed. ``.js`` and ``.ts`` are
    assumed JSX-free; JSX must live in ``.jsx``/``.tsx`` components.
    """
    if suffix in {".js", ".ts"}:
        return _strip_javascript_comments(source)
    if suffix == ".vue":
        return _strip_vue_comments(source)
    return None


def _signature(source: str, suffix: str) -> str | None:
    """A structural fingerprint of one side of a product file, or ``None``.

    ``None`` means this file type has no comment form we can strip SOUNDLY, so the
    caller treats the file as executable (fail closed). Python uses its AST
    (comments ignored, docstrings compared). JavaScript/TypeScript and Vue use
    syntax-aware lexical scanners: comments are removed only outside strings,
    regex literals and Vue attribute values. Unsupported file types remain
    fail-closed and require a proving marker.
    """
    if suffix == ".py":
        return _python_signature(source)
    return _syntax_signature(source, suffix)


def executable_change(base_source: str, head_source: str, suffix: str) -> bool:
    """True when the two sides differ in executable structure (fail closed).

    A comment-only edit is the ONLY case that returns ``False``: when either side
    cannot be fingerprinted (unparseable Python, an unsupported file type) the file
    counts as an executable change so the marker is still required. A docstring
    edit changes the AST and so stays executable. This is a fact about the diff,
    not a label exemption - there is no path or label an author can set to skip the
    marker for a real code change.
    """
    base_signature = _signature(base_source, suffix)
    head_signature = _signature(head_source, suffix)
    if base_signature is None or head_signature is None:
        return True
    return base_signature != head_signature


def _is_safe_repo_relative(rel: str) -> bool:
    """True when *rel* is a plain repo-relative path with no traversal segment."""
    if not rel or rel.startswith("/") or _WINDOWS_ABSOLUTE_RE.match(rel):
        return False
    return ".." not in Path(rel).parts


def _load_shared_reader() -> ModuleType:
    """Load the sibling ratchet guard once, by file path.

    ``read_baseline_at_rev`` already implements the guarded ``git show`` reader -
    it rejects an option-like revision or path before either reaches git's argv -
    so reuse it rather than re-implement it here. Loaded by path (not by a bare
    ``import``) because this module runs both as a script and through a bare-name
    ``SourceFileLoader`` in the unit and architecture tests, and neither context
    guarantees ``scripts/`` is on ``sys.path``.
    """
    name = "run_check_ratchet_baseline"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    loader = SourceFileLoader(name, str(Path(__file__).resolve().parent / "run_check_ratchet_baseline.py"))
    module = module_from_spec(spec_from_loader(name, loader))
    sys.modules[name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


_RATCHET = _load_shared_reader()


def _read_source_at(repo_root: Path, rev: str, rel: str) -> str | None:
    """The content of *rel* at *rev*, or ``None`` when it cannot be read.

    Delegates to the shared ratchet reader, so an option-like *rev* or *rel* is
    rejected before it reaches git. ``None`` means the file is absent at *rev*, or
    the read failed (a non-UTF-8 blob raises ``UnicodeDecodeError``, a
    ``ValueError``); every caller treats ``None`` as fail-closed.
    """
    try:
        return _RATCHET.read_baseline_at_rev(repo_root, rev, rel)
    except (_RATCHET.RatchetError, ValueError):
        return None


def _resolve_merge_base(repo_root: Path, base_ref: str) -> str | None:
    """The commit where *base_ref* and HEAD diverged (the ``...`` diff's base).

    The changed-file list is produced by ``git diff <base_ref>...HEAD``, which
    compares HEAD against the MERGE-BASE, not the base branch tip. Reading the base
    side at the tip (as an earlier version did) compares against code the PR never
    touched whenever the base branch moved on after the fork, so a comment-only
    diff on a stale branch is misread as executable and the exemption never fires.
    Returns ``None`` (fail closed) when the merge-base cannot be resolved, or when
    *base_ref* is option-like.
    """
    try:
        rev = _RATCHET._validated_git_arg(base_ref, "base ref")
    except _RATCHET.RatchetError:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", rev, "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    sha = completed.stdout.strip()
    return sha or None


def _file_has_executable_change(repo_root: Path, merge_base: str, rel: str) -> bool:
    """Whether one product file changed executably; anything unknown is ``True``."""
    if not _is_safe_repo_relative(rel):
        return True
    base_source = _read_source_at(repo_root, merge_base, rel)
    if base_source is None:
        return True
    head_source = _read_source_at(repo_root, "HEAD", rel)
    if head_source is None:
        return True
    return executable_change(base_source, head_source, Path(rel).suffix.lower())


def product_has_executable_change(repo_root: Path, base_ref: str | None, product_files: list[str]) -> bool:
    """Whether ANY changed product file changed executable structure.

    ``False`` means every product file is provably a comment-only edit, so no test
    could fail without the change. ``True`` - including when *base_ref* is absent
    or the merge-base cannot be resolved, so the two sides cannot be compared -
    means the marker is required: the exemption is fail-closed by construction and
    can never swallow a real change.
    """
    if base_ref is None:
        return True
    merge_base = _resolve_merge_base(repo_root, base_ref)
    if merge_base is None:
        return True
    return any(_file_has_executable_change(repo_root, merge_base, rel) for rel in product_files)


def marker_refs(pr_body: str) -> tuple[list[str], list[str]]:
    """Every ``Proves:`` reference in the PR body, backticks stripped.

    Returns ``(refs, malformed)``; a ``malformed`` entry is a marker line that
    names several references, so the failure message can point at the line
    instead of claiming the marker is absent. Fenced blocks and HTML comments are
    stripped first (see :func:`strip_documentation`).

    An EMPTY marker is treated as absent, not as malformed: the shipped
    ``.github/PULL_REQUEST_TEMPLATE.md`` carries a bare ``Proves:`` placeholder,
    and reading that as malformed failed every product PR that followed the
    template - even one that also filled in a valid marker. A body whose only
    marker is empty is caught by the "no proving test" path in :func:`evaluate`,
    which names the format to add.
    """
    refs: list[str] = []
    malformed: list[str] = []
    for line in strip_documentation(pr_body).splitlines():
        match = _MARKER_RE.match(line)
        if match is None:
            continue
        ref = match.group("rest").strip().strip("`").strip()
        if not ref:
            continue
        if "," in ref:
            malformed.append(f"{line.strip()} (name one test per Proves: line)")
        else:
            refs.append(ref)
    return refs, malformed


def _resolve_test_module(rel: str, repo_root: Path) -> tuple[Path | None, str | None]:
    """Resolve a repo-relative test path, confined to the test roots and the repo."""
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None, f"{rel!r} must be a repo-relative path"
    if ".." in Path(rel).parts:
        return None, f"{rel!r} contains a '..' traversal segment"
    if not (rel.startswith(BACKEND_TEST_ROOT) or rel.startswith(FRONTEND_TEST_ROOTS)):
        return None, f"{rel!r} is not under {BACKEND_TEST_ROOT} or a frontend test root ({', '.join(FRONTEND_TEST_ROOTS)})"
    root = repo_root.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None, f"{rel!r} resolves outside the repository"
    allowed = tuple((root / prefix).resolve() for prefix in (BACKEND_TEST_ROOT, *FRONTEND_TEST_ROOTS))
    if not any(_is_within(candidate, base) for base in allowed):
        return None, f"{rel!r} resolves outside the test roots"
    return candidate, None


def _is_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _is_named_function(node: ast.AST, name: str) -> bool:
    """True when *node* is a (sync or async) function called *name*."""
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name


def _find_test(tree: ast.Module, name: str, owner: str | None) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.ClassDef | None] | None:
    """The test function *name* (optionally inside class *owner*), and its class.

    The enclosing class is returned too: a ``@pytest.mark.skip`` on the class
    skips every method in it, so the caller must see the class decorators.
    """
    if owner is None:
        # A bare node id (``module.py::test_name``) only names a module-level
        # function. A class member requires its owner (``::Class::test_name``),
        # exactly as pytest collects it - otherwise a node id pytest cannot
        # collect would resolve as proof.
        for node in tree.body:
            if _is_named_function(node, name):
                return node, None
        return None
    owner_class = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner), None)
    if owner_class is None:
        return None
    for child in owner_class.body:
        if _is_named_function(child, name):
            return child, owner_class
    return None


def _skip_marker(node: ast.AST) -> str | None:
    """The unparsed text of a pytest skip/skipif/xfail marker, else ``None``."""
    try:
        text = ast.unparse(node)
    except (ValueError, RecursionError):  # pragma: no cover - defensive
        return None
    return text if _SKIP_MARKER_RE.match(text) else None


def _pytestmark_markers(body: list[ast.stmt]) -> list[ast.AST]:
    """The marker expressions assigned to a ``pytestmark`` in *body*.

    ``pytestmark`` applies to every test in the scope it is assigned in: at
    module level it skips (or xfails) the whole module, and inside a class body it
    skips every method of that class. Both spellings matter - a class-level
    ``pytestmark`` was where a skipped test slipped through. It may be a single
    marker or a list of markers.
    """
    for node in body:
        value: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if value is None or not any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in targets):
            continue
        if isinstance(value, (ast.List, ast.Tuple)):
            return list(value.elts)
        return [value]
    return []


def _has_true_keyword(call: ast.Call, name: str) -> bool:
    """True when *call* passes ``<name>=True`` as a keyword."""
    return any(keyword.arg == name and isinstance(keyword.value, ast.Constant) and keyword.value.value is True for keyword in call.keywords)


def _call_expression_value(node: ast.stmt) -> ast.expr | None:
    """The expression a top-level ``Expr``/``Assign``/``AnnAssign`` evaluates."""
    if isinstance(node, ast.Expr):
        return node.value
    if isinstance(node, ast.Assign):
        return node.value
    if isinstance(node, ast.AnnAssign):
        return node.value
    return None


def _module_level_skip(tree: ast.Module) -> str | None:
    """Why importing the module skips every test in it, or ``None``.

    A ``pytest.skip(..., allow_module_level=True)`` or a ``pytest.importorskip()``
    executed at module scope aborts collection of the whole file, so every test in
    it is reported skipped regardless of its own decorators and body. Plain
    ``pytest.skip()`` is only a collection skip when ``allow_module_level=True``
    is set (bare, it is an error, not a skip).
    """
    for node in tree.body:
        value = _call_expression_value(node)
        if not isinstance(value, ast.Call):
            continue
        try:
            callee = ast.unparse(value.func)
        except (ValueError, RecursionError):  # pragma: no cover - defensive
            continue
        if callee not in _MODULE_SKIP_CALLS:
            continue
        if callee == "pytest.skip" and not _has_true_keyword(value, "allow_module_level"):
            continue
        return f"its module calls {callee}() at import time, which skips every test in it"
    return None


def _first_skip_marker(decorators: list[ast.expr]) -> str | None:
    """The decorator name of the first skip-ish decorator, else ``None``."""
    for decorator in decorators:
        text = _skip_marker(decorator)
        if text is not None:
            return text.split("(")[0]
    return None


def _pytestmark_skip(body: list[ast.stmt]) -> str | None:
    """The marker name of the first skip-ish ``pytestmark`` in *body*, else ``None``."""
    for marker in _pytestmark_markers(body):
        text = _skip_marker(marker)
        if text is not None:
            return text.split("(")[0]
    return None


def _body_opening_skip(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """Why *fn*'s body opens with a skip/xfail call, or ``None``."""
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    if not body or not isinstance(body[0], ast.Expr) or not isinstance(body[0].value, ast.Call):
        return None
    try:
        callee = ast.unparse(body[0].value.func)
    except (ValueError, RecursionError):  # pragma: no cover - defensive
        return None
    if callee in _SKIP_BODY_CALLS:
        return f"its body starts with {callee}()"
    return None


def _skip_reason(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    owner_class: ast.ClassDef | None,
    tree: ast.Module,
) -> str | None:
    """Why *fn* cannot prove anything (skipped/xfail), or ``None``.

    Every scope pytest lets a skip attach to is inspected: the function's own
    decorators (pytest OR unittest spelling), the enclosing class's decorators,
    a ``pytestmark`` in the class body, the module-level ``pytestmark``
    assignment, a module-level ``pytest.skip(allow_module_level=True)`` or
    ``pytest.importorskip()`` that aborts collection, and a
    ``pytest.skip()``/``xfail()`` opening the body.
    """
    decorated = _first_skip_marker(fn.decorator_list)
    if decorated is not None:
        return f"it is decorated with @{decorated}"
    if owner_class is not None:
        class_decorated = _first_skip_marker(owner_class.decorator_list)
        if class_decorated is not None:
            return f"its class is decorated with @{class_decorated}"
        class_mark = _pytestmark_skip(owner_class.body)
        if class_mark is not None:
            return f"its class sets pytestmark = {class_mark}"
    module_mark = _pytestmark_skip(tree.body)
    if module_mark is not None:
        return f"its module sets pytestmark = {module_mark}"
    module_skip = _module_level_skip(tree)
    if module_skip is not None:
        return module_skip
    return _body_opening_skip(fn)


def _verify_pytest_ref(ref: str, match: re.Match[str], module: Path) -> str | None:
    try:
        source = module.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(module))
    except (OSError, SyntaxError) as exc:
        return f"{ref!r} names a test module that cannot be parsed: {exc}"
    fn = _find_test(tree, match.group("name"), match.group("owner"))
    if fn is None:
        owner = match.group("owner")
        where = f"class {owner!r} in " if owner else ""
        return f"{ref!r} names a test that is not defined in {where}{match.group('file')}"
    test_function, owner_class = fn
    reason = _skip_reason(test_function, owner_class, tree)
    if reason is not None:
        return f"{ref!r} names a test that cannot prove anything: {reason}"
    return None


def _consume_quoted(source: str, index: int, quote: str) -> tuple[int, str | None]:
    """Advance one step through a quoted string, honouring backslash escapes."""
    char = source[index]
    if char == "\\":
        return index + 2, quote
    if char == quote:
        return index + 1, None
    return index + 1, quote


def _paren_step(source: str, index: int, quote: str | None) -> tuple[int, str | None, int]:
    """Consume one character; return ``(next_index, quote, depth_delta)``."""
    char = source[index]
    if quote is not None:
        next_index, next_quote = _consume_quoted(source, index, quote)
        return next_index, next_quote, 0
    if char in _QUOTE_CHARS:
        return index + 1, char, 0
    comment_end = _comment_end(source, index)
    if comment_end is not None:
        return comment_end, None, 0
    if char == "(":
        return index + 1, None, 1
    if char == ")":
        return index + 1, None, -1
    return index + 1, None, 0


def _matching_paren(source: str, open_index: int) -> int | None:
    """Index of the ``)`` closing the ``(`` at *open_index*.

    Quote- and comment-aware: a ``)`` inside a string, a ``//`` comment or a
    ``/* */`` block comment must not close the call early (an apostrophe in a
    comment is the common case in these specs).
    """
    depth = 0
    index = open_index
    quote: str | None = None
    while index < len(source):
        index, quote, delta = _paren_step(source, index, quote)
        depth += delta
        if delta == -1 and depth == 0:
            return index - 1
    return None


def _skipped_describe_ranges(source: str) -> list[tuple[int, int]]:
    """Character ranges spanned by a ``describe.skip(...)`` call's arguments.

    A test nested anywhere inside a disabled ``describe`` block never runs, even
    when its own call is a plain ``it(...)``. The block is delimited by matching
    the wrapper call's parentheses so only its real body counts.
    """
    ranges: list[tuple[int, int]] = []
    for match in _DESCRIBE_SKIP_RE.finditer(source):
        open_index = source.find("(", match.start())
        if open_index == -1:
            continue
        close_index = _matching_paren(source, open_index)
        if close_index is not None:
            ranges.append((open_index, close_index))
    return ranges


def _is_modifier_rest(char: str) -> bool:
    """True when *char* may continue a modifier name (``\\w`` or ``$``)."""
    return char in _TS_MODIFIER_PUNCT or char.isalnum()


def _scan_modifier_args(source: str, index: int) -> int | None:
    """Index just past a modifier's ``(...)`` argument list, or ``None``.

    Accepts one level of nested parentheses (``it.each(Object.entries(X))``).
    A list that does not balance is not consumed at all, matching the optional
    group of the pattern this replaces.
    """
    cursor = index
    while cursor < len(source) and source[cursor].isspace():
        cursor += 1
    if cursor >= len(source) or source[cursor] != "(":
        return None
    cursor += 1
    while cursor < len(source):
        char = source[cursor]
        if char == ")":
            return cursor + 1
        if char != "(":
            cursor += 1
            continue
        inner = cursor + 1
        while inner < len(source) and source[inner] not in "()":
            inner += 1
        if inner >= len(source) or source[inner] != ")":
            return None
        cursor = inner + 1
    return None


def _modifier_chain_ends(source: str, index: int) -> Iterator[int]:
    """Yield where the ``.name``/``.name(args)`` chain could stop, deepest first.

    The order mirrors regex backtracking so the SAME call wins when several
    stopping points can complete: the full greedy chain first, then each
    modifier's argument list dropped, then that modifier dropped altogether, and
    finally the empty chain. Reproducing it matters - ``test.trigger('click')``
    (a local variable named ``test``) matched under the old pattern by dropping
    ``.trigger``'s argument list and reading ``('click')`` as the call.
    """
    segments: list[tuple[int, int | None]] = []
    cursor = index
    while cursor < len(source) and source[cursor] == ".":
        name_start = cursor + 1
        if name_start >= len(source) or source[name_start] not in _TS_MODIFIER_FIRST:
            break
        name_end = name_start + 1
        while name_end < len(source) and _is_modifier_rest(source[name_end]):
            name_end += 1
        args_end = _scan_modifier_args(source, name_end)
        segments.append((name_end, args_end))
        cursor = name_end if args_end is None else args_end
    for name_end, args_end in reversed(segments):
        if args_end is not None:
            yield args_end
        yield name_end
    yield index


def _skip_whitespace(source: str, cursor: int) -> int:
    """Advance ``cursor`` past any whitespace and return the new index."""
    while cursor < len(source) and source[cursor].isspace():
        cursor += 1
    return cursor


def _scan_quoted_title(source: str, cursor: int, quote: str) -> tuple[int, str] | None:
    """Scan a single-line, backslash-escaped quoted string starting after the quote.

    Returns ``(index just past the closing quote, title)``, or ``None`` at a
    newline or end of source before the closing quote.
    """
    title_start = cursor
    while cursor < len(source):
        char = source[cursor]
        if char == "\\" and cursor + 1 < len(source) and source[cursor + 1] != "\n":
            cursor += 2
            continue
        if char == quote:
            return cursor + 1, source[title_start:cursor]
        if char == "\n":
            return None
        cursor += 1
    return None


def _scan_call_tail(source: str, index: int) -> tuple[int, int, str] | None:
    """Parse ``( <quote><title><quote>`` at *index*, returning the call span."""
    cursor = _skip_whitespace(source, index)
    if cursor >= len(source) or source[cursor] != "(":
        return None
    cursor = _skip_whitespace(source, cursor + 1)
    if cursor >= len(source) or source[cursor] not in _TS_QUOTES:
        return None
    quote_index = cursor
    scanned = _scan_quoted_title(source, cursor + 1, source[cursor])
    if scanned is None:
        return None
    end, title = scanned
    return end, quote_index, title


def _scan_spec_call(source: str, index: int) -> tuple[int, int, str] | None:
    """Parse the test call whose head ends at *index*.

    Returns ``(end, quote_index, title)`` - just past the closing quote, the
    index of the opening quote, and the title between them - or ``None`` when
    this head does not begin a call. The title stops at the first matching quote
    that is not backslash-escaped and never spans a newline, which is exactly the
    string the previous single pattern captured.
    """
    for chain_end in _modifier_chain_ends(source, index):
        call = _scan_call_tail(source, chain_end)
        if call is not None:
            return call
    return None


def iter_spec_test_calls(source: str) -> Iterator[tuple[str, str | None]]:
    """Yield ``(title, skip_reason)`` for every spec test call in *source*.

    ``describe(...)`` calls are suite titles, not tests, so they are skipped
    entirely. ``skip_reason`` is ``None`` when the test actually runs, otherwise a
    short description of why it cannot prove anything. The prove-the-fix gate and
    the product-map binding resolver both consume this so a skipped/fixme/todo
    test, or a test inside a ``describe.skip`` block, can never resolve as proof.
    """
    skipped_ranges = _skipped_describe_ranges(source)
    position = 0
    while (head := _TS_TEST_CALL_RE.search(source, position)) is not None:
        call = _scan_spec_call(source, head.end())
        if call is None:
            # No call at this head: resume one character on, as a regex scan
            # would, so a later head inside the same line is still found.
            position = head.start() + 1
            continue
        end, quote_index, title = call
        position = end
        prefix = source[head.start() : quote_index]
        if "describe" in prefix:
            continue
        reason: str | None = None
        if _SPEC_SKIP_MODIFIER_RE.search(prefix):
            reason = "it is marked skipped/fixme/todo"
        elif any(range_start <= head.start() <= range_end for range_start, range_end in skipped_ranges):
            reason = "it sits inside a describe.skip block"
        yield title, reason


def runnable_spec_titles(source: str) -> set[str]:
    """Titles of spec tests that can actually run (never skipped/describe titles)."""
    return {title for title, reason in iter_spec_test_calls(source) if reason is None}


def _nearest_declared_titles(ref_title: str, declared_titles: list[str], limit: int = 3) -> list[str]:
    """Up to *limit* declared titles close to *ref_title* (stdlib ``difflib``)."""
    return difflib.get_close_matches(ref_title, declared_titles, n=limit)


def _suggest_spec_titles(ref_title: str, calls: list[tuple[str, str | None]]) -> str:
    """A ``Did you mean: ...`` clause naming titles the author can copy, or ``""``.

    Suggestions are drawn from RUNNABLE titles first, so copying one can never
    produce a second failure. Only when no runnable title is close do we fall back
    to the whole declared set, annotating each candidate that cannot prove
    anything - a bare copy of a skipped title would be a trap.

    A comma makes a title unexpressible as a ref: ``marker_refs`` reads a comma as
    "one test per Proves: line", so a comma-containing title can never be pasted.
    Such titles are dropped from BOTH pools, so every suggestion is pasteable; if
    that leaves nothing close, there is no suggestion rather than a useless one.

    A title declared with a template literal, or with an ``each``/``for`` printf
    (``%s``) or ``$var`` placeholder, is quoted exactly as declared, placeholders
    and all: that is the only string the gate matches, and it is what the author
    must paste.
    """
    runnable = list(dict.fromkeys(title for title, reason in calls if reason is None and "," not in title))
    nearest = _nearest_declared_titles(ref_title, runnable)
    if nearest:
        return f"Did you mean: {'; '.join(f'{title!r}' for title in nearest)}"
    skip_reasons: dict[str, str] = {}
    for title, reason in calls:
        if reason is not None:
            skip_reasons.setdefault(title, reason)
    declared = list(dict.fromkeys(title for title, _reason in calls if "," not in title))
    nearest = _nearest_declared_titles(ref_title, declared)
    if not nearest:
        return ""
    annotated = "; ".join(f"{title!r} (skipped: {skip_reasons[title]})" if title in skip_reasons else f"{title!r}" for title in nearest)
    return f"Did you mean: {annotated}"


def _undefined_spec_title_message(ref: str, ref_title: str, calls: list[tuple[str, str | None]], rel: str) -> str:
    """The "not defined" error, plus up to three near matches to copy from."""
    message = f"{ref!r} names a test title that is not defined in {rel}"
    suggestion = _suggest_spec_titles(ref_title, calls)
    if not suggestion:
        return message
    return f"{message}. {suggestion}"


def _verify_spec_ref(ref: str, match: re.Match[str], module: Path) -> str | None:
    try:
        source = module.read_text(encoding="utf-8")
    except OSError as exc:
        return f"{ref!r} names a spec that cannot be read: {exc}"
    name = match.group("name").strip()
    calls = list(iter_spec_test_calls(source))
    reasons = [reason for title, reason in calls if title == name]
    if not reasons:
        return _undefined_spec_title_message(ref, name, calls, match.group("file"))
    if any(reason is None for reason in reasons):
        return None
    return f"{ref!r} names a spec test that cannot prove anything: {reasons[0]}"


def verify_ref(ref: str, repo_root: Path, changed_files: list[str]) -> str | None:
    """Return a one-line problem description, or ``None`` when the ref is valid."""
    spec_match = _SPEC_RE.match(ref)
    node_match = _NODE_RE.match(ref)
    match = node_match or spec_match
    if match is None:
        return f"{ref!r} is not a pytest node id (backend/tests/<module>.py::test_name) or a frontend spec node (frontend/(src|tests)/<spec>.spec.ts::<test title>)"
    module, problem = _resolve_test_module(match.group("file"), repo_root)
    if problem is not None:
        return f"{ref!r} {problem}"
    assert module is not None
    if not module.is_file():
        return f"{ref!r} names a test module that does not exist: {match.group('file')}"
    if match.group("file") not in set(_normalised(changed_files)):
        return f"{ref!r} names a test module this PR does not change ({match.group('file')}); a proving test must be added or updated in the same change"
    if spec_match is not None:
        return _verify_spec_ref(ref, spec_match, module)
    return _verify_pytest_ref(ref, node_match, module)


def evaluate(pr_body: str, changed_files: list[str], repo_root: Path, base_ref: str | None = None) -> int:
    """Apply the rule; returns the process exit code.

    ``base_ref`` is the diff's base ref; the comment-only exemption compares each
    changed product file against the merge-base of *base_ref* and HEAD. When it is
    ``None`` (or the merge-base cannot be resolved) the two sides cannot be
    compared, so the exemption never applies (fail closed) and the marker is
    required exactly as before.
    """
    touched = product_changes(changed_files)
    if not touched:
        print("prove-the-fix: OK - the diff touches no product source, so no proving test is required.")
        return 0

    refs, malformed = marker_refs(pr_body)
    if malformed:
        print(
            "prove-the-fix: FAILED - this PR's body carries a Proves: line that does not name exactly one test:\n" + "\n".join(f"  {line}" for line in malformed),
            file=sys.stderr,
        )
        return 1
    if not refs:
        if not product_has_executable_change(repo_root, base_ref, touched):
            print("prove-the-fix: no executable change in product source (comment-only) - not gated")
            return 0
        print(
            "prove-the-fix: FAILED - this PR changes product source but its body carries no proving test.\n"
            f"  product files changed ({len(touched)}), e.g. {', '.join(touched[:5])}\n"
            "  Add a line to the PR body:\n"
            "    Proves: backend/tests/<path>/test_<module>.py::test_<name>\n"
            "  or, for a frontend change:\n"
            "    Proves: frontend/(src|tests)/<path>/<name>.spec.ts::<test title>\n"
            "  Name the test that would FAIL without this change (docs/product-map/README.md documents the convention).",
            file=sys.stderr,
        )
        return 1

    problems = [problem for problem in (verify_ref(ref, repo_root, changed_files) for ref in refs) if problem is not None]
    if problems:
        print(
            "prove-the-fix: FAILED - the PR body names a proving test that does not hold up:\n" + "\n".join(f"  {problem}" for problem in problems),
            file=sys.stderr,
        )
        return 1

    print(f"prove-the-fix: OK - {len(refs)} proving test(s) named, present and changed: {', '.join(refs)}")
    return 0


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Require a Proves: marker naming an existing, changed test when product source changes.")
    parser.add_argument("--pr-body", required=True, help="File holding the pull-request body (markdown).")
    parser.add_argument("--changed-files", required=True, help="File holding the changed paths, one per line.")
    parser.add_argument("--repo-root", default=None, help="Repository root (defaults to the parent of this script's directory).")
    parser.add_argument("--base-ref", default=None, help="Git ref for the diff's base (defaults to $BASE_SHA).")
    args = parser.parse_args(argv)

    root = Path(args.repo_root).resolve() if args.repo_root else _repo_root()
    body_path = Path(args.pr_body)
    try:
        body = _read_text(body_path, "pr-body", root)
    except OSError as exc:
        print(f"prove-the-fix: FAILED - cannot read the PR body file {body_path}: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"prove-the-fix: FAILED - {exc}", file=sys.stderr)
        return 2
    changed = _read_lines(Path(args.changed_files), root)
    base_ref = args.base_ref or os.environ.get("BASE_SHA") or None
    return evaluate(body, changed, root, base_ref)


if __name__ == "__main__":
    sys.exit(main())
