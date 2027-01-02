"""Expand-only migration classifier: the shipped gate core, extracted for reuse.

The classifier imports each migration and runs its ``upgrade()`` against a
recording stand-in for ``alembic.op``. It reads the structured operation objects
(``postgresql_concurrently``, ``postgresql_not_valid``, the live ``sa.Column``)
with no database and no Alembic environment, and rejects anything that is not
expand-only. This is the runtime-shipped core: the ``scripts/migration_gate.py``
CLI and the upgrade preflight both use it, so an installed release carries the
same rules without the repository scripts.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .acceptances import blocking_index_acceptance_rationale, constraint_replacement_acceptance_rationale
from .model import RecordedOp, Violation

_ANNOTATION_RE = re.compile(r"#\s*migration-gate:\s*(data-only|additive-sql|expand-check)\b(?P<rest>.*)$")
_EXPAND_CHECK_PREVIOUS_RE = re.compile(r'\bprevious\s*=\s*"(?P<predicate>[^"]*)"')
_IDENTIFIER_TOKEN = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_]*)'
_IN_LIST_PREDICATE_RE = re.compile(rf"^\s*(?P<column>{_IDENTIFIER_TOKEN})\s+IN\s*\((?P<values>.*)\)\s*$", re.IGNORECASE | re.DOTALL)
_EXPAND_VALIDATE_CONSTRAINT_RE = re.compile(
    rf"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?(?:(?P<schema>{_IDENTIFIER_TOKEN})\s*\.\s*)?(?P<table>{_IDENTIFIER_TOKEN})\s+"
    rf"VALIDATE\s+CONSTRAINT\s+(?P<constraint>{_IDENTIFIER_TOKEN})\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)

#: First significant keyword a statement declared ``data-only`` must start with.
_DML_FIRST_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "WITH", "SELECT", "MERGE"})

#: Recorded operation name for raw SQL run directly on the bind
#: (``op.get_bind().execute(...)`` / ``.exec_driver_sql(...)``).
_BIND_EXECUTE = "bind.execute"

#: Contraction tokens rejected inside SQL declared ``data-only`` or
#: ``additive-sql``. ``CREATE OR REPLACE`` counts as contraction: it replaces
#: behaviour a still-running previous release may call. This is a cheap
#: consistency check on the author's declaration, not a parser.
_CONTRACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bDROP\s+(?:TABLE|INDEX|COLUMN|CONSTRAINT|SCHEMA|SEQUENCE|POLICY|TRIGGER|VIEW|FUNCTION|TYPE|EXTENSION)\b", re.IGNORECASE),
    re.compile(r"\bRENAME\b", re.IGNORECASE),
    re.compile(r"\bSET\s+NOT\s+NULL\b", re.IGNORECASE),
    re.compile(r"\bALTER\s+COLUMN\b[^;]*?\bTYPE\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"\bTRUNCATE\b", re.IGNORECASE),
    re.compile(r"\bCREATE\s+OR\s+REPLACE\b", re.IGNORECASE),
)

#: Server-side defaults that are volatile (or carry state) still rewrite the
#: table for every existing row. Stable functions and literals do not.
_VOLATILE_DEFAULT_RE = re.compile(
    r"\b(?:gen_random_uuid|uuid_generate_v4|random|clock_timestamp|statement_timestamp|transaction_timestamp|timeofday|nextval|currval|setval)\s*\(",
    re.IGNORECASE,
)
#: A ``::type`` cast applied to an otherwise literal/stable default is still
#: stable (``'{}'::jsonb``, ``0::bigint``). Allow one or more trailing casts,
#: including multi-word and parameterised type names (``timestamp with time
#: zone``, ``numeric(10,2)``).
_TYPE_CAST = r"::\s*[A-Za-z_][A-Za-z0-9_.]*(?:\s+[A-Za-z_][A-Za-z0-9_.]*)*(?:\s*\([^)]*\))?(?:\s*\[\s*\])?"
_NON_VOLATILE_DEFAULT_RE = re.compile(
    r"^(?:true|false|null|-?\d+(?:\.\d+)?|current_timestamp(?:\(\d+\))?|current_date|current_time(?:\(\d+\))?|now\(\)|'.*')"
    r"(?:" + _TYPE_CAST + r")*$",
    re.IGNORECASE | re.DOTALL,
)
_NULL_DEFAULT_RE = re.compile(r"^null(?:\s*::.*)?$", re.IGNORECASE | re.DOTALL)


# ---------------------------------------------------------------------------
# Recording stand-in for ``alembic.op``
# ---------------------------------------------------------------------------
class _FakeDialect:
    name = "postgresql"


class _FakeResult:
    def all(self) -> list[Any]:
        return []

    def fetchall(self) -> list[Any]:
        return []

    def scalar(self) -> None:
        return None

    def scalar_one(self) -> int:
        return 0


class _FakeBind:
    """Enough of a connection for a migration that branches on the dialect.

    Migrations such as 0367/0370 call ``op.get_bind()`` to skip on SQLite or to
    read in keyset batches. Returning an empty result makes a batch loop
    terminate immediately while still letting the classifier see the ``op.*``
    calls around it.

    SQL run directly on the bind is captured and held to the same annotation
    rule as ``op.execute``: otherwise a migration could run raw DDL through
    ``op.get_bind().execute(...)`` and bypass the operation-object classifier
    entirely.
    """

    dialect = _FakeDialect()

    def __init__(self, recorder: _OpRecorder) -> None:
        self._recorder = recorder

    def execute(self, *args: Any, **kwargs: Any) -> _FakeResult:
        """Capture SQL run through ``op.get_bind().execute(...)``."""
        self._recorder.capture(_BIND_EXECUTE, args, kwargs, depth=2)
        return _FakeResult()

    # ``op.get_bind().exec_driver_sql(...)`` reaches the same raw-SQL sink as
    # ``execute``; alias it so both entry points are captured identically.
    exec_driver_sql = execute


class _OpRecorder:
    """Records each ``op.*`` call, capturing the caller's source location."""

    def __init__(self) -> None:
        self.ops: list[RecordedOp] = []

    def capture(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any], depth: int) -> None:
        """Record one operation, attributing it to the migration frame at *depth*."""
        frame = sys._getframe(depth)
        self.ops.append(RecordedOp(name, args, kwargs, frame.f_lineno, frame.f_code.co_filename))

    def __getattr__(self, name: str) -> Any:
        if name == "f":
            # op.f("name") returns the name unchanged so it can be used inline.
            return lambda *args, **_kwargs: args[0] if args else None
        if name == "inline_literal":
            return lambda value, *_args, **_kwargs: value
        if name == "get_bind":
            return lambda *_args, **_kwargs: _FakeBind(self)

        def _record(*args: Any, **kwargs: Any) -> None:
            self.capture(name, args, kwargs, depth=2)

        return _record


def _sql_text(value: Any) -> str | None:
    """Extract the SQL string from a raw string or a ``sa.text`` clause."""
    if isinstance(value, str):
        return value
    text = getattr(value, "text", None)
    if isinstance(text, str):
        return text
    return None


def _first_keyword(sql: str) -> str:
    """First significant SQL keyword, with comments removed."""
    match = re.match(r"\s*([A-Za-z_]+)", _strip_sql_comments(sql))
    return match.group(1).upper() if match else ""


_DOLLAR_QUOTE_RE = re.compile(r"\$\w*\$", re.ASCII)


def _skip_nested_block_comment(sql: str, i: int) -> int:
    """Return the index after a (possibly nested) block comment, or -1 if unterminated."""
    length = len(sql)
    depth = 1
    j = i + 2
    while j < length and depth:
        if sql.startswith("/*", j):
            depth += 1
            j += 2
        elif sql.startswith("*/", j):
            depth -= 1
            j += 2
        else:
            j += 1
    return j if depth == 0 else -1


def _is_escape_string_start(sql: str, i: int) -> bool:
    """Whether ``E'`` at *i* opens a PostgreSQL escape string literal."""
    if sql[i] not in ("E", "e"):
        return False
    if i + 1 >= len(sql) or sql[i + 1] != "'":
        return False
    if i == 0:
        return True
    previous = sql[i - 1]
    return not (previous.isalnum() or previous in "_$")


def _copy_quoted_literal(sql: str, i: int, out: list[str], *, backslash_escapes: bool = False) -> int:
    """Copy one single- or double-quoted literal, returning the next index."""
    quote = sql[i]
    out.append(quote)
    i += 1
    length = len(sql)
    while i < length:
        char = sql[i]
        if backslash_escapes and char == "\\":
            out.append(char)
            if i + 1 < length:
                out.append(sql[i + 1])
                i += 2
            else:
                i += 1
            continue
        out.append(char)
        if char == quote:
            if i + 1 < length and sql[i + 1] == quote:
                out.append(sql[i + 1])
                i += 2
                continue
            i += 1
            break
        i += 1
    return i


def _copy_dollar_quoted(sql: str, i: int, out: list[str], dollar: re.Match[str]) -> int:
    """Copy one dollar-quoted block, returning the next index."""
    tag = dollar.group(0)
    end = sql.find(tag, dollar.end())
    if end == -1:
        out.append(sql[i:])
        return len(sql)
    out.append(sql[i : end + len(tag)])
    return end + len(tag)


def _strip_line_comment(sql: str, i: int, out: list[str]) -> int:
    """Replace one line comment with a space; return the next index."""
    end = sql.find("\n", i)
    if end == -1:
        return len(sql)
    out.append(" ")
    return end + 1


def _strip_block_comment(sql: str, i: int, out: list[str]) -> int:
    """Replace one block comment with a space; return the next index."""
    end = _skip_nested_block_comment(sql, i)
    if end == -1:
        return len(sql)
    out.append(" ")
    return end


def _strip_sql_comments(sql: str) -> str:
    """Remove SQL line and block comments outside quoted literals."""
    out: list[str] = []
    i = 0
    length = len(sql)
    while i < length:
        char = sql[i]
        if char in ("E", "e") and _is_escape_string_start(sql, i):
            out.append(char)
            i = _copy_quoted_literal(sql, i + 1, out, backslash_escapes=True)
            continue
        if char in ("'", '"'):
            i = _copy_quoted_literal(sql, i, out)
            continue
        dollar = _DOLLAR_QUOTE_RE.match(sql, i)
        if dollar is not None:
            i = _copy_dollar_quoted(sql, i, out, dollar)
            continue
        if sql.startswith("--", i):
            i = _strip_line_comment(sql, i, out)
            continue
        if sql.startswith("/*", i):
            i = _strip_block_comment(sql, i, out)
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _consume_quoted(sql: str, i: int, terminator: str, buffer: list[str]) -> tuple[int, str | None]:
    """Consume one step inside a quoted segment, returning the next index.

    Handles single/double quotes (with doubled-quote escapes) and
    dollar-quoted blocks. Returns the terminator still open, or ``None`` once
    the segment closes.
    """
    if terminator == "E'":
        return _consume_escape_quoted(sql, i, buffer)
    return _consume_delimited_quoted(sql, i, terminator, buffer)


def _consume_escape_quoted(sql: str, i: int, buffer: list[str]) -> tuple[int, str | None]:
    char = sql[i]
    buffer.append(char)
    if char == "\\":
        if i + 1 < len(sql):
            buffer.append(sql[i + 1])
            return i + 2, "E'"
        return i + 1, "E'"
    if char != "'":
        return i + 1, "E'"
    if i + 1 < len(sql) and sql[i + 1] == "'":
        buffer.append(sql[i + 1])
        return i + 2, "E'"
    return i + 1, None


def _consume_delimited_quoted(sql: str, i: int, terminator: str, buffer: list[str]) -> tuple[int, str | None]:
    char = sql[i]
    buffer.append(char)
    if terminator in ("'", '"'):
        if char != terminator:
            return i + 1, terminator
        if i + 1 < len(sql) and sql[i + 1] == terminator:
            buffer.append(sql[i + 1])
            return i + 2, terminator
        return i + 1, None
    if sql.startswith(terminator, i):
        buffer.extend(terminator[1:])
        return i + len(terminator), None
    return i + 1, terminator


def _skip_line_comment(sql: str, i: int, buffer: list[str]) -> int:
    end = sql.find("\n", i)
    if end == -1:
        buffer.append(sql[i:])
        return len(sql)
    buffer.append(sql[i : end + 1])
    return end + 1


def _skip_block_comment(sql: str, i: int, buffer: list[str]) -> int:
    end = _skip_nested_block_comment(sql, i)
    if end == -1:
        buffer.append(sql[i:])
        return len(sql)
    buffer.append(sql[i:end])
    return end


def _unquoted_step(sql: str, i: int, buffer: list[str]) -> tuple[int, str | None, bool]:
    """Handle one char outside a quoted segment.

    Returns ``(next_index, opened_terminator, statement_ended)``.
    """
    char = sql[i]
    if char in ("E", "e") and _is_escape_string_start(sql, i):
        buffer.append(char)
        buffer.append("'")
        return i + 2, "E'", False
    if char in ("'", '"'):
        buffer.append(char)
        return i + 1, char, False
    dollar = _DOLLAR_QUOTE_RE.match(sql, i)
    if dollar is not None:
        buffer.append(dollar.group(0))
        return dollar.end(), dollar.group(0), False
    if sql.startswith("--", i):
        return _skip_line_comment(sql, i, buffer), None, False
    if sql.startswith("/*", i):
        return _skip_block_comment(sql, i, buffer), None, False
    if char == ";":
        return i + 1, None, True
    buffer.append(char)
    return i + 1, None, False


def _split_sql_statements(sql: str) -> list[str]:
    """Split *sql* on top-level semicolons, ignoring quotes and comments.

    A data-only declaration may legitimately batch several DML statements, so
    the gate classifies every statement rather than only the fragment before the
    first semicolon. Semicolons inside single/double quotes, PostgreSQL ``E''``
    escape strings, ``$$``-quoted blocks, line comments and block comments do
    not split.
    """
    statements: list[str] = []
    buffer: list[str] = []
    i = 0
    length = len(sql)
    terminator: str | None = None
    while i < length:
        if terminator is not None:
            i, terminator = _consume_quoted(sql, i, terminator, buffer)
            continue
        i, terminator, ended = _unquoted_step(sql, i, buffer)
        if ended:
            statements.append("".join(buffer))
            buffer = []
    statements.append("".join(buffer))
    return [statement for statement in statements if _first_keyword(statement)]


def _annotation_match_for(filename: str, lineno: int, cache: dict[str, list[str]]) -> re.Match[str] | None:
    lines = cache.get(filename)
    if lines is None:
        try:
            lines = Path(filename).read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        cache[filename] = lines

    idx = lineno - 1
    if 0 <= idx < len(lines):
        match = _ANNOTATION_RE.search(lines[idx])
        if match:
            return match

    probe = idx - 1
    while 0 <= probe < len(lines):
        stripped = lines[probe].strip()
        if not stripped or not stripped.startswith("#"):
            break
        match = _ANNOTATION_RE.search(lines[probe])
        if match:
            return match
        probe -= 1
    return None


def _annotation_for(filename: str, lineno: int, cache: dict[str, list[str]]) -> str | None:
    match = _annotation_match_for(filename, lineno, cache)
    return match.group(1) if match is not None else None


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def _is_created_table(table: Any, created_tables: set[str]) -> bool:
    return isinstance(table, str) and _normalize_table_name(table) in created_tables


def _classify_add_column(op: RecordedOp, created_tables: set[str]) -> Violation | None:
    table = op.args[0] if op.args and isinstance(op.args[0], str) else op.kwargs.get("table_name")
    column = op.args[1] if len(op.args) > 1 else op.kwargs.get("column")
    if column is None:
        return _unresolved(op, "add_column has no column argument")
    nullable = getattr(column, "nullable", True)
    server_default = getattr(column, "server_default", None)
    if nullable is not True and not _is_created_table(table, created_tables) and server_default is None:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_column",
            detail="adds a NOT NULL column with no server default to an existing table; the previous release cannot insert without it and existing rows have no value",
            remedy="add the column nullable (or with a constant server default), backfill in bounded batches, and add NOT NULL in a later release",
            lineno=op.lineno,
        )
    if server_default is None:
        return None
    return _classify_add_column_default(op, table, nullable is not True and not _is_created_table(table, created_tables), server_default)


def _classify_add_column_default(
    op: RecordedOp,
    table: str | None,
    not_null_existing: bool,
    server_default: object,
) -> Violation | None:
    raw_default = getattr(server_default, "arg", server_default)
    default_sql = _sql_text(raw_default) if not isinstance(raw_default, str) else raw_default
    if default_sql is None:
        default_sql = str(raw_default)
    if not_null_existing and _NULL_DEFAULT_RE.match(default_sql.strip()):
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_column",
            detail="adds a NOT NULL column with a NULL server default to an existing table; inserts still have no value",
            remedy="add the column nullable, backfill in bounded batches, and add NOT NULL in a later release",
            lineno=op.lineno,
        )
    if _VOLATILE_DEFAULT_RE.search(default_sql):
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_column",
            detail=f"server_default {default_sql!r} is volatile, so PostgreSQL rewrites the table for every existing row",
            remedy="add the column with no default, backfill in bounded batches, then set the default in a later release",
            lineno=op.lineno,
        )
    if not _NON_VOLATILE_DEFAULT_RE.match(default_sql.strip()):
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_column",
            detail=f"server_default {default_sql!r} cannot be resolved as constant or non-volatile",
            remedy="use a literal or a stable function, or move the default into a later release",
            lineno=op.lineno,
        )
    return None


def _classify_create_index(op: RecordedOp, created_tables: set[str], revision: str) -> Violation | None:
    table = op.args[1] if len(op.args) > 1 else op.kwargs.get("table_name")
    concurrently = op.kwargs.get("postgresql_concurrently") is True
    if concurrently or _is_created_table(table, created_tables):
        return None
    if not isinstance(table, str) or not table.strip():
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="create_index",
            detail="create_index has no resolvable table name",
            remedy="name the table the index is built on",
            lineno=op.lineno,
        )
    if blocking_index_acceptance_rationale(revision) is not None:
        return None
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation="create_index",
        detail=f"non-concurrent index on existing table {table!r} blocks writes for the duration of the build",
        remedy="build it CONCURRENTLY (postgresql_concurrently=True), or move it to a later release",
        lineno=op.lineno,
    )


def _classify_create_constraint(op: RecordedOp, created_tables: set[str]) -> Violation | None:
    table = op.args[1] if len(op.args) > 1 and isinstance(op.args[1], str) else op.kwargs.get("source_table")
    if op.kwargs.get("postgresql_not_valid") is True or _is_created_table(table, created_tables):
        return None
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation=op.name,
        detail="constraint is added as immediately valid, so PostgreSQL scans the whole table under a lock",
        remedy="add it NOT VALID (postgresql_not_valid=True) and VALIDATE it in a separate annotated statement",
        lineno=op.lineno,
    )


_CREATE_INDEX_NAME_RE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[A-Z_][\w$.]*)",
    re.IGNORECASE,
)
_DROP_INDEX_NAME_RE = re.compile(
    r"\bDROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(?P<name>[A-Z_][\w$.]*)",
    re.IGNORECASE,
)


def _index_name_key(raw: str) -> str:
    return raw.rsplit(".", maxsplit=1)[-1].strip('"').lower()


def _sql_texts_of(ops: list[RecordedOp]) -> list[str]:
    texts: list[str] = []
    for op in ops:
        if op.name not in {"execute", _BIND_EXECUTE} or not op.args:
            continue
        sql = _sql_text(op.args[0])
        if sql is not None:
            texts.append(sql)
    return texts


def _recreated_index_names(ops: list[RecordedOp]) -> set[str]:
    names: set[str] = set()
    for op in ops:
        if op.name == "create_index":
            raw = op.args[0] if op.args and isinstance(op.args[0], str) else op.kwargs.get("index_name")
            if isinstance(raw, str):
                names.add(_index_name_key(raw))
    for sql in _sql_texts_of(ops):
        for match in _CREATE_INDEX_NAME_RE.finditer(sql):
            names.add(_index_name_key(match.group("name")))
    return names


def _dropped_index_name(op: RecordedOp) -> str | None:
    if op.name != "drop_index":
        return None
    raw = op.args[0] if op.args and isinstance(op.args[0], str) else op.kwargs.get("index_name")
    return _index_name_key(raw) if isinstance(raw, str) else None


def _statement_replaces_recreated_index(statement: str, recreated_index_names: set[str]) -> bool:
    """Whether one statement is a DROP/CREATE INDEX for a recreated index."""
    stripped = _strip_sql_comments(statement).strip()
    if not stripped:
        return True
    drop = _DROP_INDEX_NAME_RE.match(stripped)
    if drop is not None:
        if _index_name_key(drop.group("name")) not in recreated_index_names:
            return False
        return "," not in stripped[drop.end() :]
    if _CREATE_INDEX_HEAD_RE.match(stripped) is None:
        return False
    create = _CREATE_INDEX_NAME_RE.match(stripped)
    if create is None:
        return False
    return _index_name_key(create.group("name")) in recreated_index_names


def _contractions_are_drop_index(sql: str) -> bool:
    found = False
    for pattern in _CONTRACTION_PATTERNS:
        for match in pattern.finditer(sql):
            token = " ".join(match.group(0).split()).upper()
            if token != "DROP INDEX":
                return False
            found = True
    return found


def _single_index_drop_matches(sql: str) -> list[re.Match[str]] | None:
    drop_matches = list(_DROP_INDEX_NAME_RE.finditer(sql))
    if not drop_matches:
        return None
    for match in drop_matches:
        tail = sql[match.end() :]
        statement_end = tail.find(";")
        if statement_end != -1:
            tail = tail[:statement_end]
        if "," in tail:
            return None
    return drop_matches


def _execute_only_replaces_indexes(sql: str, recreated_index_names: set[str]) -> bool:
    if not recreated_index_names or not _contractions_are_drop_index(sql):
        return False
    drop_matches = _single_index_drop_matches(sql)
    if drop_matches is None:
        return False
    for match in drop_matches:
        if _index_name_key(match.group("name")) not in recreated_index_names:
            return False
    statements = _split_sql_statements(sql)
    if not statements:
        return False
    return all(_statement_replaces_recreated_index(statement, recreated_index_names) for statement in statements)


def _find_contraction(sql: str) -> str | None:
    """Return the first contraction token in *sql*, or ``None``."""
    for pattern in _CONTRACTION_PATTERNS:
        match = pattern.search(sql)
        if match:
            return match.group(0)
    return None


def _data_only_violation(op: RecordedOp, label: str, sql: str) -> Violation | None:
    """Reject a ``data-only`` declaration that is not wholly bounded DML.

    The data-only declaration must hold for the WHOLE text: a leading DML
    keyword followed by trailing DDL (a batch migration) is not data-only.
    """
    contraction = _find_contraction(sql)
    if contraction is not None:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail=f"declared data-only but contains contraction token {contraction!r}",
            remedy="a data-only backfill must not contract the schema; move the contraction to a later release behind a declared upgrade stop",
            lineno=op.lineno,
        )
    statements = _split_sql_statements(sql)
    if not statements:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail="declared data-only but the text has no resolvable statement",
            remedy="remove the empty or comment-only op.execute, or declare it additive-sql if it carries additive DDL",
            lineno=op.lineno,
        )
    for statement in statements:
        keyword = _first_keyword(statement)
        if keyword not in _DML_FIRST_KEYWORDS:
            return Violation(
                path=Path(op.filename).name,
                revision="",
                operation=label,
                detail=f"declared data-only but a statement starts with {keyword or '<empty>'!r}, which is not DML",
                remedy="every statement in a data-only op.execute must be DML; declare it `additive-sql` if it is additive DDL/DCL, or remove the DDL from a data-only backfill",
                lineno=op.lineno,
            )
    return None


def _classify_execute(
    op: RecordedOp,
    created_tables: set[str],
    annotation_cache: dict[str, list[str]],
    revision: str,
    recreated_index_names: set[str] | None = None,
    replaced_index_names: set[str] | None = None,
) -> Violation | None:
    """Classify an ``op.execute`` / bind execute statement.

    Annotated additive SQL is checked for contraction tokens, for an
    unresolved ``DO``/``EXECUTE`` block, for a raw non-concurrent
    ``CREATE INDEX`` / ``CREATE UNIQUE INDEX`` on a table the migration does not
    itself create, and for an immediately-valid ``ADD CONSTRAINT`` on an
    existing table; a justified plain index build needs a declared acceptance
    for the migration revision. A same-name index replacement, a raw drop
    recreated by the same migration or a raw create rebuilding an index dropped
    by the same migration, is permitted.
    """
    label = "op.execute" if op.name == "execute" else op.name
    raw = op.args[0] if op.args else op.kwargs.get("sqltext")
    sql = _sql_text(raw)
    if sql is None:
        return _unresolved(op, "op.execute argument is not a resolvable SQL string")

    annotation = _annotation_for(op.filename, op.lineno, annotation_cache)
    if annotation is None:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail="raw SQL with no classification; the gate cannot decide whether it is additive and fails closed",
            remedy="add `# migration-gate: data-only` or `# migration-gate: additive-sql` on the call line or the comment directly above it",
            lineno=op.lineno,
        )

    if annotation == "expand-check":
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail="expand-check is only valid on drop_constraint paired with a provably wider IN-list NOT VALID check and a later VALIDATE CONSTRAINT",
            remedy="pair the drop_constraint with a same-name NOT VALID create_check_constraint that widens the previous IN-list and validate it on the same table and constraint",
            lineno=op.lineno,
        )

    if annotation == "data-only":
        return _data_only_violation(op, label, sql)

    contraction = _find_contraction(sql)
    if contraction is not None:
        if recreated_index_names and _execute_only_replaces_indexes(sql, recreated_index_names):
            return None
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail=f"declared additive-sql but contains contraction token {contraction!r}",
            remedy="contraction belongs to a later release behind a declared upgrade stop; remove it from the pre-deploy path",
            lineno=op.lineno,
        )
    return _classify_execute_statements(op, sql, created_tables, revision, replaced_index_names)


def _raw_created_tables(sql: str) -> set[str]:
    tables: set[str] = set()
    for statement in _split_sql_statements(sql):
        parsed = _parse_create_table(_strip_sql_comments(statement).strip())
        if parsed is None:
            continue
        table, if_not_exists = parsed
        if not if_not_exists:
            tables.add(table)
    return tables


_UNRESOLVED_INDEX_HEAD_RE = re.compile(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\b", re.IGNORECASE)


def _raw_create_outcome(stripped: str, tables: set[str]) -> tuple[str | None, bool]:
    """Classify one stripped CREATE statement for the raw blocking-index scan.

    Returns ``(blocking_table, unresolved)``. A ``CREATE TABLE`` without
    ``IF NOT EXISTS`` is added to *tables* so a later index in the same text is
    treated as new; it yields no index outcome.
    """
    table_match = _parse_create_table(stripped)
    if table_match is not None:
        created_table, if_not_exists = table_match
        if not if_not_exists:
            tables.add(created_table)
        return None, False
    parsed = _parse_create_index(stripped)
    if parsed is None:
        return None, _UNRESOLVED_INDEX_HEAD_RE.match(stripped) is not None
    concurrent, index_table = parsed
    if concurrent:
        return None, False
    if index_table is None:
        return None, True
    if index_table in tables:
        return None, False
    return index_table, False


def _creates_replaced_index(stripped: str, replaced_index_names: set[str]) -> bool:
    match = _CREATE_INDEX_NAME_RE.match(stripped)
    return match is not None and _index_name_key(match.group("name")) in replaced_index_names


def _raw_blocking_index(
    sql: str,
    created_tables: set[str],
    replaced_index_names: set[str] | None = None,
) -> tuple[bool, str | None]:
    """Find a raw non-concurrent index build on an existing table in *sql*.

    Returns ``(found, table)``; *table* is ``None`` when a CREATE INDEX target
    could not be resolved. Raw ``CREATE TABLE`` statements without
    ``IF NOT EXISTS`` in the text are treated as new tables for a later index in
    the same text without mutating the caller's set. A same-name replacement of
    an index dropped by the same migration is not blocking.
    """
    tables = set(created_tables)
    blocking_table: str | None = None
    unresolved = False
    for statement in _split_sql_statements(sql):
        stripped = _strip_sql_comments(statement).strip()
        if _first_keyword(stripped) != "CREATE":
            continue
        if replaced_index_names and _creates_replaced_index(stripped, replaced_index_names):
            continue
        blocking, statement_unresolved = _raw_create_outcome(stripped, tables)
        if statement_unresolved:
            unresolved = True
        elif blocking is not None and blocking_table is None:
            blocking_table = blocking
    if unresolved:
        return True, None
    if blocking_table is not None:
        return True, blocking_table
    return False, None


def _register_created_table(stripped: str, tables: set[str]) -> None:
    table_match = _parse_create_table(stripped)
    if table_match is not None and not table_match[1]:
        tables.add(table_match[0])


def _alter_table_target(stripped: str) -> tuple[str, list[str]] | None:
    alter_match = _ALTER_TABLE_RE.match(stripped)
    if alter_match is None:
        return None
    table = _normalize_table_name(alter_match.group("table"))
    actions = _split_alter_table_actions(stripped[alter_match.end() :].strip())
    return table, actions


def _action_adds_blocking_constraint(action: str) -> bool:
    add_constraint = _ADD_CONSTRAINT_RE.match(action)
    if add_constraint is None:
        return False
    return not _constraint_add_is_additive(add_constraint.group("rest"))


def _raw_blocking_constraint(sql: str, created_tables: set[str]) -> tuple[bool, str | None]:
    """Find an immediately-valid ADD CONSTRAINT on an existing table in *sql*.

    ``NOT VALID`` constraints and constraints on a table created in the same
    text or migration are additive, as are ``USING INDEX`` adoptions (which
    attach an existing index without scanning the table).
    """
    tables = set(created_tables)
    blocking_table: str | None = None
    for statement in _split_sql_statements(sql):
        stripped = _strip_sql_comments(statement).strip()
        first = _first_keyword(stripped)
        if first == "CREATE":
            _register_created_table(stripped, tables)
            continue
        if first != "ALTER":
            continue
        located = _alter_table_target(stripped)
        if located is None:
            continue
        table, actions = located
        if table in tables:
            continue
        if blocking_table is None and any(_action_adds_blocking_constraint(action) for action in actions):
            blocking_table = table
    return blocking_table is not None, blocking_table


#: DDL/DCL/utility operations forbidden in the executable code of every DO
#: body, whether or not the body also contains a dynamic EXECUTE. Plain DML
#: (INSERT/UPDATE/DELETE/MERGE) and read-only queries stay allowed so stamp,
#: backfill and diagnostic DO blocks remain resolvable. Quoted literals and
#: comments are blanked before this runs, so keywords inside them are ignored.
_DO_IDENTIFIER = r"[A-Za-z0-9_$]+(?:\s*\.\s*[A-Za-z0-9_$]+)*"
_DO_LOCK_TARGET = rf"{_DO_IDENTIFIER}(?:\s*\*)?"
_DO_LOCK_TARGET_LIST = rf"{_DO_LOCK_TARGET}(?:\s*,\s*{_DO_LOCK_TARGET})*"
_DO_FORBIDDEN_BODY_RE = re.compile(
    r"\b(?:CREATE|ALTER|DROP|TRUNCATE|RENAME|GRANT|REVOKE|COPY|CALL|VACUUM|REINDEX|"
    r"REFRESH\s+MATERIALIZED\s+VIEW|SECURITY\s+LABEL|COMMENT\s+ON|REASSIGN\s+OWNED|"
    r"IMPORT\s+FOREIGN\s+SCHEMA|"
    r"SET\s+(?:(?:SESSION|LOCAL)\s+)?ROLE|"
    r"SET\s+(?:(?:SESSION|LOCAL)\s+)?SESSION\s+AUTHORIZATION|"
    r"RESET\s+(?:ROLE|SESSION\s+AUTHORIZATION)|"
    r"CLUSTER|"
    rf"LOCK\s+(?:TABLE\b|(?:ONLY\s+)?{_DO_LOCK_TARGET_LIST}(?=\s*(?:IN\b|NOWAIT\b|;|$)))|"
    r"ANALY[SZ]E|LOAD)(?!\w)",
    re.IGNORECASE,
)
#: A ``LOCK`` command can only start a PL/pgSQL statement, but PostgreSQL
#: accepts many relation-list spellings (``TABLE``, per-element ``ONLY``,
#: ``ONLY (name)``, ``*``, comma-separated lists). Match ``LOCK`` at a
#: statement boundary instead of enumerating that grammar, so every valid
#: ``LOCK`` form is rejected while a ``lock`` column/table read after SELECT,
#: FROM, WHERE or SET stays allowed. Conservative: a variable or column named
#: ``lock`` at a statement boundary fails closed.
_DO_FORBIDDEN_LOCK_RE = re.compile(
    r"(?:^|;|\b(?:BEGIN|THEN|ELSE|LOOP|EXCEPTION)\b)\s*LOCK\b",
    re.IGNORECASE,
)
_DO_OWNER_IDENTIFIER = r'(?:[A-Za-z0-9_$]+|"(?:[^"]|"")*")'
_DO_OWNER_OBJECT = rf"{_DO_OWNER_IDENTIFIER}(?:\s*\.\s*{_DO_OWNER_IDENTIFIER})*"
_DO_OWNER_ROLE = rf"(?:{_DO_OWNER_IDENTIFIER}|CURRENT_USER|CURRENT_ROLE|SESSION_USER)"
_SAFE_DO_EXECUTE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:GRANT|REVOKE)\s+\S[\s\S]*", re.IGNORECASE),
    re.compile(
        r"ALTER\s+(?:TABLE|FUNCTION|SEQUENCE|TYPE|SCHEMA|VIEW|MATERIALIZED\s+VIEW)\s+"
        r"(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?"
        rf"{_DO_OWNER_OBJECT}"
        r"\s*(?:\([^()]*\))?\s+"
        rf"OWNER\s+TO\s+{_DO_OWNER_ROLE}",
        re.IGNORECASE,
    ),
    re.compile(r"ALTER\s+DEFAULT\s+PRIVILEGES\b[\s\S]*\bGRANT\s+\S[\s\S]*", re.IGNORECASE),
)


_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_HEX_DIGIT_RE = re.compile(r"[0-9A-Fa-f]+")
_OCTAL_DIGITS = frozenset("01234567")


def _decode_octal_escape(sql: str, i: int) -> tuple[str, int]:
    j = i + 1
    while j < len(sql) and j < i + 4 and sql[j] in _OCTAL_DIGITS:
        j += 1
    return chr(int(sql[i + 1 : j], 8) & 0xFF), j


def _decode_hex_escape(sql: str, i: int) -> tuple[str, int]:
    j = i + 2
    while j < len(sql) and j < i + 4 and sql[j] in _HEX_DIGITS:
        j += 1
    if j == i + 2:
        return "x", i + 2
    return chr(int(sql[i + 2 : j], 16)), j


def _decode_unicode_escape(sql: str, i: int) -> tuple[str, int]:
    marker = sql[i + 1]
    width = 4 if marker == "u" else 8
    digits = sql[i + 2 : i + 2 + width]
    if len(digits) == width and _HEX_DIGIT_RE.fullmatch(digits) is not None:
        code = int(digits, 16)
        if code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
            return chr(code), i + 2 + width
    return marker, i + 2


def _decode_escape_sequence(sql: str, i: int) -> tuple[str, int]:
    """Decode one backslash escape in a PostgreSQL ``E''`` string, from *i*.

    Mirrors PostgreSQL's escape-string lexer (``\\xHH``, ``\\ooo``,
    ``\\uXXXX``, ``\\UXXXXXXXX`` and ``\\<char>`` simple escapes) so the
    classifier inspects the same text PostgreSQL executes.
    """
    if i + 1 >= len(sql):
        return "", len(sql)
    nxt = sql[i + 1]
    if nxt in _SIMPLE_ESCAPES:
        return _SIMPLE_ESCAPES[nxt], i + 2
    if nxt in _OCTAL_DIGITS:
        return _decode_octal_escape(sql, i)
    if nxt == "x":
        return _decode_hex_escape(sql, i)
    if nxt in ("u", "U"):
        return _decode_unicode_escape(sql, i)
    return nxt, i + 2


def _read_single_quoted(sql: str, i: int, backslash: bool) -> tuple[str, int] | None:
    characters: list[str] = []
    length = len(sql)
    while i < length:
        char = sql[i]
        if backslash and char == "\\":
            decoded, i = _decode_escape_sequence(sql, i)
            characters.append(decoded)
            continue
        if char != "'":
            characters.append(char)
            i += 1
            continue
        if i + 1 < length and sql[i + 1] == "'":
            characters.append("'")
            i += 2
            continue
        return "".join(characters), i + 1
    return None


def _read_quoted_content(sql: str, i: int) -> tuple[str, int] | None:
    """Read a quoted or dollar-quoted literal at *i*; return its content and next index."""
    if i >= len(sql):
        return None
    backslash = False
    if sql[i] in ("E", "e") and _is_escape_string_start(sql, i):
        backslash = True
        i += 1
    if sql[i] == "'":
        return _read_single_quoted(sql, i + 1, backslash)
    dollar = _DOLLAR_QUOTE_RE.match(sql, i)
    if dollar is None:
        return None
    tag = dollar.group(0)
    end = sql.find(tag, dollar.end())
    if end == -1:
        return None
    return sql[dollar.end() : end], end + len(tag)


def _extract_do_body(statement: str) -> str | None:
    """Extract the code body from a ``DO`` statement, or ``None`` if none resolves."""
    after_do = re.match(r"DO\b", statement, re.IGNORECASE)
    if after_do is None:
        return None
    index = after_do.end()
    while index < len(statement) and statement[index].isspace():
        index += 1
    language = re.match(r"LANGUAGE\s+\S+\s*", statement[index:], re.IGNORECASE)
    if language is not None:
        index += language.end()
    if index >= len(statement):
        return None
    if statement[index] == "'" or statement[index] == "$" or _is_escape_string_start(statement, index):
        parsed = _read_quoted_content(statement, index)
        if parsed is not None:
            return parsed[0]
    return None


def _skip_sql_whitespace(sql: str, index: int) -> int:
    while index < len(sql) and sql[index].isspace():
        index += 1
    return index


def _consume_execute_terminator(sql: str, index: int) -> int:
    """Return the index after optional whitespace and one ``;``, or ``-1`` on trailing junk."""
    index = _skip_sql_whitespace(sql, index)
    if index >= len(sql):
        return index
    if sql[index] != ";":
        return -1
    return index + 1


def _safe_execute_statement(content: str) -> bool:
    """Whether an EXECUTE literal is exactly one recognised additive statement.

    The literal is stripped of comments and must contain no statement separator
    at all (a multi-statement string is rejected outright), then must full-match
    an anchored safe-statement pattern. A prefix match is not enough: the whole
    string has to be the safe statement.
    """
    cleaned = _strip_sql_comments(content).strip()
    if not cleaned or ";" in cleaned:
        return False
    return any(pattern.fullmatch(cleaned) for pattern in _SAFE_DO_EXECUTE_PATTERNS)


def _skip_double_quoted_identifier(sql: str, index: int) -> int:
    """Return the index after a double-quoted identifier, or the end if unterminated."""
    index += 1
    length = len(sql)
    while index < length:
        if sql[index] == '"':
            if index + 1 < length and sql[index + 1] == '"':
                index += 2
                continue
            return index + 1
        index += 1
    return length


def _do_body_literal_end(sql: str, index: int) -> int | None:
    """Return the index after a literal starting at *index*, or ``None`` if unterminated."""
    if sql[index] == "$" and _DOLLAR_QUOTE_RE.match(sql, index) is None:
        return index + 1
    parsed = _read_quoted_content(sql, index)
    return None if parsed is None else parsed[1]


def _blank_sql_literals(sql: str) -> str:
    """Blank single/E''/dollar string literals and double-quoted identifiers.

    Keyword checks on constraint text run over the result so a quoted literal
    such as ``CHECK (note <> 'NOT VALID')`` cannot masquerade as a NOT VALID or
    USING INDEX clause.
    """
    out: list[str] = []
    i = 0
    length = len(sql)
    while i < length:
        char = sql[i]
        if char == '"':
            i = _skip_double_quoted_identifier(sql, i)
            out.append(" ")
            continue
        if char in ("'", "$") or (char in ("E", "e") and _is_escape_string_start(sql, i)):
            literal_end = _do_body_literal_end(sql, i)
            if literal_end is None:
                out.append(" ")
                break
            i = literal_end
            out.append(" ")
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _constraint_add_is_additive(rest: str) -> bool:
    """Whether an ADD CONSTRAINT tail is NOT VALID or adopts a prebuilt index."""
    scrubbed = _blank_sql_literals(rest)
    return _NOT_VALID_RE.search(scrubbed) is not None or _USING_INDEX_RE.search(scrubbed) is not None


def _consume_do_body_execute(sql: str, index: int) -> int | None:
    """Consume one ``EXECUTE <literal>`` in a DO body, or return ``None`` if unsafe."""
    literal_index = _skip_sql_whitespace(sql, index)
    if literal_index >= len(sql):
        return None
    char = sql[literal_index]
    if char not in ("'", "$") and not _is_escape_string_start(sql, literal_index):
        return None
    parsed = _read_quoted_content(sql, literal_index)
    if parsed is None:
        return None
    content, cursor = parsed
    if not _safe_execute_statement(content):
        return None
    end = _consume_execute_terminator(sql, cursor)
    return None if end == -1 else end


def _is_nested_do_statement(sql: str, index: int) -> bool:
    """Whether a ``DO`` word ending at *index* is followed by a body literal.

    A nested ``DO`` body is quoted, so the scanner would otherwise blank it and
    lose whatever DDL it hides. Such a body is treated as unresolvable.
    """
    cursor = _skip_sql_whitespace(sql, index)
    language = re.match(r"LANGUAGE\s+\S+\s*", sql[cursor:], re.IGNORECASE)
    if language is not None:
        cursor += language.end()
    if cursor >= len(sql):
        return False
    return sql[cursor] in ("'", "$") or _is_escape_string_start(sql, cursor)


def _consume_do_body_word(sql: str, index: int) -> tuple[str, int]:
    """Read a PL/pgSQL word starting at *index*, returning the word and its end."""
    end = index + 1
    length = len(sql)
    while end < length and (sql[end].isalnum() or sql[end] in "_$"):
        end += 1
    return sql[index:end], end


def _scan_do_body_word(cleaned: str, index: int, code: list[str]) -> tuple[int, bool] | None:
    word, end = _consume_do_body_word(cleaned, index)
    upper = word.upper()
    if upper == "DO":
        if _is_nested_do_statement(cleaned, end):
            return None
        code.append(word)
        return end, False
    if upper != "EXECUTE":
        code.append(word)
        return end, False
    execute_end = _consume_do_body_execute(cleaned, end)
    if execute_end is None:
        return None
    code.append(" ")
    return execute_end, True


def _scan_do_body_step(cleaned: str, index: int, code: list[str]) -> tuple[int, bool] | None:
    char = cleaned[index]
    if char == '"':
        code.append(" _q_ ")
        return _skip_double_quoted_identifier(cleaned, index), False
    if char in ("'", "$") or (char in ("E", "e") and _is_escape_string_start(cleaned, index)):
        literal_end = _do_body_literal_end(cleaned, index)
        if literal_end is None:
            return None
        code.append(" ")
        return literal_end, False
    if not (char.isalpha() or char == "_"):
        code.append(char)
        return index + 1, False
    return _scan_do_body_word(cleaned, index, code)


def _scan_do_body_code(body: str) -> tuple[str, bool] | None:
    """Scan a DO body, returning (code without literals/comments, found_execute).

    Returns ``None`` when a dynamic ``EXECUTE`` is not a single safe additive
    literal, or when the body contains a nested ``DO`` statement. Every quoted
    literal (single, ``E''``, dollar-quoted), double-quoted identifier and
    comment is blanked out of the returned code so keywords inside strings cannot
    be mistaken for executable operations.
    """
    cleaned = _strip_sql_comments(body)
    code: list[str] = []
    found_execute = False
    index = 0
    length = len(cleaned)
    while index < length:
        stepped = _scan_do_body_step(cleaned, index, code)
        if stepped is None:
            return None
        index, found = stepped
        found_execute = found_execute or found
    return "".join(code), found_execute


def _do_body_is_resolvable_additive(body: str) -> bool:
    """Whether a DO block is a resolvable additive/read-only body.

    Plain DML (stamp or backfill) and read-only diagnostics are allowed. Every
    DO body, with or without a dynamic ``EXECUTE``, is checked against the same
    forbidden DDL/DCL/utility set in executable code outside quoted literals and
    comments. A dynamic ``EXECUTE`` must additionally be a single recognised
    additive GRANT/REVOKE/OWNER statement.
    """
    scanned = _scan_do_body_code(body)
    if scanned is None:
        return False
    code, _found_execute = scanned
    if _DO_FORBIDDEN_BODY_RE.search(code) is not None:
        return False
    return _DO_FORBIDDEN_LOCK_RE.search(code) is None


def _raw_unresolved_block(sql: str) -> str | None:
    """Return the keyword of an unresolved DO/EXECUTE block in *sql*, or ``None``."""
    for statement in _split_sql_statements(sql):
        stripped = _strip_sql_comments(statement).strip()
        first = _first_keyword(stripped)
        if first == "EXECUTE":
            return "EXECUTE"
        if first == "DO":
            body = _extract_do_body(stripped)
            if body is None or not _do_body_is_resolvable_additive(body):
                return "DO"
    return None


def _classify_execute_statements(
    op: RecordedOp,
    sql: str,
    created_tables: set[str],
    revision: str,
    replaced_index_names: set[str] | None = None,
) -> Violation | None:
    unresolved_block = _raw_unresolved_block(sql)
    if unresolved_block is not None:
        label = "op.execute" if op.name == "execute" else op.name
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail=f"declared additive-sql but contains an unresolved {unresolved_block} block; the gate cannot resolve dynamic SQL",
            remedy="express the operation as recognised additive SQL the gate can classify, or move the dynamic block to a later release behind a declared upgrade stop",
            lineno=op.lineno,
        )
    found, table = _raw_blocking_index(sql, created_tables, replaced_index_names)
    if found and table is None:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="create_index",
            detail="could not resolve the table targeted by CREATE INDEX",
            remedy="name the index and table in the standard `CREATE INDEX name ON [schema.]table (columns)` form, build it CONCURRENTLY, or create the table in the same migration",
            lineno=op.lineno,
        )
    if found:
        if blocking_index_acceptance_rationale(revision) is not None:
            return None
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="create_index",
            detail=f"non-concurrent index on existing table {table!r} blocks writes for the duration of the build",
            remedy="build it CONCURRENTLY (CREATE INDEX CONCURRENTLY), create the table in the same migration, or add the migration revision and rationale to farna.migration_gate.acceptances",
            lineno=op.lineno,
        )
    blocking_constraint, constraint_table = _raw_blocking_constraint(sql, created_tables)
    if blocking_constraint:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_constraint",
            detail=f"constraint is added as immediately valid on existing table {constraint_table!r}, scanning the whole table under a lock",
            remedy="add a CHECK/FOREIGN KEY NOT VALID and VALIDATE it in a separate statement; for PRIMARY KEY/UNIQUE build a unique index CONCURRENTLY and attach it with USING INDEX, or move it to a later release",
            lineno=op.lineno,
        )
    return None


def _unresolved(op: RecordedOp, detail: str) -> Violation:
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation=op.name,
        detail=detail,
        remedy="express the change with a recognised Alembic operation, or an annotated op.execute the gate can classify",
        lineno=op.lineno,
    )


def _normalize_identifier(token: str) -> str:
    value = token.strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1].replace('""', '"')
    return value.lower()


def _constraint_identity(op: RecordedOp) -> tuple[str | None, str | None]:
    name = op.args[0] if op.args else op.kwargs.get("constraint_name")
    table = op.args[1] if len(op.args) > 1 else op.kwargs.get("table_name")
    return (
        _normalize_identifier(name) if isinstance(name, str) else None,
        _normalize_identifier(table) if isinstance(table, str) else None,
    )


def _parse_sql_literal_list(raw: str) -> frozenset[str] | None:
    index = 0
    values: set[str] = set()
    length = len(raw)
    while True:
        while index < length and raw[index].isspace():
            index += 1
        if index >= length or raw[index] != "'":
            return None
        index += 1
        characters: list[str] = []
        closed = False
        while index < length:
            character = raw[index]
            if character == "'":
                if index + 1 < length and raw[index + 1] == "'":
                    characters.append("'")
                    index += 2
                    continue
                index += 1
                closed = True
                break
            characters.append(character)
            index += 1
        if not closed:
            return None
        values.add("".join(characters))
        while index < length and raw[index].isspace():
            index += 1
        if index >= length:
            return frozenset(values)
        if raw[index] != ",":
            return None
        index += 1


def _parse_in_list_predicate(sql: str | None) -> tuple[str, frozenset[str]] | None:
    if sql is None:
        return None
    match = _IN_LIST_PREDICATE_RE.fullmatch(sql)
    if match is None:
        return None
    values = _parse_sql_literal_list(match.group("values"))
    if values is None:
        return None
    return _normalize_identifier(match.group("column")), values


def _validate_constraint_target(op: RecordedOp) -> tuple[str | None, str, str] | None:
    if op.name not in {"execute", _BIND_EXECUTE}:
        return None
    raw = op.args[0] if op.args else op.kwargs.get("sqltext")
    sql = _sql_text(raw)
    if sql is None:
        return None
    match = _EXPAND_VALIDATE_CONSTRAINT_RE.fullmatch(sql)
    if match is None:
        return None
    schema = match.group("schema")
    return (
        _normalize_identifier(schema) if schema is not None else None,
        _normalize_identifier(match.group("table")),
        _normalize_identifier(match.group("constraint")),
    )


def _matching_not_valid_create(
    name: str,
    table: str,
    remaining_ops: list[RecordedOp],
) -> tuple[int, RecordedOp] | None:
    for index, candidate in enumerate(remaining_ops):
        if candidate.name != "create_check_constraint":
            continue
        candidate_name, candidate_table = _constraint_identity(candidate)
        if candidate_name == name and candidate_table == table and candidate.kwargs.get("postgresql_not_valid") is True:
            return index, candidate
    return None


def _has_matching_validate(
    name: str,
    table: str,
    following_ops: list[RecordedOp],
) -> bool:
    target = (None, table, name)
    return any(_validate_constraint_target(candidate) == target for candidate in following_ops)


def _is_expand_check_replacement(op: RecordedOp, remaining_ops: list[RecordedOp], annotation_cache: dict[str, list[str]]) -> bool:
    if op.name != "drop_constraint" or op.kwargs.get("type_") != "check":
        return False
    match = _annotation_match_for(op.filename, op.lineno, annotation_cache)
    if match is None or match.group(1) != "expand-check":
        return False
    previous_match = _EXPAND_CHECK_PREVIOUS_RE.search(match.group("rest") or "")
    previous = _parse_in_list_predicate(previous_match.group("predicate") if previous_match is not None else None)
    if previous is None:
        return False
    name, table = _constraint_identity(op)
    if name is None or table is None:
        return False
    matched_create = _matching_not_valid_create(name, table, remaining_ops)
    if matched_create is None:
        return False
    create_index, create_op = matched_create
    condition = create_op.args[2] if len(create_op.args) > 2 else create_op.kwargs.get("condition")
    replacement = _parse_in_list_predicate(_sql_text(condition))
    if replacement is None:
        return False
    previous_column, previous_values = previous
    replacement_column, replacement_values = replacement
    if replacement_column != previous_column or not previous_values <= replacement_values:
        return False
    return _has_matching_validate(name, table, remaining_ops[create_index + 1 :])


def _created_tables_for_ops(ops: Sequence[Any]) -> set[str]:
    tables = {_normalize_table_name(str(op.args[0])) for op in ops if op.name == "create_table" and op.args and isinstance(op.args[0], str)}
    for op in ops:
        if op.name not in {"execute", _BIND_EXECUTE}:
            continue
        raw = op.args[0] if op.args else getattr(op, "kwargs", {}).get("sqltext")
        sql = _sql_text(raw)
        if sql is not None:
            tables.update(_raw_created_tables(sql))
    return tables


_CREATE_CHECK_CONSTRAINT_OP = "create_check_constraint"


def _constraint_name_key(raw: object) -> str | None:
    """Normalised constraint name from an operation argument, or ``None``."""
    if not isinstance(raw, str):
        return None
    key = raw.rsplit(".", maxsplit=1)[-1].strip().strip('"').lower()
    return key or None


def _constraint_table_key(raw: object) -> str | None:
    """Normalised table name from an operation argument, or ``None``."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    return _normalize_table_name(raw)


def _constraint_op_target(op: RecordedOp) -> tuple[str, str] | None:
    """Return normalised ``(table, constraint_name)`` for a constraint op."""
    raw_name = op.args[0] if op.args else op.kwargs.get("constraint_name")
    raw_table = op.args[1] if len(op.args) > 1 else op.kwargs.get("table_name")
    name = _constraint_name_key(raw_name)
    table = _constraint_table_key(raw_table)
    if name is None or table is None:
        return None
    return table, name


def _dropped_constraint(op: RecordedOp) -> tuple[str, str] | None:
    if op.name != "drop_constraint":
        return None
    if "type_" in op.kwargs:
        raw_type = op.kwargs.get("type_")
    elif len(op.args) > 2:
        raw_type = op.args[2]
    else:
        raw_type = None
    if not isinstance(raw_type, str) or raw_type.lower() != "check":
        return None
    return _constraint_op_target(op)


def _recreated_check_constraints(ops: list[RecordedOp]) -> set[tuple[str, str]]:
    """``(table, name)`` pairs for CHECK constraints created by *ops*."""
    targets: set[tuple[str, str]] = set()
    for op in ops:
        if op.name != _CREATE_CHECK_CONSTRAINT_OP:
            continue
        target = _constraint_op_target(op)
        if target is not None:
            targets.add(target)
    return targets


def _validated_constraints(ops: list[RecordedOp]) -> set[tuple[str, str]]:
    """``(table, name)`` pairs with an ``ALTER TABLE ... VALIDATE CONSTRAINT`` statement."""
    targets: set[tuple[str, str]] = set()
    for sql in _sql_texts_of(ops):
        for statement in _split_sql_statements(sql):
            stripped = _strip_sql_comments(statement).strip()
            match = _VALIDATE_CONSTRAINT_RE.match(stripped)
            if match is None:
                continue
            table = _normalize_table_name(match.group("table"))
            name = _normalize_table_name(match.group("name"))
            targets.add((table, name))
    return targets


def _accepted_constraint_replacement(
    op: RecordedOp,
    revision: str,
    recreated_check_constraints: set[tuple[str, str]],
    validated_constraints: set[tuple[str, str]],
) -> bool:
    """Whether *op* is an accepted atomic same-name CHECK constraint replacement.

    The revision must carry a declared ``CONSTRAINT_REPLACEMENT_ACCEPTANCES``
    rationale, the drop must declare ``type_='check'``, the same migration must
    recreate a CHECK constraint of the same name on the same table, and it must
    include a matching ``ALTER TABLE ... VALIDATE CONSTRAINT`` statement for
    that name. The recreate itself is still classified and held to the NOT
    VALID rule.
    """
    if constraint_replacement_acceptance_rationale(revision) is None:
        return False
    dropped = _dropped_constraint(op)
    return dropped is not None and dropped in recreated_check_constraints and dropped in validated_constraints


def _classify_drop_operation(
    op: RecordedOp,
    revision: str,
    recreated_check_constraints: set[tuple[str, str]],
    validated_constraints: set[tuple[str, str]],
) -> Violation | None:
    if _accepted_constraint_replacement(op, revision, recreated_check_constraints, validated_constraints):
        return None
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation=op.name,
        detail=f"{op.name} is contraction: a running previous release still references the old shape",
        remedy="land it in a later release behind a declared upgrade stop",
        lineno=op.lineno,
    )


def _classify_drop_index(op: RecordedOp, recreated_index_names: set[str]) -> Violation | None:
    recreated_name = _dropped_index_name(op)
    if recreated_name is not None and recreated_name in recreated_index_names:
        return None
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation=op.name,
        detail=f"{op.name} is contraction: a running previous release still references the old shape",
        remedy="land it in a later release behind a declared upgrade stop",
        lineno=op.lineno,
    )


def classify_ops(ops: list[RecordedOp], revision: str) -> list[Violation]:
    """Classify recorded operations against the expand-only rule."""
    created_tables = _created_tables_for_ops(ops)
    recreated_index_names = _recreated_index_names(ops)
    recreated_check_constraints = _recreated_check_constraints(ops)
    validated_constraints = _validated_constraints(ops)
    dropped_index_names = {name for op in ops if (name := _dropped_index_name(op)) is not None}
    replaced_index_names = dropped_index_names & recreated_index_names
    annotation_cache: dict[str, list[str]] = {}
    violations: list[Violation] = []

    for index, op in enumerate(ops):
        result: Violation | None
        if op.name == "create_table":
            result = None  # a new table is empty; its indexes and constraints are safe
        elif op.name == "bulk_insert":
            result = None  # bounded INSERT rows, additive data
        elif op.name == "add_column":
            result = _classify_add_column(op, created_tables)
        elif op.name == "create_index":
            result = _classify_create_index(op, created_tables, revision)
        elif op.name in {"create_check_constraint", "create_unique_constraint", "create_foreign_key", "create_exclude_constraint", "create_primary_key"}:
            result = _classify_create_constraint(op, created_tables)
        elif op.name == "drop_index":
            result = _classify_drop_index(op, recreated_index_names)
        elif op.name in {"execute", _BIND_EXECUTE}:
            result = _classify_execute(op, created_tables, annotation_cache, revision, recreated_index_names, replaced_index_names)
        elif _is_expand_check_replacement(op, ops[index + 1 :], annotation_cache):
            result = None
        elif op.name in {"drop_column", "drop_table", "drop_constraint", "drop_sequence", "drop_schema", "rename_table", "rename_schema"}:
            result = _classify_drop_operation(op, revision, recreated_check_constraints, validated_constraints)
        elif op.name == "alter_column":
            result = _classify_alter_column(op)
        else:
            result = _unresolved(op, f"operation {op.name!r} is outside the expand-only classifier")

        if result is not None:
            violations.append(
                Violation(
                    path=result.path,
                    revision=revision,
                    operation=result.operation,
                    detail=result.detail,
                    remedy=result.remedy,
                    lineno=result.lineno,
                )
            )
    return violations


def _classify_alter_column(op: RecordedOp) -> Violation:
    if "new_column_name" in op.kwargs:
        detail = "renames a column; the previous release references the old name"
    elif "type_" in op.kwargs:
        detail = "changes a column type; the classifier cannot prove it does not narrow or rewrite the table"
    elif op.kwargs.get("nullable") is False:
        detail = "sets NOT NULL; existing rows and the previous release's inserts can violate it"
    else:
        detail = "alters an existing column; the classifier cannot prove the change is expand-only"
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation="alter_column",
        detail=detail,
        remedy="make the additive half here (new nullable column plus backfill) and the contraction in a later release; a no-rewrite widening needs an annotated op.execute",
        lineno=op.lineno,
    )


# ---------------------------------------------------------------------------
# Loading and executing a migration against the stub op
# ---------------------------------------------------------------------------
def _run_upgrade(path: Path) -> tuple[str, list[RecordedOp]]:
    """Import *path* and run its ``upgrade()`` with a recording ``op``.

    Returns the declared revision id and the recorded operations. Raises on any
    import/execution fault; the caller converts that to a fail-closed violation.
    """
    import alembic  # imported lazily so --help works without the backend env

    recorder = _OpRecorder()
    original_op = getattr(alembic, "op", None)
    module_name = f"_migration_gate_{path.stem}_{abs(hash(path))}"
    alembic.op = recorder  # type: ignore[assignment]
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot build an import spec for {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            upgrade = getattr(module, "upgrade", None)
            if not callable(upgrade):
                raise TypeError("module has no callable upgrade()")
            # A migration may print progress to stdout. Keep the gate's own
            # report deterministic; a failure still surfaces through the
            # exception the caller converts to a fail-closed violation.
            with contextlib.redirect_stdout(io.StringIO()):
                upgrade()
        finally:
            sys.modules.pop(module_name, None)
        revision = str(getattr(module, "revision", path.stem))
        return revision, recorder.ops
    finally:
        if original_op is not None:
            alembic.op = original_op


def classify_file(path: Path) -> list[Violation]:
    """Classify one migration file's ``upgrade()`` path."""
    try:
        revision, ops = _run_upgrade(path)
    except Exception as exc:
        return [
            Violation(
                path=path.name,
                revision="<unresolved>",
                operation="upgrade()",
                detail=f"could not execute upgrade() against the stub op: {type(exc).__name__}: {exc}",
                remedy="keep upgrade() limited to Alembic op.* calls with no side effects; a genuine defect must be fixed, not waived",
            )
        ]
    return classify_ops(ops, revision)


# ---------------------------------------------------------------------------
# Raw SQL DDL classification (runtime-managed DDL outside Alembic)
# ---------------------------------------------------------------------------
_IDENTIFIER_PART = r'(?:[A-Za-z0-9_$]+|"(?:[^"]|"")+")'
_QUALIFIED_IDENTIFIER = rf"{_IDENTIFIER_PART}(?:\.{_IDENTIFIER_PART})*"
_VALIDATE_CONSTRAINT_RE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{_QUALIFIED_IDENTIFIER})\s+VALIDATE\s+CONSTRAINT\s+(?P<name>{_QUALIFIED_IDENTIFIER})\s*;?\s*$",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    rf"^CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?P<if_not_exists>IF\s+NOT\s+EXISTS\s+)?(?P<table>{_QUALIFIED_IDENTIFIER})",
    re.IGNORECASE,
)
_CREATE_INDEX_HEAD_RE = re.compile(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+", re.IGNORECASE)
_INDEX_CONCURRENTLY_RE = re.compile(r"^CONCURRENTLY\s+", re.IGNORECASE)
_INDEX_IF_NOT_EXISTS_RE = re.compile(r"^IF\s+NOT\s+EXISTS\s+", re.IGNORECASE)
_CREATE_INDEX_TARGET_RE = re.compile(
    rf"^{_QUALIFIED_IDENTIFIER}\s+ON\s+(?:ONLY\s+)?(?P<table>{_QUALIFIED_IDENTIFIER})",
    re.IGNORECASE,
)
_ALTER_TABLE_RE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{_QUALIFIED_IDENTIFIER})\s+",
    re.IGNORECASE,
)
_ADD_COLUMN_RE = re.compile(r"^ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?", re.IGNORECASE)
_ALTER_COLUMN_RE = re.compile(
    rf"^ALTER\s+COLUMN\s+(?P<column>{_QUALIFIED_IDENTIFIER})\s+",
    re.IGNORECASE,
)
_ADD_CONSTRAINT_RE = re.compile(
    rf"^ADD\s+(?:CONSTRAINT\s+{_IDENTIFIER_PART}\s+)?(?P<constraint>CHECK|UNIQUE|PRIMARY\s+KEY|FOREIGN\s+KEY|EXCLUDE)\b(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_SET_RELOPTIONS_RE = re.compile(r"^SET\s*\(", re.IGNORECASE)
_NOT_VALID_RE = re.compile(r"\bNOT\s+VALID\b", re.IGNORECASE)
_USING_INDEX_RE = re.compile(r"\bUSING\s+INDEX\b", re.IGNORECASE)
_NOT_NULL_RE = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)
_DEFAULT_START_RE = re.compile(r"\bDEFAULT\s+", re.IGNORECASE)
_DEFAULT_BOUNDARY_RE = re.compile(
    r"\s(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|UNIQUE|REFERENCES)\b",
    re.IGNORECASE,
)
_UNRESOLVED_REMEDY = "express the change as a recognised additive statement, or move it into a gated migration"


def _normalize_table_name(token: str) -> str:
    """Stripped, unquoted, lower-cased table name (schema prefix dropped)."""
    return token.rsplit(".", maxsplit=1)[-1].strip('"').lower()


def _split_alter_table_actions(action: str) -> list[str]:
    """Split a comma-separated ALTER TABLE action list on top-level commas.

    Commas inside parentheses (e.g. ``CHECK (a > 0, b > 0)``) and inside
    quoted literals or identifiers are kept with their action.
    """
    actions: list[str] = []
    buffer: list[str] = []
    depth = 0
    i = 0
    length = len(action)
    terminator: str | None = None
    while i < length:
        if terminator is not None:
            i, terminator = _consume_quoted(action, i, terminator, buffer)
            continue
        char = action[i]
        if char in ("E", "e") and _is_escape_string_start(action, i):
            buffer.append(char)
            buffer.append("'")
            i += 2
            terminator = "E'"
            continue
        if char in ("'", '"'):
            buffer.append(char)
            i += 1
            terminator = char
            continue
        dollar = _DOLLAR_QUOTE_RE.match(action, i)
        if dollar is not None:
            buffer.append(dollar.group(0))
            i = dollar.end()
            terminator = dollar.group(0)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            actions.append("".join(buffer).strip())
            buffer = []
            i += 1
            continue
        buffer.append(char)
        i += 1
    actions.append("".join(buffer).strip())
    return [item for item in actions if item]


def _parse_create_table(statement: str) -> tuple[str, bool] | None:
    match = _CREATE_TABLE_RE.match(statement)
    if match is None:
        return None
    return _normalize_table_name(match.group("table")), match.group("if_not_exists") is not None


def _parse_create_index(statement: str) -> tuple[bool, str | None] | None:
    """Parse a ``CREATE [UNIQUE] INDEX`` statement; ``None`` when it is not one.

    Returns ``(concurrent, table)`` where *table* is the normalized target
    table, or ``None`` when the target cannot be resolved.
    """
    index_head = _CREATE_INDEX_HEAD_RE.match(statement)
    if index_head is None:
        return None
    remainder = statement[index_head.end() :]
    concurrent = False
    concurrent_match = _INDEX_CONCURRENTLY_RE.match(remainder)
    if concurrent_match is not None:
        concurrent = True
        remainder = remainder[concurrent_match.end() :]
    if_not_exists = _INDEX_IF_NOT_EXISTS_RE.match(remainder)
    if if_not_exists is not None:
        remainder = remainder[if_not_exists.end() :]
    target = _CREATE_INDEX_TARGET_RE.match(remainder)
    if target is None:
        return concurrent, None
    return concurrent, _normalize_table_name(target.group("table"))


def _raw_violation(path: str, revision: str, operation: str, detail: str, remedy: str) -> Violation:
    return Violation(path=path, revision=revision, operation=operation, detail=detail, remedy=remedy)


def _raw_contraction(statement: str, path: str, revision: str) -> Violation | None:
    token = _find_contraction(statement)
    if token is None:
        return None
    return _raw_violation(
        path,
        revision,
        "sql-contraction",
        f"contains contraction token {token!r}; a running previous release still references the old shape",
        "contraction belongs to a later release behind a declared upgrade stop; keep runtime DDL expand-only",
    )


def _classify_raw_add_column(definition: str, table: str, created_tables: set[str], path: str, revision: str) -> Violation | None:
    if table not in created_tables and _NOT_NULL_RE.search(definition):
        return _raw_violation(
            path,
            revision,
            "add_column",
            f"adds a NOT NULL column to existing table {table!r}; existing rows have no value and the previous release cannot insert without it",
            "add the column nullable, backfill in bounded batches, and add NOT NULL in a later release",
        )
    default_start = _DEFAULT_START_RE.search(definition)
    if default_start is None:
        return None
    default_body = definition[default_start.end() :]
    boundary = _DEFAULT_BOUNDARY_RE.search(default_body)
    if boundary is not None:
        default_body = default_body[: boundary.start()]
    default_sql = default_body.strip().rstrip(",")
    if _VOLATILE_DEFAULT_RE.search(default_sql):
        return _raw_violation(
            path,
            revision,
            "add_column",
            f"server_default {default_sql!r} is volatile, so PostgreSQL rewrites the table for every existing row",
            "add the column with no default, backfill in bounded batches, then set the default in a later release",
        )
    if not _NON_VOLATILE_DEFAULT_RE.match(default_sql):
        return _raw_violation(
            path,
            revision,
            "add_column",
            f"server_default {default_sql!r} cannot be resolved as constant or non-volatile",
            "use a literal or a stable function, or move the default into a later release",
        )
    return None


def _classify_raw_alter_action(action: str, table: str, created_tables: set[str], path: str, revision: str) -> Violation | None:
    if _SET_RELOPTIONS_RE.match(action):
        return None
    add_column = _ADD_COLUMN_RE.match(action)
    if add_column is not None:
        return _classify_raw_add_column(action[add_column.end() :].strip(), table, created_tables, path, revision)
    alter_column = _ALTER_COLUMN_RE.match(action)
    if alter_column is not None:
        if action[alter_column.end() :].strip().upper() == "DROP NOT NULL":
            return None
        return _raw_violation(
            path,
            revision,
            "alter_column",
            f"alters existing column {alter_column.group('column')!r} on table {table!r}; the classifier cannot prove the change is expand-only",
            "a widening DROP NOT NULL is allowed; renames, type changes and SET NOT NULL belong to a later release",
        )
    add_constraint = _ADD_CONSTRAINT_RE.match(action)
    if add_constraint is not None:
        rest = add_constraint.group("rest")
        if table in created_tables or _constraint_add_is_additive(rest):
            return None
        return _raw_violation(
            path,
            revision,
            "add_constraint",
            f"constraint is added as immediately valid on existing table {table!r}, scanning the whole table under a lock",
            "add a CHECK/FOREIGN KEY NOT VALID and VALIDATE it in a separate statement; for PRIMARY KEY/UNIQUE build a unique index CONCURRENTLY and attach it with USING INDEX, or move it to a later release",
        )
    return _raw_violation(
        path,
        revision,
        "alter_table",
        f"ALTER TABLE action on {table!r} is outside the expand-only classifier",
        _UNRESOLVED_REMEDY,
    )


def _classify_raw_alter_table(action: str, table: str, created_tables: set[str], path: str, revision: str) -> Violation | None:
    actions = _split_alter_table_actions(action)
    if not actions:
        return _raw_violation(
            path,
            revision,
            "alter_table",
            f"ALTER TABLE action on {table!r} is outside the expand-only classifier",
            _UNRESOLVED_REMEDY,
        )
    for single_action in actions:
        violation = _classify_raw_alter_action(single_action, table, created_tables, path, revision)
        if violation is not None:
            return violation
    return None


def _classify_raw_create(
    statement: str,
    created_tables: set[str],
    populated_tables: set[str],
    path: str,
    revision: str,
) -> Violation | None:
    table_match = _parse_create_table(statement)
    if table_match is not None:
        table, _ = table_match
        if table not in populated_tables:
            created_tables.add(table)
        return None
    parsed = _parse_create_index(statement)
    if parsed is not None:
        concurrent, index_table = parsed
        if index_table is not None:
            if concurrent or index_table in created_tables:
                return None
            return _raw_violation(
                path,
                revision,
                "create_index",
                f"non-concurrent index on existing table {index_table!r} blocks writes for the duration of the build",
                "build it CONCURRENTLY (CREATE INDEX CONCURRENTLY), or move it to a later release",
            )
    return _raw_contraction(statement, path, revision) or _raw_violation(
        path,
        revision,
        "unresolved",
        "CREATE statement is outside the expand-only classifier",
        _UNRESOLVED_REMEDY,
    )


def _classify_raw_alter(
    statement: str,
    created_tables: set[str],
    path: str,
    revision: str,
) -> Violation | None:
    contraction = _raw_contraction(statement, path, revision)
    if contraction is not None:
        return contraction
    alter_match = _ALTER_TABLE_RE.match(statement)
    if alter_match is None:
        return _raw_violation(
            path,
            revision,
            "unresolved",
            "ALTER statement is not an ALTER TABLE the classifier can resolve",
            _UNRESOLVED_REMEDY,
        )
    table = _normalize_table_name(alter_match.group("table"))
    action = statement[alter_match.end() :].strip()
    return _classify_raw_alter_table(action, table, created_tables, path, revision)


def _classify_raw_statement(
    statement: str,
    created_tables: set[str],
    populated_tables: set[str],
    path: str,
    revision: str,
) -> Violation | None:
    first = _first_keyword(statement)
    if first == "CREATE":
        return _classify_raw_create(statement, created_tables, populated_tables, path, revision)
    if first == "ALTER":
        return _classify_raw_alter(statement, created_tables, path, revision)
    return _raw_contraction(statement, path, revision) or _raw_violation(
        path,
        revision,
        "unresolved",
        f"statement starting with {first or '<empty>'!r} is outside the expand-only classifier",
        _UNRESOLVED_REMEDY,
    )


def classify_raw_sql(
    statements: Sequence[str],
    *,
    revision: str = "<raw-sql>",
    source: str = "<raw-sql>",
    populated_tables: Sequence[str] = (),
) -> list[Violation]:
    """Classify raw SQL DDL statements against the same expand-only rules.

    Used for runtime-managed DDL that never passes through Alembic (the
    LangGraph checkpointer schema managed by the pipeline-engine saver).
    Rules and messages mirror :func:`classify_ops`: a new table is empty so its
    indexes and constraints are safe; an index on an existing table must be
    ``CONCURRENTLY``; a constraint on an existing table must be ``NOT VALID`` or
    adopt a pre-built unique index with ``USING INDEX``; a NOT NULL column or
    volatile default on an existing table is rejected; and
    drops, renames, ``SET NOT NULL`` and ``ALTER COLUMN ... TYPE`` are
    contractions. Statements the classifier cannot resolve fail closed.

    ``populated_tables`` names tables that may already hold rows even though the
    list contains a ``CREATE TABLE IF NOT EXISTS`` for them (runtime DDL replayed
    on every boot). Those tables are never treated as newly-created, so a
    non-concurrent index, a NOT NULL column or an immediately-valid constraint
    added for one is rejected.
    """
    created_tables: set[str] = set()
    populated = {_normalize_table_name(table) for table in populated_tables}
    violations: list[Violation] = []
    for raw in statements:
        for statement in _split_sql_statements(raw):
            cleaned = _strip_sql_comments(statement).strip()
            violation = _classify_raw_statement(cleaned, created_tables, populated, source, revision)
            if violation is not None:
                violations.append(violation)
    return violations
