#!/usr/bin/env python3
"""Fast changed-files complexity check for Python, Vue and TypeScript (FAR-3616).

SonarCloud's cognitive-complexity rule (python:S3776 / typescript:S3776) was
the most frequent review blocker on PRs 4677 and 4676, discovered only after
slow Sonar CI. This script is the fast local pre-push mirror: it measures only
the functions a branch changed, in Python, TypeScript/JavaScript and Vue
``<script>`` blocks, with no dependency on Node, eslint or Sonar.

Measure and threshold
---------------------
The measure is a deterministic McCabe cyclomatic approximation:
``1 + decision points``, with decision points counted as:

Python (AST):
* ``if`` / ``elif`` (each ``If`` node), ternary ``IfExp``, ``for`` / ``async
  for``, ``while``, each ``except`` handler, each ``match`` case, each
  comprehension ``if``, and each boolean ``and``/``or`` operator (``len(values)
  - 1`` per ``BoolOp``).

TypeScript / JavaScript / Vue script blocks (token scan over masked source -
comments, strings and regex literals are blanked first):
* ``if``, ``for``, ``while``, ``catch``, each ``case``, ternary ``?``,
  short-circuit ``&&`` / ``||`` / ``??`` (and assignment forms), optional
  chaining ``?.``.

Nested functions are measured separately and their decisions are NOT charged to
their enclosing function (matching the frontend complexity-budget spec). Vue
``<template>`` markup is not walked; only ``<script>`` / ``<script setup>``
blocks are measured (documented limitation, same as ``complexity-measure.ts``).

The default threshold is **15**, matching SonarCloud's default S3776 limit and
the conservative end of the 12-15 band requested by the ticket. It is a
deliberate margin: this measure is an approximation, so a function over 15 is
very likely over the real Sonar limit too, while small clean functions stay
below it.

Ratchet
-------
Only functions whose span overlaps a changed line in
``git diff --unified=0 <base>...HEAD`` are examined. A changed function fails
only when its complexity exceeds the threshold AND the change did not keep it at
or below its base-revision complexity: a legacy complex function that is merely
touched (same or lower complexity) passes, while a new complex function or a
change that increases complexity over the threshold fails. This keeps existing
code from failing while new complexity cannot accumulate.

Usage::

    python scripts/run_check_complexity.py
    python scripts/run_check_complexity.py --base origin/main --threshold 15

Exit 0 when no changed function exceeded the threshold (or none changed), 1 on
a finding or git/parse error, 2 on usage error.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.changed_line_ranges import diff_line_ranges

DEFAULT_THRESHOLD = 15

POLICE_PREFIXES = ("backend/src/", "frontend/src/", "scripts/")
POLICE_SUFFIXES = (".py", ".ts", ".vue", ".js")
EXCLUDED_FRONTEND_PARTS = ("__tests__", "test-utils")
GENERATED_FRONTEND_FILES = frozenset({"frontend/src/lib/api/schema.ts"})

_FUNCTION_DECL_RE = re.compile(r"\bfunction\b[\s*]*(?:([A-Za-z_$][A-Za-z0-9_$]*)[\s*]*)?\(")
_METHOD_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)

_JS_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "function",
        "return",
        "typeof",
        "with",
        "do",
        "else",
        "try",
        "finally",
        "new",
        "delete",
        "throw",
        "case",
        "class",
        "extends",
        "super",
        "import",
        "export",
        "const",
        "let",
        "var",
        "async",
        "await",
        "yield",
    }
)
_REGEX_PRECEDING_SIG = frozenset("(,=:[!&|?{};+-*%<>~^")
_REGEX_PRECEDING_WORDS = frozenset({"return", "case", "throw", "typeof", "instanceof", "in", "of", "new", "delete", "void", "yield", "await", "else", "do"})
_JS_DECISION_WORDS = frozenset({"if", "for", "while", "catch", "case"})
_JS_DECISION_OPS = frozenset({"&&", "||", "??", "&&=", "||=", "??=", "?."})
_ANONYMOUS = "<anonymous>"


@dataclass(frozen=True)
class FunctionComplexity:
    """One measured function/method."""

    name: str
    start_line: int
    end_line: int
    complexity: int


@dataclass(frozen=True)
class _JsFunction:
    name: str
    start_line: int
    end_line: int
    body_start: int
    body_end: int


def _python_complexity(root: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    decisions = 0
    stack: list[ast.AST] = list(root.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            continue
        if isinstance(node, ast.If | ast.IfExp | ast.For | ast.AsyncFor | ast.While | ast.ExceptHandler):
            decisions += 1
        elif isinstance(node, ast.BoolOp):
            decisions += max(0, len(node.values) - 1)
        elif isinstance(node, ast.comprehension):
            decisions += len(node.ifs)
        elif type(node).__name__ == "match_case":
            decisions += 1
        stack.extend(ast.iter_child_nodes(node))
    return 1 + decisions


def _python_qualified_names(tree: ast.Module) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    found: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                qual = f"{prefix}.{child.name}" if prefix else child.name
                found.append((qual, child))
                walk(child, qual)
            elif isinstance(child, ast.ClassDef):
                qual = f"{prefix}.{child.name}" if prefix else child.name
                walk(child, qual)
            else:
                walk(child, prefix)

    walk(tree, "")
    return found


def measure_python(source: str, line_offset: int = 0) -> list[FunctionComplexity]:
    tree = ast.parse(source)
    measured: list[FunctionComplexity] = []
    for qualname, node in _python_qualified_names(tree):
        start = min([dec.lineno for dec in node.decorator_list] + [node.lineno])
        end = node.end_lineno or node.lineno
        measured.append(
            FunctionComplexity(
                name=qualname,
                start_line=start + line_offset,
                end_line=end + line_offset,
                complexity=_python_complexity(node),
            )
        )
    return measured


def _scan_regex_literal(src: str, start: int) -> int | None:
    j = start + 1
    in_class = False
    n = len(src)
    while j < n:
        ch = src[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "\n":
            return None
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            j += 1
            while j < n and src[j].isalpha():
                j += 1
            return j
        j += 1
    return None


def _blank_range(chars: list[str], start: int, end: int) -> None:
    for index in range(start, min(end, len(chars))):
        if chars[index] != "\n":
            chars[index] = " "


def _quoted_end(source: str, start: int) -> int:
    quote = source[start]
    index = start + 1
    while index < len(source):
        if source[index] == "\\":
            index += 2
            continue
        if source[index] == quote:
            return index + 1
        index += 1
    return len(source)


def _comment_end(source: str, start: int) -> int | None:
    if source[start : start + 2] == "//":
        newline = source.find("\n", start)
        return len(source) if newline == -1 else newline
    if source[start : start + 2] == "/*":
        close = source.find("*/", start + 2)
        return len(source) if close == -1 else close + 2
    return None


def _regex_end_at(source: str, start: int, last_sig: str, last_word: str) -> int | None:
    if source[start] != "/":
        return None
    if last_sig in _REGEX_PRECEDING_SIG or last_sig == "" or last_word in _REGEX_PRECEDING_WORDS:
        return _scan_regex_literal(source, start)
    return None


def _word_end(source: str, start: int) -> int:
    index = start + 1
    while index < len(source) and (source[index].isalnum() or source[index] in "_$"):
        index += 1
    return index


def _is_word_start(ch: str) -> bool:
    return ch.isalpha() or ch in "_$"


def _is_token_start(ch: str) -> bool:
    return (ch.isascii() and ch.isalpha()) or ch in "_$"


def _is_token_char(ch: str) -> bool:
    return (ch.isascii() and ch.isalnum()) or ch in "_$"


def _masked_span(source: str, index: int, last_sig: str, last_word: str) -> tuple[int, str, str] | None:
    ch = source[index]
    if ch in "\"'`":
        return _quoted_end(source, index), "s", ""
    comment = _comment_end(source, index)
    if comment is not None:
        return comment, last_sig, last_word
    regex = _regex_end_at(source, index, last_sig, last_word)
    if regex is not None:
        return regex, "r", ""
    return None


def _mask_js(source: str) -> str:
    """Blank comments, strings, template literals and regex literals, preserving length/newlines."""
    out = list(source)
    index = 0
    last_sig = ""
    last_word = ""
    while index < len(source):
        span = _masked_span(source, index, last_sig, last_word)
        if span is not None:
            end, last_sig, last_word = span
            _blank_range(out, index, end)
            index = end
            continue
        ch = source[index]
        if _is_word_start(ch):
            end = _word_end(source, index)
            last_word = source[index:end]
            last_sig = "k" if last_word in _REGEX_PRECEDING_WORDS else "w"
            index = end
            continue
        if not ch.isspace():
            last_sig = ch
            last_word = ""
        index += 1
    return "".join(out)


_MULTI_CHAR_TOKENS = ("??=", "??", "?.", "&&=", "||=", "&&", "||", "=>", "===", "!==", "==", "!=", "<=", ">=")


def _tokens(masked: str) -> list[tuple[str, int, int]]:
    tokens: list[tuple[str, int, int]] = []
    index = 0
    while index < len(masked):
        ch = masked[index]
        if ch.isspace():
            index += 1
            continue
        if _is_token_start(ch):
            end = index + 1
            while end < len(masked) and _is_token_char(masked[end]):
                end += 1
            tokens.append((masked[index:end], index, end))
            index = end
            continue
        matched = next((token for token in _MULTI_CHAR_TOKENS if masked.startswith(token, index)), None)
        if matched is not None:
            tokens.append((matched, index, index + len(matched)))
            index += len(matched)
            continue
        tokens.append((ch, index, index + 1))
        index += 1
    return tokens


def _brace_pairs(tokens: list[tuple[str, int, int]]) -> dict[int, int]:
    """Map a ``{`` token index to its matching ``}`` token index."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for index, (text, _start, _end) in enumerate(tokens):
        if text == "{":
            stack.append(index)
        elif text == "}" and stack:
            pairs[stack.pop()] = index
    return pairs


def _paren_end(masked: str, open_pos: int) -> int | None:
    depth = 0
    for pos in range(open_pos, len(masked)):
        if masked[pos] == "(":
            depth += 1
        elif masked[pos] == ")":
            depth -= 1
            if depth == 0:
                return pos
    return None


def _next_token_index(tokens: list[tuple[str, int, int]], char_pos: int) -> int | None:
    for index, (text, start, _end) in enumerate(tokens):
        if start >= char_pos and text != " ":
            return index
    return None


_CONTINUATION_CHARS = frozenset("=,(:?&|+-*")


def _statement_start(masked: str, pos: int) -> int:
    index = pos
    while index > 0:
        ch = masked[index - 1]
        if ch in ";{}":
            break
        if ch == "\n":
            before = index - 2
            while before >= 0 and masked[before] in " \t\r":
                before -= 1
            if before < 0 or masked[before] not in _CONTINUATION_CHARS:
                break
        index -= 1
    return index


def _line_of(text: str, char_pos: int) -> int:
    return text.count("\n", 0, char_pos) + 1


def _add_function(found: list[_JsFunction], name: str, start_char: int, body_start: int, body_end: int, masked: str) -> None:
    if body_end <= body_start:
        return
    start_line = _line_of(masked, start_char)
    end_line = _line_of(masked, body_end - 1)
    found.append(_JsFunction(name=name, start_line=start_line, end_line=end_line, body_start=body_start, body_end=body_end))


def _collect_function_decls(masked: str, tokens: list[tuple[str, int, int]], braces: dict[int, int], found: list[_JsFunction]) -> None:
    for match in _FUNCTION_DECL_RE.finditer(masked):
        open_paren = masked.find("(", match.start(), match.end())
        close_paren = _paren_end(masked, open_paren)
        if close_paren is None:
            continue
        brace_match = re.search(r"\{", masked[close_paren:])
        if brace_match is None:
            continue
        brace_pos = close_paren + brace_match.start()
        open_index = _next_token_index(tokens, brace_pos)
        if open_index is None or tokens[open_index][0] != "{" or open_index not in braces:
            continue
        close_index = braces[open_index]
        name = match.group(1)
        if not name:
            look = re.search(r"([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?$", masked[max(0, match.start() - 120) : match.start()])
            name = look.group(1) if look else _ANONYMOUS
        start_char = _statement_start(masked, match.start())
        _add_function(found, name, start_char, tokens[open_index][2], tokens[close_index][1], masked)


def _arrow_body_end(masked: str, body_start: int) -> int | None:
    depth = 0
    pos = body_start
    while pos < len(masked):
        ch = masked[pos]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return pos
            depth -= 1
        elif depth == 0 and ch in ";\n,":
            return pos
        pos += 1
    return pos if pos > body_start else None


def _top_level_assignment(prefix: str) -> int:
    depth = 0
    for index, ch in enumerate(prefix):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "=" and depth == 0:
            following = prefix[index + 1 : index + 2]
            if following not in ("=", ">"):
                return index
    return -1


def _arrow_rhs_end(rhs: str) -> int | None:
    offset = 0
    if rhs.startswith("async") and len(rhs) > 5 and rhs[5].isspace():
        offset = 5
        while offset < len(rhs) and rhs[offset].isspace():
            offset += 1
    rest = rhs[offset:]
    if rest.startswith("("):
        close = rest.find(")")
        return None if close == -1 else offset + close + 1
    match = re.match(r"[A-Za-z_$][A-Za-z0-9_$]*", rest)
    return offset + match.end() if match else None


def _arrow_name(masked: str, arrow_pos: int, stmt_start: int) -> str:
    prefix = masked[stmt_start:arrow_pos].rstrip()
    eq_index = _top_level_assignment(prefix)
    if eq_index == -1:
        return _ANONYMOUS
    lhs = prefix[:eq_index].rstrip()
    colon = lhs.find(":")
    if colon != -1:
        lhs = lhs[:colon].rstrip()
    name_match = re.search(r"([A-Za-z_$][A-Za-z0-9_$]*)$", lhs)
    if name_match is None:
        return _ANONYMOUS
    rhs = prefix[eq_index + 1 :].strip()
    rhs_end = _arrow_rhs_end(rhs)
    if rhs_end is None:
        return _ANONYMOUS
    tail = rhs[rhs_end:].strip()
    if tail and (not tail.startswith(":") or len(tail) < 2 or "=" in tail):
        return _ANONYMOUS
    return name_match.group(1)


def _collect_arrows(masked: str, tokens: list[tuple[str, int, int]], braces: dict[int, int], found: list[_JsFunction]) -> None:
    for match in re.finditer(r"=>", masked):
        arrow_pos = match.start()
        body_start = match.end()
        while body_start < len(masked) and masked[body_start] in " \t\r\n":
            body_start += 1
        if body_start < len(masked) and masked[body_start] == "{":
            open_index = _next_token_index(tokens, body_start)
            if open_index is None or open_index not in braces:
                continue
            close_index = braces[open_index]
            start_char = _statement_start(masked, arrow_pos)
            name = _arrow_name(masked, arrow_pos, start_char)
            _add_function(found, name, start_char, tokens[open_index][2], tokens[close_index][1], masked)
            continue
        body_end = _arrow_body_end(masked, body_start)
        if body_end is None:
            continue
        start_char = _statement_start(masked, arrow_pos)
        name = _arrow_name(masked, arrow_pos, start_char)
        _add_function(found, name, start_char, body_start, body_end, masked)


def _preceding_word(masked: str, pos: int) -> str:
    match = re.search(r"([A-Za-z_$][A-Za-z0-9_$]*)\s*$", masked[max(0, pos - 80) : pos])
    return match.group(1) if match else ""


def _collect_methods(masked: str, tokens: list[tuple[str, int, int]], braces: dict[int, int], found: list[_JsFunction]) -> None:
    for match in _METHOD_RE.finditer(masked):
        name = match.group(1)
        if name in _JS_KEYWORDS:
            continue
        preceding = _preceding_word(masked, match.start())
        if preceding == "function":
            continue
        open_paren = match.end() - 1
        close_paren = _paren_end(masked, open_paren)
        if close_paren is None:
            continue
        rest = masked[close_paren + 1 :]
        brace_match = re.search(r"\{|=>|;", rest)
        if brace_match is None or brace_match.group(0) != "{":
            continue
        brace_pos = close_paren + 1 + brace_match.start()
        open_index = _next_token_index(tokens, brace_pos)
        if open_index is None or tokens[open_index][0] != "{" or open_index not in braces:
            continue
        close_index = braces[open_index]
        start_char = _statement_start(masked, match.start())
        _add_function(found, name, start_char, tokens[open_index][2], tokens[close_index][1], masked)


def _tokens_in_span(tokens: list[tuple[str, int, int]], start: int, end: int, nested: list[tuple[int, int]]) -> list[tuple[str, int, int]]:
    body: list[tuple[str, int, int]] = []
    for token in tokens:
        if not start <= token[1] < end:
            continue
        if any(a <= token[1] < b for a, b in nested):
            continue
        body.append(token)
    return body


def _is_identifier_token(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", value) is not None


def _is_ternary_decision(words: list[str], index: int) -> bool:
    previous = words[index - 1] if index else ""
    following = words[index + 1] if index + 1 < len(words) else ""
    return not (following in (":", "(") and _is_identifier_token(previous))


def _count_js_decisions(tokens: list[tuple[str, int, int]], start: int, end: int, nested: list[tuple[int, int]]) -> int:
    words = [token[0] for token in _tokens_in_span(tokens, start, end, nested)]
    decisions = 0
    for index, word in enumerate(words):
        if word in _JS_DECISION_WORDS or word in _JS_DECISION_OPS or (word == "?" and _is_ternary_decision(words, index)):
            decisions += 1
    return 1 + decisions


def measure_js(source: str, line_offset: int = 0) -> list[FunctionComplexity]:
    masked = _mask_js(source)
    tokens = _tokens(masked)
    braces = _brace_pairs(tokens)
    found: list[_JsFunction] = []
    _collect_function_decls(masked, tokens, braces, found)
    _collect_arrows(masked, tokens, braces, found)
    _collect_methods(masked, tokens, braces, found)
    unique: dict[tuple[str, int, int, int], _JsFunction] = {}
    for fn in found:
        unique[(fn.name, fn.start_line, fn.body_start, fn.body_end)] = fn
    functions = list(unique.values())
    measured: list[FunctionComplexity] = []
    for fn in functions:
        nested = [(other.body_start, other.body_end) for other in functions if other is not fn and fn.body_start <= other.body_start and other.body_end <= fn.body_end]
        complexity = _count_js_decisions(tokens, fn.body_start, fn.body_end, nested)
        measured.append(
            FunctionComplexity(
                name=fn.name,
                start_line=fn.start_line + line_offset,
                end_line=fn.end_line + line_offset,
                complexity=complexity,
            )
        )
    return measured


def measure_vue(source: str) -> list[FunctionComplexity]:
    measured: list[FunctionComplexity] = []
    for match in _SCRIPT_BLOCK_RE.finditer(source):
        content = match.group(1)
        line_offset = source.count("\n", 0, match.start(1))
        measured.extend(measure_js(content, line_offset=line_offset))
    return measured


def measure_file(relpath: str, source: str) -> list[FunctionComplexity]:
    if relpath.endswith(".py"):
        return measure_python(source)
    if relpath.endswith(".vue"):
        return measure_vue(source)
    return measure_js(source)


def is_police_file(relpath: str) -> bool:
    if not relpath.startswith(POLICE_PREFIXES) or not relpath.endswith(POLICE_SUFFIXES):
        return False
    if relpath.endswith((".spec.ts", ".test.ts", ".d.ts")):
        return False
    if relpath == "frontend/src/lib/api/schema.ts" or relpath in GENERATED_FRONTEND_FILES:
        return False
    if relpath.startswith("frontend/src/") and any(part in EXCLUDED_FRONTEND_PARTS for part in relpath.split("/")):
        return False
    return not relpath.startswith("backend/tests/") and not relpath.startswith("frontend/tests/")


def _overlaps(fn: FunctionComplexity, spans: list[tuple[int, int]]) -> bool:
    return any(start <= fn.end_line and end >= fn.start_line for start, end in spans)


def _base_complexities(functions: list[FunctionComplexity]) -> dict[str, int]:
    best: dict[str, int] = {}
    for fn in functions:
        best[fn.name] = max(best.get(fn.name, 0), fn.complexity)
    return best


def findings_for_file(
    relpath: str,
    current_source: str,
    base_source: str | None,
    changed_spans: list[tuple[int, int]],
    threshold: int,
) -> list[str]:
    current = measure_file(relpath, current_source)
    if not changed_spans:
        return []
    base_map = _base_complexities(measure_file(relpath, base_source)) if base_source is not None else {}
    findings: list[str] = []
    for fn in current:
        if not _overlaps(fn, changed_spans):
            continue
        if fn.complexity <= threshold:
            continue
        base_value = base_map.get(fn.name)
        if base_value is not None and base_value >= fn.complexity:
            continue
        findings.append(f"{relpath}:{fn.start_line} {fn.name} complexity {fn.complexity} > {threshold}" + (f" (base {base_value})" if base_value is not None else " (new function)"))
    return findings


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # NOSONAR S8705 - fixed git argv, no shell; args are static flags plus repo-relative paths/base ref
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def changed_files(repo_root: Path, base: str) -> list[str]:
    result = _git(repo_root, "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"git diff {base}...HEAD failed: {detail or 'exit ' + str(result.returncode)}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip() and is_police_file(line.strip())]


def _base_source(repo_root: Path, base: str, relpath: str) -> str | None:
    result = _git(repo_root, "show", f"{base}:{relpath}")
    if result.returncode != 0:
        return None
    return result.stdout


def _check_repo(repo_root: Path, base: str, threshold: int) -> tuple[int, list[str]]:
    files = changed_files(repo_root, base)
    if not files:
        return 0, []
    diff = _git(repo_root, "diff", "--unified=0", "--no-color", f"{base}...HEAD", "--", *files)
    if diff.returncode != 0:
        detail = (diff.stderr or diff.stdout).strip()
        raise RuntimeError(f"git diff failed: {detail or 'exit ' + str(diff.returncode)}")
    ranges = diff_line_ranges(diff.stdout)
    findings: list[str] = []
    checked = 0
    for relpath in files:
        path = repo_root / relpath
        if not path.is_file():
            continue
        spans = ranges.get(relpath, [])
        try:
            findings.extend(findings_for_file(relpath, path.read_text(encoding="utf-8"), _base_source(repo_root, base, relpath), spans, threshold))
        except (SyntaxError, OSError) as exc:
            findings.append(f"{relpath}: could not measure complexity: {exc}")
            continue
        checked += 1
    return checked, findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fast changed-files complexity check (Python/TS/Vue, default threshold 15).")
    parser.add_argument("--base", default="origin/main", help="Base ref to diff against (default: origin/main).")
    parser.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD, help=f"Maximum allowed cyclomatic complexity (default: {DEFAULT_THRESHOLD}).")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root to check (default: this checkout).")
    args = parser.parse_args(argv)
    if args.threshold < 1:
        print("complexity-check: --threshold must be >= 1", file=sys.stderr)
        return 2
    repo_root = Path(args.repo_root).resolve()
    try:
        checked, findings = _check_repo(repo_root, args.base, args.threshold)
    except RuntimeError as exc:
        print(f"complexity-check: FAILED - {exc}", file=sys.stderr)
        return 1
    if checked == 0 and not findings:
        print("complexity-check: no changed Python/TS/Vue product file — nothing to check")
        return 0
    if findings:
        print("complexity-check: FAILED - changed function(s) exceed the complexity threshold:", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding}", file=sys.stderr)
        return 1
    print(f"complexity-check: OK - {checked} changed file(s), no changed function over {args.threshold}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
