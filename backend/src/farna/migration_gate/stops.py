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

from .classifier import _find_contraction, _run_upgrade, _sql_text, classify_ops
from .model import RecordedOp

_OPERATION_STOPS = frozenset(
    {
        "add_column",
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
_SIMPLE_OPERATION_KINDS = {
    "add_column": "blocking-column",
    "create_check_constraint": "blocking-constraint",
    "create_exclude_constraint": "blocking-constraint",
    "create_foreign_key": "blocking-constraint",
    "create_index": "blocking-index",
    "create_primary_key": "blocking-constraint",
    "create_unique_constraint": "blocking-constraint",
    "drop_column": "drop-column",
    "drop_index": "drop-index",
    "drop_schema": "drop-object",
    "drop_sequence": "drop-object",
    "drop_table": "drop-table",
    "rename_schema": "rename",
    "rename_table": "rename",
}

_ALTER_COLUMN_DETAIL_KINDS = (
    ("renames a column", "column-rename"),
    ("changes a column type", "column-type-change"),
    ("sets NOT NULL", "set-not-null"),
)

_KIND_ORDER = (
    "unresolved",
    "drop-table",
    "drop-column",
    "drop-index",
    "drop-constraint",
    "drop-policy",
    "drop-object",
    "rename",
    "column-rename",
    "column-type-change",
    "set-not-null",
    "truncate",
    "replace-object",
    "constraint-replacement",
    "policy-replacement",
    "blocking-column",
    "blocking-index",
    "blocking-constraint",
    "alter-column",
    "sql-contraction",
)

_KIND_SUMMARY = {
    "unresolved": "the gate could not classify this migration",
    "drop-table": "drops a table the previous release still references",
    "drop-column": "drops a column the previous release references",
    "drop-index": "drops an index the previous release may use",
    "drop-constraint": "drops a constraint the previous release references",
    "drop-policy": "drops a row-level security policy the previous release may use",
    "drop-object": "drops a database object the previous release references",
    "rename": "renames a schema, table, index or constraint the previous release references",
    "column-rename": "renames a column the previous release references",
    "column-type-change": "changes a column type, which may narrow or rewrite the table",
    "set-not-null": "sets NOT NULL, which can break the previous release's inserts",
    "truncate": "truncates a table the previous release may read",
    "replace-object": "replaces an existing object, changing behaviour for the previous release",
    "constraint-replacement": "drops and recreates a constraint, changing behaviour for the previous release",
    "policy-replacement": "drops and recreates a row-level security policy, changing behaviour for the previous release",
    "blocking-column": "adds a column in a way that rewrites or locks an existing table",
    "blocking-index": "creates a non-concurrent index, locking writes on a populated table",
    "blocking-constraint": "adds an immediately-valid constraint, scanning the table under a lock",
    "alter-column": "alters an existing column in a way the previous release may not tolerate",
    "sql-contraction": "contains a contraction the gate cannot model as a structured operation",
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
        return "drop-table"
    if upper.startswith("DROP INDEX"):
        return "drop-index"
    if upper.startswith("DROP CONSTRAINT"):
        return "constraint-replacement" if _has_add_constraint(sql_texts, ops) else "drop-constraint"
    if upper.startswith("DROP POLICY"):
        return "policy-replacement" if _has_create_policy(sql_texts) else "drop-policy"
    if upper.startswith("RENAME"):
        return "rename"
    if upper.startswith("SET NOT NULL"):
        return "set-not-null"
    if upper.startswith("ALTER COLUMN"):
        return "column-type-change"
    if upper.startswith("TRUNCATE"):
        return "truncate"
    if upper.startswith("CREATE OR REPLACE"):
        return "replace-object"
    if upper.startswith("DROP "):
        return "drop-object"
    return "sql-contraction"


def _kind_for_operation(violation: Any, sql_texts: list[str], ops: list[Any]) -> str:
    operation = violation.operation
    if operation == "drop_constraint":
        return "constraint-replacement" if _has_add_constraint(sql_texts, ops) else "drop-constraint"
    if operation == "alter_column":
        for prefix, kind in _ALTER_COLUMN_DETAIL_KINDS:
            if violation.detail.startswith(prefix):
                return kind
        return "alter-column"
    return _SIMPLE_OPERATION_KINDS.get(operation, "unresolved")


def _ordered_kinds(kinds: list[str]) -> tuple[str, ...]:
    wanted = set(kinds)
    return tuple(kind for kind in _KIND_ORDER if kind in wanted)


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
            return "unresolved"
        token = _find_contraction(sql)
        if token is None:
            # Annotation-only false positive: additive SQL the gate
            # cannot model, not a non-additive change.
            return None
        return _kind_for_token(token, sql_texts, ops)
    if violation.operation in _OPERATION_STOPS:
        return _kind_for_operation(violation, sql_texts, ops)
    return "unresolved"


def classify_stop_from_ops(ops: list[RecordedOp], revision: str) -> StopImpact | None:
    """Map recorded operations to a stop impact, or ``None`` when additive.

    An annotation-only raw ``op.execute`` (no contraction token) is the
    false-positive class the record deliberately excludes; it is additive here.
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
        return StopImpact(kind="unresolved", summary=f"the gate could not execute upgrade(): {type(exc).__name__}: {exc}", revision=path.stem)
    return classify_stop_from_ops(ops, revision)
