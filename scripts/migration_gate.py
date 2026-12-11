#!/usr/bin/env python3
"""Migration compatibility gate: expand-only in the deploy window (FAR-3131).

The policy authority is ADR 072 (``Repos/devtools/adr/072-schema-release-skew-window.md``)
and the expand/contract release discipline adopted for FAR-2421. During a
rolling upgrade the new release's migrations run first and the previous release
keeps serving. That is only safe while the pre-deploy (``upgrade``) path is
purely additive. Contraction (drop, rename, ``SET NOT NULL``, narrowing or
rewriting a type) breaks a running previous release the moment it executes, so
it belongs to a later release behind a declared upgrade stop.

This gate classifies the migrations a pull request ADDS, relative to the last
published release tag, and rejects any operation that is not expand-only.

Mechanism: Alembic operation objects, captured dynamically
----------------------------------------------------------
The gate imports each added migration module and calls its ``upgrade()`` with a
recording stand-in for ``alembic.op``. Every ``op.*`` call is captured with its
*resolved* arguments (helpers and loops included), with no database and no
Alembic environment. Operation objects are structured and decidable: a
``create_index`` carries ``postgresql_concurrently``; a ``create_*_constraint``
carries ``postgresql_not_valid``; an ``add_column`` carries the live
``sa.Column`` object with its ``nullable`` and ``server_default``.

A shadow-database schema diff was rejected: it needs two live PostgreSQL
databases, it cannot express "was this a rename or a drop-and-add" (both render
as the same end state), and it sees the *result*, not the intent. Dynamic
capture needs no database, runs in seconds, and reads the intent the author
wrote.

The residual: ``op.execute`` with a raw SQL string
--------------------------------------------------
A gate cannot reliably parse SQL, so a raw statement is not guessed at. Each
``op.execute`` carrying a raw string or a ``sa.text`` clause MUST carry an
explicit, reviewable classification comment on the call line or on the
contiguous comment block immediately above it::

    op.execute("UPDATE t SET x = 1 WHERE x IS NULL")  # migration-gate: data-only
    # migration-gate: additive-sql
    op.execute(_CREATE_IF_MISSING_SQL)

Two categories are allowed:

``data-only``
    Bounded, idempotent DML (``INSERT``/``UPDATE``/``DELETE``/``WITH``/
    ``SELECT``/``MERGE``). EVERY statement in the block (the text may batch
    several) must start with one of those keywords, and no contraction token may
    appear anywhere; a declared data-only statement that is actually DDL - a
    trailing statement in a batch included - is rejected.

``additive-sql``
    An additive statement the object analyser cannot model: additive DDL
    (``CREATE ... IF NOT EXISTS``, ``ALTER TABLE ... ADD CONSTRAINT ... NOT
    VALID``, ``VALIDATE CONSTRAINT``), an additive privilege change
    (``GRANT``), or a read-only diagnostic block. It is rejected if the SQL text
    contains a contraction token (``DROP <object>``, ``RENAME``, ``SET NOT
    NULL``, ``ALTER COLUMN ... TYPE``, ``TRUNCATE``, ``CREATE OR REPLACE``).

An unannotated ``op.execute`` fails closed. So does every other operation the
classifier does not recognise. A ``DO``/``EXECUTE`` block is unannotated raw SQL
by definition and therefore fails closed until it is explicitly declared.

False-positive cost, stated honestly
------------------------------------
* Every raw ``op.execute`` needs one comment. A file with many backfill
  statements needs many comments; that is the deliberate cost of not parsing
  SQL.
* An op outside the modelled set fails closed. The remedy is the annotated
  ``op.execute`` form, or extending this gate - never silently waiving it.
* ``alter_column`` is rejected as a whole, including a widening type change
  where PostgreSQL would not rewrite the table: the classifier cannot know the
  live column type, so it fails closed. A no-rewrite widening must be expressed
  as an annotated ``op.execute`` and reviewed as such.
* An atomic policy or constraint replacement (``DROP ... IF EXISTS`` then
  re-create) is contraction and fails closed. Replacing a policy can change
  behaviour for the previous release, so that is the correct outcome.
* The gate executes migration Python with a stub ``op``. A migration that does
  side effects outside ``op`` in ``upgrade()`` is out of contract; it either
  raises (reported as ``unresolved``) or is visible in review.

Scope
-----
Only files ADDED between the base ref and the head ref are classified, by file
set - never the whole chain. A whole-chain scan would flag the historical
violations (0359, 0362) forever and turn the gate into a rubber stamp. Editing
a shipped migration stays forbidden by the migration guide; that is not this
gate's question.

Usage::

    python scripts/migration_gate.py                 # base=last release tag, head=HEAD
    python scripts/migration_gate.py --base v0.3.328 --head v0.3.329
    python scripts/migration_gate.py --self-test

Exit codes: 0 pass, 1 violation, 2 usage/environment error.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = "backend/src/farna/db/migrations/versions"

#: A published release is identified by its immutable ``bundle-vX.Y.Z`` tag
#: (docs/release-process.md). RC, ``validated/`` and ``ci-verify-*`` tags are
#: not releases and are deliberately not matched.
_BUNDLE_TAG_RE = re.compile(r"^bundle-v(\d+)\.(\d+)\.(\d+)$")

#: The explicit statement classification an author must attach to a raw
#: ``op.execute``. The vocabulary is closed; anything else is not an annotation.
_ANNOTATION_RE = re.compile(r"#\s*migration-gate:\s*(data-only|additive-sql)\b")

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


class GateError(RuntimeError):
    """A usage or environment fault: the gate could not reach a verdict."""


@dataclass(frozen=True)
class Violation:
    """One rejected migration operation, with the exact remedy."""

    path: str
    revision: str
    operation: str
    detail: str
    remedy: str
    lineno: int | None = None

    def render(self) -> str:
        location = f"{self.path}:{self.lineno}" if self.lineno else self.path
        return f"  {location}  [{self.revision}] {self.operation}\n      {self.detail}\n      remedy: {self.remedy}"


@dataclass(frozen=True)
class RecordedOp:
    """One ``op.*`` call, as resolved at execution time."""

    name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    lineno: int
    filename: str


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
    without_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    without_line = re.sub(r"--[^\n]*", " ", without_block)
    match = re.match(r"\s*([A-Za-z_]+)", without_line)
    return match.group(1).upper() if match else ""


_DOLLAR_QUOTE_RE = re.compile(r"\$\w*\$", re.ASCII)


def _consume_quoted(sql: str, i: int, terminator: str, buffer: list[str]) -> tuple[int, str | None]:
    """Consume one step inside a quoted segment, returning the next index.

    Handles single/double quotes (with doubled-quote escapes) and
    dollar-quoted blocks. Returns the terminator still open, or ``None`` once
    the segment closes.
    """
    char = sql[i]
    buffer.append(char)
    if terminator in ("'", '"'):
        if char != terminator:
            return i + 1, terminator
        if i + 1 < len(sql) and sql[i + 1] == terminator:
            # A doubled quote is an escaped quote, not a terminator.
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
    end = sql.find("*/", i + 2)
    if end == -1:
        buffer.append(sql[i:])
        return len(sql)
    buffer.append(sql[i : end + 2])
    return end + 2


def _unquoted_step(sql: str, i: int, buffer: list[str]) -> tuple[int, str | None, bool]:
    """Handle one char outside a quoted segment.

    Returns ``(next_index, opened_terminator, statement_ended)``.
    """
    char = sql[i]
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
    first semicolon. Semicolons inside single/double quotes, ``$$``-quoted
    blocks, line comments and block comments do not split.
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


def _annotation_for(filename: str, lineno: int, cache: dict[str, list[str]]) -> str | None:
    """Find a ``# migration-gate:`` annotation for the call at *lineno*.

    The annotation is accepted on the call line itself (a trailing comment) or
    on the contiguous comment block immediately above it. Anywhere else is not
    accepted: the placement must be unambiguous and reviewable.
    """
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
            return match.group(1)

    probe = idx - 1
    while probe >= 0:
        stripped = lines[probe].strip()
        if not stripped or not stripped.startswith("#"):
            break
        match = _ANNOTATION_RE.search(lines[probe])
        if match:
            return match.group(1)
        probe -= 1
    return None


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def _classify_add_column(op: RecordedOp, created_tables: set[str]) -> Violation | None:
    table = op.args[0] if op.args and isinstance(op.args[0], str) else op.kwargs.get("table_name")
    column = op.args[1] if len(op.args) > 1 else op.kwargs.get("column")
    if column is None:
        return _unresolved(op, "add_column has no column argument")
    nullable = getattr(column, "nullable", True)
    if nullable is not True and table not in created_tables:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation="add_column",
            detail="adds a NOT NULL column to an existing table; the previous release cannot insert without it and existing rows have no value",
            remedy="add the column nullable, backfill in bounded batches, and add NOT NULL in a later release",
            lineno=op.lineno,
        )

    server_default = getattr(column, "server_default", None)
    if server_default is None:
        return None
    raw_default = getattr(server_default, "arg", server_default)
    default_sql = _sql_text(raw_default) if not isinstance(raw_default, str) else raw_default
    if default_sql is None:
        default_sql = str(raw_default)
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


def _classify_create_index(op: RecordedOp, created_tables: set[str]) -> Violation | None:
    table = op.args[1] if len(op.args) > 1 else op.kwargs.get("table_name")
    concurrently = op.kwargs.get("postgresql_concurrently") is True
    if concurrently or (isinstance(table, str) and table in created_tables):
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
    if op.kwargs.get("postgresql_not_valid") is True or table in created_tables:
        return None
    return Violation(
        path=Path(op.filename).name,
        revision="",
        operation=op.name,
        detail="constraint is added as immediately valid, so PostgreSQL scans the whole table under a lock",
        remedy="add it NOT VALID (postgresql_not_valid=True) and VALIDATE it in a separate annotated statement",
        lineno=op.lineno,
    )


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


def _classify_execute(op: RecordedOp, annotation_cache: dict[str, list[str]]) -> Violation | None:
    # Report the public Alembic spelling for op.execute; keep bind.execute
    # distinct so a raw-SQL hole on the connection is visible for what it is.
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

    if annotation == "data-only":
        return _data_only_violation(op, label, sql)

    # additive-sql: the statement must not contain a contraction token.
    contraction = _find_contraction(sql)
    if contraction is not None:
        return Violation(
            path=Path(op.filename).name,
            revision="",
            operation=label,
            detail=f"declared additive-sql but contains contraction token {contraction!r}",
            remedy="contraction belongs to a later release behind a declared upgrade stop; remove it from the pre-deploy path",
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


def classify_ops(ops: list[RecordedOp], revision: str) -> list[Violation]:
    """Classify recorded operations against the expand-only rule."""
    created_tables = {op.args[0] for op in ops if op.name == "create_table" and op.args and isinstance(op.args[0], str)}
    annotation_cache: dict[str, list[str]] = {}
    violations: list[Violation] = []

    for op in ops:
        result: Violation | None
        if op.name == "create_table":
            result = None  # a new table is empty; its indexes and constraints are safe
        elif op.name == "bulk_insert":
            result = None  # bounded INSERT rows, additive data
        elif op.name == "add_column":
            result = _classify_add_column(op, created_tables)
        elif op.name == "create_index":
            result = _classify_create_index(op, created_tables)
        elif op.name in {"create_check_constraint", "create_unique_constraint", "create_foreign_key", "create_exclude_constraint", "create_primary_key"}:
            result = _classify_create_constraint(op, created_tables)
        elif op.name in {"execute", "bind.execute"}:
            result = _classify_execute(op, annotation_cache)
        elif op.name in {"drop_column", "drop_table", "drop_index", "drop_constraint", "drop_sequence", "drop_schema", "rename_table", "rename_schema"}:
            result = Violation(
                path=Path(op.filename).name,
                revision="",
                operation=op.name,
                detail=f"{op.name} is contraction: a running previous release still references the old shape",
                remedy="land it in a later release behind a declared upgrade stop",
                lineno=op.lineno,
            )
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
    alembic.op = recorder  # type: ignore[attr-defined]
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
            alembic.op = original_op  # type: ignore[attr-defined]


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
# Git: resolve the release pair and the added file set
# ---------------------------------------------------------------------------
def _git(*args: str) -> subprocess.CompletedProcess[str]:
    # Arguments are git subcommand/flag literals plus refs and repo-relative
    # paths that git itself validates, passed as an argv list and never through
    # a shell, so no argument-injection sink exists here.
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False)  # NOSONAR S8705


def _tag_version(tag: str) -> tuple[int, int, int]:
    match = _BUNDLE_TAG_RE.match(tag)
    if match is None:
        raise GateError(f"not a release tag: {tag}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def resolve_base_ref(head: str) -> str:
    """Resolve the last published release tag reachable from *head*.

    Published releases are the immutable ``bundle-vX.Y.Z`` tags. The newest one
    that is an ancestor of *head* is the release this change is being cut
    against. Never hard-coded: a release is whatever the tags say it is.
    """
    listing = _git("tag", "--list", "bundle-v*")
    if listing.returncode != 0:
        raise GateError(f"git tag failed: {listing.stderr.strip()}")
    candidates = sorted((tag for tag in listing.stdout.splitlines() if _BUNDLE_TAG_RE.match(tag)), key=_tag_version, reverse=True)
    if not candidates:
        raise GateError("no published release tag (bundle-vX.Y.Z) exists in this clone; fetch tags or pass --base explicitly")
    for tag in candidates:
        if _git("merge-base", "--is-ancestor", tag, head).returncode == 0:
            return tag
    raise GateError(f"no published release tag is an ancestor of {head!r}; pass --base explicitly")


def added_migration_files(base: str, head: str) -> list[str]:
    """Repo-relative paths ADDED to the migrations directory between *base* and *head*."""
    result = _git("diff", "--name-status", "--diff-filter=A", f"{base}...{head}", "--", MIGRATIONS_DIR)
    if result.returncode != 0:
        raise GateError(f"git diff {base}...{head} failed: {result.stderr.strip()}")
    paths: list[str] = []
    for line in result.stdout.splitlines():
        status, _, raw_path = line.partition("\t")
        if status.startswith("A") and raw_path:
            paths.append(raw_path)
    return paths


def materialise_from_ref(head: str, relative_path: str, destination: Path) -> Path:
    """Write the *head* blob for *relative_path* to *destination*.

    The classifier must see the migration as it exists at *head*, not as it
    exists in the working tree. For the normal run they are the same, but a
    ``--base/--head`` historical pair would otherwise classify today's file
    under yesterday's ref.
    """
    result = _git("show", f"{head}:{relative_path}")
    if result.returncode != 0:
        raise GateError(f"git show {head}:{relative_path} failed: {result.stderr.strip()}")
    destination.write_text(result.stdout, encoding="utf-8")
    return destination


def verify_ref(ref: str) -> str:
    result = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if result.returncode != 0:
        raise GateError(f"cannot resolve {ref!r} to a commit")
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Self-test: proves the classifier discriminates
# ---------------------------------------------------------------------------
_SELF_TEST_CASES: dict[str, tuple[bool, str, str]] = {
    # name: (should_pass, filename, source)
    "additive": (
        True,
        "0351_additive.py",
        """
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column("t", sa.Column("added", sa.String(length=10), nullable=True))
    op.create_table("new_table", sa.Column("id", sa.Uuid(), nullable=False))
    op.create_index("ix_new_table_id", "new_table", ["id"])
    op.create_index("ix_t_added", "t", ["added"], postgresql_concurrently=True)
    op.create_check_constraint("ck_t_added", "t", "added IS NOT NULL", postgresql_not_valid=True)
    op.execute("UPDATE t SET added = 'x' WHERE added IS NULL")  # migration-gate: data-only
    # migration-gate: additive-sql
    op.execute("ALTER TABLE t VALIDATE CONSTRAINT ck_t_added")
""",
    ),
    "rename": (
        False,
        "0351_rename.py",
        """
from alembic import op


def upgrade() -> None:
    op.alter_column("t", "old", new_column_name="new")
""",
    ),
    "drop": (
        False,
        "0351_drop.py",
        """
from alembic import op


def upgrade() -> None:
    op.drop_column("t", "obsolete")
""",
    ),
    "unannotated": (
        False,
        "0351_unannotated.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("CREATE TABLE surprise (id integer)")
""",
    ),
    "misdeclared": (
        False,
        "0351_misdeclared.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("DROP INDEX ix_old")  # migration-gate: data-only
""",
    ),
    "data_only_trailing_ddl": (
        False,
        "0351_data_only_trailing_ddl.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("UPDATE t SET x = 1 WHERE x IS NULL; DROP TABLE t")  # migration-gate: data-only
""",
    ),
    "data_only_batched_dml": (
        True,
        "0351_data_only_batched_dml.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("UPDATE t SET x = 1 WHERE x IS NULL; UPDATE t SET y = 2 WHERE y IS NULL")  # migration-gate: data-only
""",
    ),
    "create_or_replace": (
        False,
        "0351_create_or_replace.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("CREATE OR REPLACE VIEW v AS SELECT 1")  # migration-gate: additive-sql
""",
    ),
    "cast_literal_default": (
        True,
        "0351_cast_literal_default.py",
        """
import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column("t", sa.Column("settings", sa.Text(), nullable=True, server_default=sa.text("'{}'::jsonb")))
    op.add_column("t", sa.Column("counter", sa.Text(), nullable=True, server_default=sa.text("0::bigint")))
""",
    ),
}


def run_self_test() -> int:
    """Prove the gate rejects contraction and passes an additive migration."""
    failures = 0
    with tempfile.TemporaryDirectory(prefix="migration-gate-selftest-") as tmp:
        for name, (should_pass, filename, source) in _SELF_TEST_CASES.items():
            path = Path(tmp) / filename
            path.write_text(source, encoding="utf-8")
            violations = classify_file(path)
            passed = not violations
            status = "PASS" if passed == should_pass else "FAIL"
            if passed != should_pass:
                failures += 1
            print(f"  [{status}] {name}: expected {'pass' if should_pass else 'reject'}, got {'pass' if passed else 'reject'}")
            if passed != should_pass:
                for violation in violations:
                    print(violation.render())
    if failures:
        print(f"Migration gate self-test FAILED: {failures} case(s) misclassified", file=sys.stderr)
        return 1
    print(f"Migration gate self-test PASSED: {len(_SELF_TEST_CASES)} case(s) classified as expected")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reject non-expand-only migrations introduced in the release window.")
    parser.add_argument("--base", help="base ref; defaults to the last published bundle release tag reachable from --head")
    parser.add_argument("--head", default="HEAD", help="head ref (default: HEAD)")
    parser.add_argument("--self-test", action="store_true", help="prove the classifier discriminates; no git, no database")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    try:
        head_sha = verify_ref(args.head)
        base = args.base or resolve_base_ref(args.head)
        verify_ref(base)
        added = added_migration_files(base, head_sha)
    except GateError as exc:
        print(f"migration-gate: {exc}", file=sys.stderr)
        return 2

    print("Migration compatibility gate (expand-only in the deploy window)")
    print(f"  base: {base}")
    print(f"  head: {args.head} ({head_sha[:12]})")

    if not added:
        print("  added migrations: none")
        print("PASS: no migration files introduced in this window.")
        return 0

    print(f"  added migrations: {len(added)}")
    for relative_path in added:
        print(f"    - {relative_path}")

    violations: list[Violation] = []
    try:
        with tempfile.TemporaryDirectory(prefix="migration-gate-") as tmp:
            for relative_path in added:
                staged = materialise_from_ref(head_sha, relative_path, Path(tmp) / Path(relative_path).name)
                violations.extend(classify_file(staged))
    except GateError as exc:
        print(f"migration-gate: {exc}", file=sys.stderr)
        return 2

    if violations:
        sys.stdout.flush()
        print(f"FAIL: {len(violations)} migration-gate violation(s):", file=sys.stderr)
        for violation in violations:
            print(violation.render(), file=sys.stderr)
        print("Pre-deploy migrations may only expand. Contraction belongs to a later release behind a declared upgrade stop.", file=sys.stderr)
        return 1

    print("PASS: every added migration is expand-only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
