"""Upgrade-stop classification shared by the record generator and the preflight.

The same permit/forbid rules that produced :mod:`farna.schema_release.record`
decide whether a migration makes a release an upgrade stop. The generator (over
a release pair) and the upgrade preflight (over the on-disk tree) both call
:func:`classify_stop`, so there is one implementation of the decision.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .classifier import (
    _ADD_COLUMN_RE,
    _ADD_CONSTRAINT_RE,
    _ALTER_COLUMN_RE,
    _ALTER_TABLE_RE,
    _NOT_NULL_RE,
    _NOT_VALID_RE,
    _USING_INDEX_RE,
    _created_tables_for_ops,
    _find_contraction,
    _first_keyword,
    _normalize_table_name,
    _raw_blocking_constraint,
    _raw_blocking_index,
    _run_upgrade,
    _split_alter_table_actions,
    _split_sql_statements,
    _sql_text,
    _strip_sql_comments,
    classify_ops,
)
from .model import RecordedOp

_OPERATION_STOPS = frozenset(
    {
        "add_column",
        "add_constraint",
        "alter_column",
        "create_check_constraint",
        "create_exclude_constraint",
        "create_foreign_key",
        "create_index",
        "create_primary_key",
        "create_unique_constraint",
        "drop_column",
        "drop_constraint",
        "drop_index",
        "drop_schema",
        "drop_sequence",
        "drop_table",
        "rename_schema",
        "rename_table",
    }
)

_CREATE_CONSTRAINT_OPS = frozenset(
    {
        "create_check_constraint",
        "create_exclude_constraint",
        "create_foreign_key",
        "create_primary_key",
        "create_unique_constraint",
    }
)

# Structured operations that map to a single stop kind with no extra inspection.
# ``drop_constraint`` and ``alter_column`` are handled explicitly in
# ``_kind_for_operation`` because they branch on the SQL context or detail.
_UNRESOLVED = "unresolved"
_DROP_TABLE = "drop-table"
_DROP_COLUMN = "drop-column"
_DROP_INDEX = "drop-index"
_DROP_CONSTRAINT = "drop-constraint"
_DROP_POLICY = "drop-policy"
_DROP_OBJECT = "drop-object"
_RENAME = "rename"
_COLUMN_RENAME = "column-rename"
_COLUMN_TYPE_CHANGE = "column-type-change"
_SET_NOT_NULL = "set-not-null"
_TRUNCATE = "truncate"
_REPLACE_OBJECT = "replace-object"
_CONSTRAINT_REPLACEMENT = "constraint-replacement"
_POLICY_REPLACEMENT = "policy-replacement"
_BLOCKING_COLUMN = "blocking-column"
_BLOCKING_INDEX = "blocking-index"
_BLOCKING_CONSTRAINT = "blocking-constraint"
_ALTER_COLUMN = "alter-column"
_SQL_CONTRACTION = "sql-contraction"

_SIMPLE_OPERATION_KINDS = {
    "add_column": _BLOCKING_COLUMN,
    "add_constraint": _BLOCKING_CONSTRAINT,
    "create_check_constraint": _BLOCKING_CONSTRAINT,
    "create_exclude_constraint": _BLOCKING_CONSTRAINT,
    "create_foreign_key": _BLOCKING_CONSTRAINT,
    "create_index": _BLOCKING_INDEX,
    "create_primary_key": _BLOCKING_CONSTRAINT,
    "create_unique_constraint": _BLOCKING_CONSTRAINT,
    "drop_column": _DROP_COLUMN,
    "drop_index": _DROP_INDEX,
    "drop_schema": _DROP_OBJECT,
    "drop_sequence": _DROP_OBJECT,
    "drop_table": _DROP_TABLE,
    "rename_schema": _RENAME,
    "rename_table": _RENAME,
}

_ALTER_COLUMN_DETAIL_KINDS = (
    ("renames a column", _COLUMN_RENAME),
    ("changes a column type", _COLUMN_TYPE_CHANGE),
    ("sets NOT NULL", _SET_NOT_NULL),
)

_KIND_ORDER = (
    _UNRESOLVED,
    _DROP_TABLE,
    _DROP_COLUMN,
    _DROP_INDEX,
    _DROP_CONSTRAINT,
    _DROP_POLICY,
    _DROP_OBJECT,
    _RENAME,
    _COLUMN_RENAME,
    _COLUMN_TYPE_CHANGE,
    _SET_NOT_NULL,
    _TRUNCATE,
    _REPLACE_OBJECT,
    _CONSTRAINT_REPLACEMENT,
    _POLICY_REPLACEMENT,
    _BLOCKING_COLUMN,
    _BLOCKING_INDEX,
    _BLOCKING_CONSTRAINT,
    _ALTER_COLUMN,
    _SQL_CONTRACTION,
)

_KIND_SUMMARY = {
    _UNRESOLVED: "the gate could not classify this migration",
    _DROP_TABLE: "drops a table the previous release still references",
    _DROP_COLUMN: "drops a column the previous release references",
    _DROP_INDEX: "drops an index the previous release may use",
    _DROP_CONSTRAINT: "drops a constraint the previous release references",
    _DROP_POLICY: "drops a row-level security policy the previous release may use",
    _DROP_OBJECT: "drops a database object the previous release references",
    _RENAME: "renames a schema, table, index or constraint the previous release references",
    _COLUMN_RENAME: "renames a column the previous release references",
    _COLUMN_TYPE_CHANGE: "changes a column type, which may narrow or rewrite the table",
    _SET_NOT_NULL: "sets NOT NULL, which can break the previous release's inserts",
    _TRUNCATE: "truncates a table the previous release may read",
    _REPLACE_OBJECT: "replaces an existing object, changing behaviour for the previous release",
    _CONSTRAINT_REPLACEMENT: "drops and recreates a constraint, changing behaviour for the previous release",
    _POLICY_REPLACEMENT: "drops and recreates a row-level security policy, changing behaviour for the previous release",
    _BLOCKING_COLUMN: "adds a column in a way that rewrites or locks an existing table",
    _BLOCKING_INDEX: "creates a non-concurrent index, locking writes on a populated table",
    _BLOCKING_CONSTRAINT: "adds an immediately-valid constraint, scanning the table under a lock",
    _ALTER_COLUMN: "alters an existing column in a way the previous release may not tolerate",
    _SQL_CONTRACTION: "contains a contraction the gate cannot model as a structured operation",
}


@dataclass(frozen=True)
class StopImpact:
    kind: str
    summary: str
    revision: str = ""


def _sql_texts(ops: list[Any]) -> tuple[list[str], dict[int, str]]:
    texts: list[str] = []
    by_line: dict[int, str] = {}
    for op in ops:
        if op.name not in {"execute", "bind.execute"}:
            continue
        if not op.args:
            continue
        sql = _sql_text(op.args[0])
        if sql is None:
            continue
        texts.append(sql)
        by_line[op.lineno] = sql
    return texts, by_line


def _has_add_constraint(sql_texts: list[str], ops: list[Any]) -> bool:
    if any(op.name in _CREATE_CONSTRAINT_OPS for op in ops):
        return True
    return any(re.search(r"\bADD\s+CONSTRAINT\b", text, re.IGNORECASE) for text in sql_texts)


def _has_create_policy(sql_texts: list[str]) -> bool:
    return any(re.search(r"\bCREATE\s+POLICY\b", text, re.IGNORECASE) for text in sql_texts)


def _kind_for_token(token: str, sql_texts: list[str], ops: list[Any]) -> str:
    upper = token.upper()
    if upper.startswith("DROP TABLE"):
        return _DROP_TABLE
    if upper.startswith("DROP INDEX"):
        return _DROP_INDEX
    if upper.startswith("DROP CONSTRAINT"):
        return _CONSTRAINT_REPLACEMENT if _has_add_constraint(sql_texts, ops) else _DROP_CONSTRAINT
    if upper.startswith("DROP POLICY"):
        return _POLICY_REPLACEMENT if _has_create_policy(sql_texts) else _DROP_POLICY
    if upper.startswith("RENAME"):
        return _RENAME
    if upper.startswith("SET NOT NULL"):
        return _SET_NOT_NULL
    if upper.startswith("ALTER COLUMN"):
        return _COLUMN_TYPE_CHANGE
    if upper.startswith("TRUNCATE"):
        return _TRUNCATE
    if upper.startswith("CREATE OR REPLACE"):
        return _REPLACE_OBJECT
    if upper.startswith("DROP "):
        return _DROP_OBJECT
    return _SQL_CONTRACTION


def _kind_for_operation(violation: Any, sql_texts: list[str], ops: list[Any]) -> str:
    operation = violation.operation
    if operation == "drop_constraint":
        return _CONSTRAINT_REPLACEMENT if _has_add_constraint(sql_texts, ops) else _DROP_CONSTRAINT
    if operation == "alter_column":
        for prefix, kind in _ALTER_COLUMN_DETAIL_KINDS:
            if violation.detail.startswith(prefix):
                return kind
        return _ALTER_COLUMN
    return _SIMPLE_OPERATION_KINDS.get(operation, _UNRESOLVED)


def _ordered_kinds(kinds: list[str]) -> tuple[str, ...]:
    wanted = set(kinds)
    return tuple(kind for kind in _KIND_ORDER if kind in wanted)


def _kind_for_declared_alter_action(action: str, table: str, created_tables: set[str]) -> str | None:
    """Map one ALTER TABLE action of rejected declared raw SQL to a stop kind."""
    add_constraint = _ADD_CONSTRAINT_RE.match(action)
    if add_constraint is not None:
        if table in created_tables:
            return None
        rest = add_constraint.group("rest")
        if _NOT_VALID_RE.search(rest) or _USING_INDEX_RE.search(rest):
            return None
        return _BLOCKING_CONSTRAINT
    if _ADD_COLUMN_RE.match(action):
        if table not in created_tables and _NOT_NULL_RE.search(action):
            return _BLOCKING_COLUMN
        return None
    if _ALTER_COLUMN_RE.match(action):
        if "SET NOT NULL" in action.upper():
            return _SET_NOT_NULL
        return _ALTER_COLUMN
    return _UNRESOLVED


def _kind_for_declared_raw_ddl(sql: str, created_tables: set[str]) -> str:
    """Map a rejected declared raw-SQL change to a blocking stop kind.

    The gate rejected an annotated ``data-only`` / ``additive-sql`` declaration,
    so the migration is not additive; map what can be resolved and fail closed
    as ``unresolved`` for the rest. Every comma-separated ALTER TABLE action is
    inspected so an additive first action cannot mask a blocking one.
    """
    for statement in _split_sql_statements(sql):
        stripped = _strip_sql_comments(statement).strip()
        first = _first_keyword(stripped)
        if first == "ALTER":
            alter = _ALTER_TABLE_RE.match(stripped)
            if alter is None:
                return _UNRESOLVED
            table = _normalize_table_name(alter.group("table"))
            for action in _split_alter_table_actions(stripped[alter.end() :].strip()):
                kind = _kind_for_declared_alter_action(action, table, created_tables)
                if kind is not None:
                    return kind
            continue
        if first in {"DO", "EXECUTE", "CREATE", "DROP", "TRUNCATE", "RENAME"}:
            return _UNRESOLVED
    return _UNRESOLVED


def _kind_for_violation(
    violation: Any,
    sql_texts: list[str],
    sql_by_line: dict[int, str],
    ops: list[Any],
) -> str | None:
    """Classify one gate violation; ``None`` means an annotation-only false positive."""
    if violation.operation in {"op.execute", "bind.execute"}:
        sql = sql_by_line.get(violation.lineno or -1)
        if sql is None:
            return _UNRESOLVED
        token = _find_contraction(sql)
        if token is not None:
            return _kind_for_token(token, sql_texts, ops)
        created_tables = _created_tables_for_ops(ops)
        blocking, _ = _raw_blocking_index(sql, created_tables)
        if blocking:
            return _BLOCKING_INDEX
        blocking_constraint, _ = _raw_blocking_constraint(sql, created_tables)
        if blocking_constraint:
            return _BLOCKING_CONSTRAINT
        if violation.detail.startswith(("declared data-only", "declared additive-sql")):
            return _kind_for_declared_raw_ddl(sql, created_tables)
        # Annotation-only false positive: additive SQL the gate
        # cannot model, not a non-additive change.
        return None
    if violation.operation in _OPERATION_STOPS:
        return _kind_for_operation(violation, sql_texts, ops)
    return _UNRESOLVED


def classify_stop_from_ops(ops: list[RecordedOp], revision: str) -> StopImpact | None:
    """Map recorded operations to a stop impact, or ``None`` when additive.

    An annotation-only raw ``op.execute`` with no contraction token and no
    non-concurrent ``CREATE INDEX`` on an existing table is the false-positive
    class the record deliberately excludes; it is additive here. A plain index
    build accepted by the revision's entry in the gate acceptance record is
    additive too.
    """
    violations = classify_ops(ops, revision)
    sql_texts, sql_by_line = _sql_texts(ops)
    kinds = [kind for violation in violations if (kind := _kind_for_violation(violation, sql_texts, sql_by_line, ops)) is not None]
    ordered = _ordered_kinds(kinds)
    if not ordered:
        return None
    return StopImpact(kind=", ".join(ordered), summary="; ".join(_KIND_SUMMARY[kind] for kind in ordered), revision=revision)


def classify_stop(path: Path) -> StopImpact | None:
    """Classify one on-disk migration file; ``None`` means it is not a stop."""
    try:
        revision, ops = _run_upgrade(path)
    except Exception as exc:  # fail closed as an unresolved stop
        return StopImpact(kind=_UNRESOLVED, summary=f"the gate could not execute upgrade(): {type(exc).__name__}: {exc}", revision=path.stem)
    return classify_stop_from_ops(ops, revision)
