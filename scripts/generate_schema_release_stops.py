#!/usr/bin/env python3
"""Generate the released-version upgrade-stop record (FAR-3154).

For every consecutive pair of published ``bundle-vX.Y.Z`` release tags, this
script runs the migration gate (``scripts/migration_gate.py``) over the
migration files that pair *adds*. A migration the gate rejects for a genuine
non-additive reason is recorded against the release that introduced it.

The annotation-only false-positive class is deliberately excluded: an
unannotated raw ``op.execute`` with no contraction token is additive DDL/DML the
gate cannot classify (for example the role-guarded ``GRANT`` blocks in 0373 and
0374), so it does not make a release an upgrade stop. A raw SQL statement that
*does* contain a contraction token (a ``DO`` block with ``RENAME``, a
``DROP TABLE``, ...) is genuine and is recorded.

Tags are resolved from git, never from a hard-coded list. The script needs a
clone with the ``bundle-vX.Y.Z`` tags (``git fetch --tags``) and the backend
environment (the gate imports Alembic and SQLAlchemy); it never uses the network
itself.

Usage::

    python scripts/generate_schema_release_stops.py            # check
    python scripts/generate_schema_release_stops.py --write    # regenerate
"""

from __future__ import annotations

import argparse
import importlib.util
import itertools
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
RECORD_PATH = BACKEND_SRC / "farna" / "schema_release" / "record.py"
DOCS_PATH = REPO_ROOT / "docs" / "upgrade-process.md"
DOCS_BEGIN = "<!-- schema-release-stops:begin -->"
DOCS_END = "<!-- schema-release-stops:end -->"

# Import the record data model with the same module identity the committed
# record uses, so generated entries compare equal to the committed dataclass.
sys.path.insert(0, str(BACKEND_SRC))
from farna.schema_release.model import ReleaseStop


def _load_gate() -> Any:
    """Load scripts/migration_gate.py by path (it is a script, not a package)."""
    gate_path = REPO_ROOT / "scripts" / "migration_gate.py"
    spec = importlib.util.spec_from_file_location("migration_gate_for_stops", gate_path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load the migration gate from {gate_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GATE = _load_gate()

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
class _Impact:
    kind: str
    summary: str


def _tag_key(tag: str) -> tuple[int, int, int]:
    match = GATE._BUNDLE_TAG_RE.match(tag)
    if match is None:
        raise SystemExit(f"not a published release tag: {tag}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _version(tag: str) -> str:
    return tag[len("bundle-v") :]


def release_tags() -> list[str]:
    """Every published ``bundle-vX.Y.Z`` tag, oldest first, resolved from git."""
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "tag", "--list", "bundle-v*"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"git tag failed: {result.stderr.strip()}")
    tags = sorted(
        (tag for tag in result.stdout.splitlines() if GATE._BUNDLE_TAG_RE.match(tag)),
        key=_tag_key,
    )
    if not tags:
        raise SystemExit("no bundle-vX.Y.Z release tags in this clone; run `git fetch --tags` first")
    return tags


def release_versions() -> tuple[str, ...]:
    """The tagged release versions in order, without the ``bundle-v`` prefix."""
    return tuple(_version(tag) for tag in release_tags())


def _sql_texts(ops: list[Any]) -> tuple[list[str], dict[int, str]]:
    texts: list[str] = []
    by_line: dict[int, str] = {}
    for op in ops:
        if op.name not in {"execute", "bind.execute"}:
            continue
        if not op.args:
            continue
        sql = GATE._sql_text(op.args[0])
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
        token = GATE._find_contraction(sql)
        if token is None:
            # Annotation-only false positive: additive SQL the gate
            # cannot model, not a non-additive change.
            return None
        return _kind_for_token(token, sql_texts, ops)
    if violation.operation in _OPERATION_STOPS:
        return _kind_for_operation(violation, sql_texts, ops)
    return "unresolved"


def _impact_for_file(head: str, relative_path: str) -> _Impact | None:
    """Classify one added migration; ``None`` means it is not an upgrade stop."""
    with tempfile.TemporaryDirectory(prefix="schema-release-stops-") as tmp:
        staged = GATE.materialise_from_ref(head, relative_path, Path(tmp) / Path(relative_path).name)
        try:
            revision, ops = GATE._run_upgrade(staged)
        except Exception as exc:  # fail closed as an unresolved stop
            return _Impact(kind="unresolved", summary=f"the gate could not execute upgrade(): {type(exc).__name__}: {exc}")

        violations = GATE.classify_ops(ops, revision)
        sql_texts, sql_by_line = _sql_texts(ops)
        kinds: list[str] = []
        for violation in violations:
            kind = _kind_for_violation(violation, sql_texts, sql_by_line, ops)
            if kind is not None:
                kinds.append(kind)

    ordered = _ordered_kinds(kinds)
    if not ordered:
        return None
    return _Impact(
        kind=", ".join(ordered),
        summary="; ".join(_KIND_SUMMARY[kind] for kind in ordered),
    )


def build_stops() -> tuple[ReleaseStop, ...]:
    """Rebuild the stop entries from the git release pairs."""
    tags = release_tags()
    stops: list[ReleaseStop] = []
    for base, head in itertools.pairwise(tags):
        release = _version(head)
        minimum_upgrade_from = _version(base)
        for relative_path in GATE.added_migration_files(base, head):
            impact = _impact_for_file(head, relative_path)
            if impact is None:
                continue
            stops.append(
                ReleaseStop(
                    version=release,
                    migration=Path(relative_path).stem,
                    path=relative_path,
                    kind=impact.kind,
                    summary=impact.summary,
                    minimum_upgrade_from=minimum_upgrade_from,
                )
            )
    return tuple(sorted(stops, key=lambda stop: (_tag_key("bundle-v" + stop.version), stop.migration)))


def _identifier_slug(text: str) -> str:
    """A stable, valid Python-identifier fragment for a literal's constant name."""
    slug = re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_").upper()
    return slug[:48].rstrip("_") or "VALUE"


def _shared_kind_constants(stops: tuple[ReleaseStop, ...]) -> dict[str, str]:
    """Constants for ``kind``/``summary`` literals repeated across stops.

    SonarCloud S1192 flags a string literal used three or more times. A generated
    record repeats a composite kind (and its summary) whenever several releases
    carry the same shape of non-additive migration, so each repeated kind/summary
    is emitted once as a module constant and referenced from its entries.
    """
    counts = Counter(stop.kind for stop in stops)
    summaries: dict[str, set[str]] = {}
    for stop in stops:
        summaries.setdefault(stop.kind, set()).add(stop.summary)
    repeated = [kind for kind, count in counts.items() if count > 1 and len(summaries[kind]) == 1]
    names: dict[str, str] = {}
    used: set[str] = set()
    for kind in repeated:
        base = f"KIND_{_identifier_slug(kind)}"
        name, suffix = base, 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        names[kind] = name
    return names


def render_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...]) -> str:
    """Render the generated ``record.py`` module."""
    constant_names = _shared_kind_constants(stops)
    summaries: dict[str, str] = {}
    for stop in stops:
        summaries.setdefault(stop.kind, stop.summary)

    lines = [
        '"""Released-version upgrade-stop record (FAR-3154).',
        "",
        "GENERATED by scripts/generate_schema_release_stops.py from the published",
        "bundle-vX.Y.Z git tags and the migration gate. Do not edit by hand: run",
        "`python scripts/generate_schema_release_stops.py --write` instead.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from farna.schema_release.model import ReleaseStop",
        "",
        "RELEASE_VERSIONS: tuple[str, ...] = (",
    ]
    lines.extend(f"    {json.dumps(version)}," for version in versions)
    lines.extend(
        [
            ")",
            "",
        ]
    )
    for kind, name in constant_names.items():
        lines.append(f"{name}: str = {json.dumps(kind)}")
        lines.append(f"{name}_SUMMARY: str = {json.dumps(summaries[kind])}")
    if constant_names:
        lines.append("")
    lines.extend(
        [
            "RELEASE_STOPS: tuple[ReleaseStop, ...] = (",
        ]
    )
    for stop in stops:
        const_name = constant_names.get(stop.kind)
        kind_expr = const_name if const_name is not None else json.dumps(stop.kind)
        summary_expr = f"{const_name}_SUMMARY" if const_name is not None else json.dumps(stop.summary)
        lines.extend(
            [
                "    ReleaseStop(",
                f"        version={json.dumps(stop.version)},",
                f"        migration={json.dumps(stop.migration)},",
                f"        path={json.dumps(stop.path)},",
                f"        kind={kind_expr},",
                f"        summary={summary_expr},",
                f"        minimum_upgrade_from={json.dumps(stop.minimum_upgrade_from)},",
                "    ),",
            ]
        )
    lines.extend([")", ""])
    return "\n".join(lines)


def render_docs_block(stops: tuple[ReleaseStop, ...]) -> str:
    """Render the documentation table between its machine-checked markers."""
    lines = [
        DOCS_BEGIN,
        "| Target release | Migration | Kind | Minimum upgrade from |",
        "|---|---|---|---|",
    ]
    lines.extend(f"| v{stop.version} | `{stop.migration}` | {stop.kind} | v{stop.minimum_upgrade_from} |" for stop in stops)
    lines.append(DOCS_END)
    return "\n".join(lines)


def _replace_docs_block(text: str, block: str) -> str:
    start = text.index(DOCS_BEGIN)
    end = text.index(DOCS_END) + len(DOCS_END)
    return text[:start] + block + text[end:]


def check_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...]) -> list[str]:
    problems: list[str] = []
    expected = render_record(versions, stops)
    actual = RECORD_PATH.read_text(encoding="utf-8")
    if actual != expected:
        problems.append(f"{RECORD_PATH.relative_to(REPO_ROOT)} is stale; run --write")
    docs = DOCS_PATH.read_text(encoding="utf-8")
    if DOCS_BEGIN not in docs or DOCS_END not in docs:
        problems.append(f"{DOCS_PATH.relative_to(REPO_ROOT)} has no {DOCS_BEGIN} block; run --write")
    elif render_docs_block(stops) not in docs:
        problems.append(f"{DOCS_PATH.relative_to(REPO_ROOT)} upgrade-stop table is stale; run --write")
    return problems


def write_record(versions: tuple[str, ...], stops: tuple[ReleaseStop, ...]) -> None:
    RECORD_PATH.write_text(render_record(versions, stops), encoding="utf-8")
    docs = DOCS_PATH.read_text(encoding="utf-8")
    DOCS_PATH.write_text(_replace_docs_block(docs, render_docs_block(stops)), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild or check the released-version upgrade-stop record.")
    parser.add_argument("--write", action="store_true", help="regenerate record.py and the docs table")
    args = parser.parse_args(argv)

    versions = release_versions()
    stops = build_stops()
    if args.write:
        write_record(versions, stops)
        print(f"wrote {RECORD_PATH.relative_to(REPO_ROOT)} ({len(stops)} stop migration(s))")
        print(f"updated the upgrade-stop table in {DOCS_PATH.relative_to(REPO_ROOT)}")
        return 0

    problems = check_record(versions, stops)
    if problems:
        print("schema-release-stops: record is stale", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"schema-release-stops: up to date ({len(stops)} stop migration(s) across {len(versions)} releases)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
