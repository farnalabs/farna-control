"""Rename the Eval per-run-assertion entity to Check (ADR 075).

This is the schema half of the Eval->Check rename. The per-run assertion
(pass/fail with a threshold) is renamed ``Check``; ``Eval`` is freed for the
study evaluator (ADR 074). Policy Gate is untouched, and the check *type*
values (``model_judge``, ``regex``, ``json_schema``, ``custom_function``,
``guardrail``, ``human_set``) are unchanged - only the entity vocabulary moves.

What this migration does
------------------------
1. Renames the seven tables: ``evals``->``checks``, ``eval_suites``->
   ``check_suites``, ``eval_datasets``->``check_datasets``,
   ``eval_cases``->``check_cases``, ``eval_results``->``check_results``,
   ``eval_backfill_violations``->``check_backfill_violations``, and
   ``suite_runs``->``check_suite_runs`` (D3: a run of a check suite).
2. Renames every ``eval_*`` column on those and the referencing tables
   (``policy_gates``, ``policy_gate_decisions``, ``trigger_event_findings``,
   ``system_map_nodes``, ``feedback_records``, ``triggers``) plus the two
   non-prefixed holders ``agents.evals`` and ``variant_groups.degraded_evals``.
   ``evaluated_at`` is deliberately KEPT - it names the scoring act (D6).
3. Renames every constraint and index whose name carries the whole token
   ``eval``/``evals`` (so ``ck_evals_type``->``ck_checks_type``,
   ``fk_eval_results_eval_org``->``fk_check_results_check_org``,
   ``ix_eval_results_*``->``ix_check_results_*``, etc.). Whole-token matching
   leaves unrelated names such as ``ck_policy_gates_evaluation_mode`` and
   ``ix_eval_results_org_evaluated_at`` intact. Constraint-backed indexes follow
   their constraint; standalone indexes are renamed in a second pass.
4. Data backfills (bounded, pre-alpha scale): the terminal run status
   ``eval_failed``->``check_failed`` on ``runs`` and ``run_daily_facts``; the
   library primitive type and evidence producer/subject/key-prefix vocabulary;
   and the serialized JSON keys ``eval_definitions``/``eval_condition``/
   ``eval_name``/``eval_before_interrupt`` on ``pipelines.graph_nodes_json``,
   ``pipeline_snapshots.graph_json``, ``pipeline_edges.hitl_review_config`` and
   ``library_primitives.content_json``.
5. Swaps the CHECK *values* that named the entity, after the backfills so that
   the recreated constraints validate the existing rows: ``'eval_failed'``->
   ``'check_failed'`` in ``ck_runs_status`` and ``ck_run_daily_facts_status``;
   the ``'eval'`` primitive type in ``ck_library_primitives_type``; the
   ``'eval'`` evidence producer in ``ck_evidence_producer_type``.

In-flight run state
-------------------
The fired-gate stamp (``gated_eval_modes`` and its ``eval_id`` entry key) lives
in each run's CHECKPOINT state, which this migration cannot rewrite. A run can
wait days at a HITL gate. The state reader (``run_shape.py``) therefore ships a
14-day read-both shim (mirrors FAR-1104) that reads ``gated_check_modes`` first
and falls back to ``gated_eval_modes``, and ``check_id`` then ``eval_id``. The
graph/snapshot reader likewise accepts both JSON key spellings. Both the shim
and this backfill are required; either alone is insufficient (ADR 075 risk 2/3).

Safety
------
Table and column renames take ACCESS EXCLUSIVE but are metadata-only and
instant. The JSON backfills are ``replace()`` casts on small pre-alpha tables;
re-validate at scale before this is used on a large database. CHECK swaps are
drop+recreate and validate against existing rows (which the data update makes
satisfiable first). The migration runs on its own bind connection because a
fresh install creates these tables earlier in the same upgrade chain, so a
second connection cannot see them.

Downgrade
---------
Reverses every rename and data update. Run the reverse migration BEFORE
reverting the application code (the old code references the old names); the
read-both shim keeps a reverse migration safe while old-key runs may still
exist.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op

#: Identifier guard for the DDL built below (FAR-915 migration-fstring convention):
#: every interpolated table/column/constraint name must match this before it is
#: spliced into raw DDL. op.execute cannot bind parameters, so this is the guard.
_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Return *name* if it is a safe SQL identifier, else raise.

    All names in this migration are internal constants, but this guard keeps the
    interpolation safe-by-construction and satisfies the migration-fstring rule.
    """
    if not _IDENTIFIER_RE.match(name):
        raise ValueError(f"unsafe SQL identifier in rename migration: {name!r}")
    return name


revision: str = "0381_eval_to_check_rename"
down_revision: str | None = "0380_pipeline_create_idempotency"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


# ---------------------------------------------------------------------------
# Rename plans (old -> new). Only entity-bearing ``eval`` names move; the six
# check-type values and ``evaluated_at`` are deliberately excluded.
# ---------------------------------------------------------------------------

_TABLE_RENAMES = (
    ("evals", "checks"),
    ("eval_suites", "check_suites"),
    ("eval_datasets", "check_datasets"),
    ("eval_cases", "check_cases"),
    ("eval_results", "check_results"),
    ("eval_backfill_violations", "check_backfill_violations"),
    ("suite_runs", "check_suite_runs"),
)

# (table, old_column, new_column) - table is the POST-rename name for the
# renamed tables, the original name for the referencing tables.
_COLUMN_RENAMES = (
    ("checks", "eval_suite_id", "check_suite_id"),
    ("checks", "eval_type", "check_type"),
    ("check_suites", "eval_definition_ids", "check_definition_ids"),
    ("check_results", "eval_id", "check_id"),
    ("check_results", "eval_definition_version", "check_definition_version"),
    ("check_backfill_violations", "eval_definition_id", "check_definition_id"),
    ("check_backfill_violations", "eval_name", "check_name"),
    ("check_backfill_violations", "eval_type", "check_type"),
    ("policy_gates", "eval_id", "check_id"),
    ("policy_gate_decisions", "eval_id", "check_id"),
    ("policy_gate_decisions", "eval_result_id", "check_result_id"),
    ("trigger_event_findings", "eval_id", "check_id"),
    ("system_map_nodes", "eval_id", "check_id"),
    ("feedback_records", "eval_gap", "check_gap"),
    ("triggers", "eval_suite_id", "check_suite_id"),
    ("agents", "evals", "checks"),
    ("variant_groups", "degraded_evals", "degraded_checks"),
)


def _column_exists(conn: sa.Connection, table: str, column: str) -> bool:
    return bool(
        conn.execute(  # migration-gate: additive-sql
            sa.text("SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=:t AND column_name=:c"),
            {"t": table, "c": column},
        ).scalar()
    )


#: Whole-token object renames. ``evaluated_at`` and ``evaluation_mode`` are
#: single tokens and deliberately stay untouched.
_OBJECT_RENAMES_UPGRADE = (("evals", "checks"), ("eval", "check"))
_OBJECT_RENAMES_DOWNGRADE = (("checks", "evals"), ("check", "eval"))
#: Pre-existing names that carry the ``check`` token but are not part of the
#: Eval->Check vocabulary: the run-suite "active check" index. The downgrade
#: token pass must leave them untouched.
_PRE_EXISTING_CHECK_NAMES = frozenset({"ix_suite_runs_active_check"})


def _rename_object_name(
    name: str,
    replacements: tuple[tuple[str, str], ...],
    *,
    exclude: frozenset[str] = frozenset(),
) -> str:
    """Apply whole-token renames to an object name (mirrors the SQL below)."""
    if name in exclude:
        return name
    for src, dst in replacements:
        pattern = rf"(^|_){re.escape(src)}(?=_|$)"

        def _replace(match: re.Match[str], replacement: str = dst) -> str:
            return f"{match.group(1)}{replacement}"

        name = re.sub(pattern, _replace, name)
    return name


def _token_rename_sql(replacements: tuple[tuple[str, str], ...]) -> str:
    """Build the PL/pgSQL statements that rewrite ``nn`` by whole tokens."""
    statements = []
    for src, dst in replacements:
        src_ident = _validate_identifier(src)
        dst_ident = _validate_identifier(dst)
        statements.append(rf"nn := regexp_replace(nn, '(^|_){src_ident}(?=_|$)', '\1{dst_ident}', 'g'); ")
    return "".join(statements)


def _exclude_clause(column: str, exclude: frozenset[str]) -> str:
    if not exclude:
        return ""
    names = ", ".join(f"'{_validate_identifier(name)}'" for name in sorted(exclude))
    return f"AND NOT ({column} = ANY(ARRAY[{names}])) "


def _rename_tables(conn: sa.Connection, mapping: tuple[tuple[str, str], ...]) -> None:
    for old, new in mapping:
        conn.execute(  # migration-gate: additive-sql
            sa.text(
                "DO $$ BEGIN "  # nosec B608 - identifiers are internal constants, guarded by to_regclass
                f"IF to_regclass('public.{old}') IS NOT NULL "
                f"AND to_regclass('public.{new}') IS NULL THEN "
                f"ALTER TABLE public.{old} RENAME TO {new}; "
                "END IF; END $$;"
            )
        )


def _rename_columns(conn: sa.Connection, mapping: tuple[tuple[str, str, str], ...]) -> None:
    for table, old, new in mapping:
        if _column_exists(conn, table, old) and not _column_exists(conn, table, new):
            conn.execute(  # migration-gate: additive-sql
                sa.text(
                    "ALTER TABLE public."  # nosec B608 - identifiers validated below
                    f"{_validate_identifier(table)} RENAME COLUMN "
                    f"{_validate_identifier(old)} TO {_validate_identifier(new)}"
                )
            )


def _rename_named_objects(
    conn: sa.Connection,
    replacements: tuple[tuple[str, str], ...],
    *,
    exclude: frozenset[str] = frozenset(),
) -> None:
    """Rename constraints/indexes whose names carry the old whole token.

    Whole-token matching keeps unrelated identifiers intact (for example
    ``ck_policy_gates_evaluation_mode`` and ``ix_eval_results_org_evaluated_at``).
    Constraints are renamed first (this also renames constraint-backed indexes),
    then any remaining standalone index still carrying the old token.
    """
    token_sql = _token_rename_sql(replacements)
    conn.execute(  # migration-gate: additive-sql
        sa.text(
            "DO $$ DECLARE r record; nn text; BEGIN "  # noqa: S608  # nosec B608 - internal rename constants only
            "FOR r IN SELECT conrelid::regclass::text AS tbl, conname FROM pg_constraint "
            "WHERE connamespace='public'::regnamespace " + _exclude_clause("conname", exclude) + "LOOP "
            f"nn := r.conname; {token_sql}"
            "IF nn <> r.conname THEN "
            "EXECUTE 'ALTER TABLE ' || r.tbl || ' RENAME CONSTRAINT ' || "
            "quote_ident(r.conname) || ' TO ' || quote_ident(nn); "
            "END IF; END LOOP; END $$;"
        )
    )
    conn.execute(  # migration-gate: additive-sql
        sa.text(
            "DO $$ DECLARE r record; nn text; BEGIN "  # noqa: S608  # nosec B608 - internal rename constants only
            "FOR r IN SELECT c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='i' " + _exclude_clause("c.relname", exclude) + "LOOP "
            f"nn := r.relname; {token_sql}"
            "IF nn <> r.relname THEN "
            "EXECUTE 'ALTER INDEX ' || quote_ident(r.relname) || ' RENAME TO ' || quote_ident(nn); "
            "END IF; END LOOP; END $$;"
        )
    )


#: Tenant-guard triggers on the renamed entity. Table/column renames preserve a
#: trigger's name and its ``enforce_same_organisation`` string arguments, so the
#: triggers must be recreated with the new table/column vocabulary (otherwise a
#: write after the rename resolves the old ``evals`` table and fails).
_TRIGGER_RENAMES_UPGRADE = (
    ("check_results", "trg_eval_results_eval_id_tenant", "trg_check_results_check_id_tenant", ("check_id", "organisation_id"), "checks", "check_id"),
    ("check_results", "trg_eval_results_run_id_tenant", "trg_check_results_run_id_tenant", ("run_id", "organisation_id"), "runs", "run_id"),
    ("system_map_nodes", "trg_system_map_nodes_eval_id_tenant", "trg_system_map_nodes_check_id_tenant", ("check_id", "organisation_id"), "checks", "check_id"),
)
_TRIGGER_RENAMES_DOWNGRADE = (
    ("eval_results", "trg_check_results_check_id_tenant", "trg_eval_results_eval_id_tenant", ("eval_id", "organisation_id"), "evals", "eval_id"),
    ("eval_results", "trg_check_results_run_id_tenant", "trg_eval_results_run_id_tenant", ("run_id", "organisation_id"), "runs", "run_id"),
    ("system_map_nodes", "trg_system_map_nodes_check_id_tenant", "trg_system_map_nodes_eval_id_tenant", ("eval_id", "organisation_id"), "evals", "eval_id"),
)


def _recreate_triggers(
    conn: sa.Connection,
    specs: tuple[tuple[str, str, str, tuple[str, ...], str, str], ...],
) -> None:
    """Recreate the tenant-guard triggers with the new name and target refs."""
    for table, old, new, columns, ref_table, ref_col in specs:
        tbl = _validate_identifier(table)
        old_ident = _validate_identifier(old)
        new_ident = _validate_identifier(new)
        column_list = ", ".join(_validate_identifier(column) for column in columns)
        ref_table_ident = _validate_identifier(ref_table)
        ref_col_ident = _validate_identifier(ref_col)
        conn.execute(  # migration-gate: additive-sql
            sa.text(
                "DO $$ BEGIN "  # noqa: S608  # nosec B608 - internal rename constants only
                f"IF EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='{old_ident}' AND tgrelid='public.{tbl}'::regclass) THEN "
                f"EXECUTE 'DROP TRIGGER {old_ident} ON public.{tbl}'; "
                "END IF; "
                f"IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='{new_ident}' AND tgrelid='public.{tbl}'::regclass) THEN "
                f"EXECUTE 'CREATE TRIGGER {new_ident} BEFORE INSERT OR UPDATE OF {column_list} ON public.{tbl} "
                f"FOR EACH ROW EXECUTE FUNCTION public.enforce_same_organisation(''{ref_table_ident}'', ''{ref_col_ident}'')'; "
                "END IF; END $$;"
            )
        )


def _replace_check_value(conn: sa.Connection, table: str, constraint: str, old: str, new: str) -> None:
    """Drop+recreate a CHECK, rewriting ``old`` -> ``new`` in its definition.

    ``old``/``new`` are plain tokens (e.g. ``eval_failed`` or ``eval``) inlined
    into the PL/pgSQL body - bind parameters cannot appear inside ``DO $$``.
    Callers must backfill the data BEFORE calling this, or PostgreSQL rejects
    the recreated constraint against rows still holding the old value.
    """
    conn.execute(  # migration-gate: additive-sql
        sa.text(
            "DO $$ DECLARE d text; BEGIN "  # noqa: S608  # nosec B608 - internal rename constants only
            "SELECT pg_get_constraintdef(oid) INTO d FROM pg_constraint "
            f"WHERE conrelid='{table}'::regclass AND conname='{constraint}'; "
            f"IF d IS NOT NULL AND position('{old}' in d) > 0 THEN "
            f"ALTER TABLE {table} DROP CONSTRAINT {constraint}; "
            f"EXECUTE 'ALTER TABLE {table} ADD CONSTRAINT {constraint} ' "
            f"|| replace(d, '{old}', '{new}'); "
            "END IF; END $$;"
        )
    )


def _rename_json_keys(conn: sa.Connection, table: str, column: str, src: str, dst: str, keys: tuple[str, ...]) -> None:
    """Rename quoted JSON object keys ``keys`` from old to new spelling."""
    tbl = _validate_identifier(table)
    col = _validate_identifier(column)
    cast = column_type(column)
    for key in keys:
        conn.execute(  # migration-gate: data-only
            sa.text(
                "UPDATE public."  # noqa: S608  # nosec B608 - identifiers validated, :old/:new bound
                f"{tbl} SET {col} = replace({col}::text, :old, :new)::{cast} "
                f"WHERE {col} IS NOT NULL AND position(:old in {col}::text) > 0"
            ),
            {"old": f'"{key}"', "new": f'"{key.replace(src, dst, 1)}"'},
        )


def column_type(column: str) -> str:  # pragma: no cover - constant helper
    return "jsonb" if column != "hitl_review_config" else "json"


_GRAPH_KEYS = ("eval_definitions", "eval_condition", "eval_name", "eval_before_interrupt")
_CHECK_GRAPH_KEYS = tuple(key.replace("eval", "check", 1) for key in _GRAPH_KEYS)


def upgrade() -> None:
    conn = op.get_bind()

    _rename_tables(conn, _TABLE_RENAMES)
    _rename_columns(conn, _COLUMN_RENAMES)
    _rename_named_objects(conn, _OBJECT_RENAMES_UPGRADE)
    _recreate_triggers(conn, _TRIGGER_RENAMES_UPGRADE)

    # Terminal run-status data (terminal-only; no in-flight run is mid-transition).
    conn.execute(sa.text("UPDATE public.runs SET status='check_failed' WHERE status='eval_failed'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.run_daily_facts SET status='check_failed' WHERE status='eval_failed'"))  # migration-gate: data-only

    # Library primitive type and evidence producer vocabulary.
    conn.execute(sa.text("UPDATE public.library_primitives SET primitive_type='check' WHERE primitive_type='eval'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.evidence SET producer_type='check' WHERE producer_type='eval'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.evidence SET subject_type='check' WHERE subject_type='eval'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.evidence SET key = 'check_' || substr(key, 6) WHERE key LIKE 'eval!_%' ESCAPE '!'"))  # migration-gate: data-only

    # Serialized graph / snapshot / edge / library JSON keys.
    _rename_json_keys(conn, "pipelines", "graph_nodes_json", "eval", "check", _GRAPH_KEYS)
    _rename_json_keys(conn, "pipeline_snapshots", "graph_json", "eval", "check", _GRAPH_KEYS)
    _rename_json_keys(conn, "pipeline_edges", "hitl_review_config", "eval", "check", _GRAPH_KEYS)
    _rename_json_keys(conn, "library_primitives", "content_json", "eval", "check", ("eval_definitions",))

    # CHECK *values* (the names may not contain ``eval``, so they need an
    # explicit definition rewrite). This MUST run after the backfills above:
    # ADD CONSTRAINT validates existing rows, so a row still holding
    # ``eval_failed`` or ``'eval'`` would abort the migration.
    _replace_check_value(conn, "runs", "ck_runs_status", "eval_failed", "check_failed")
    _replace_check_value(conn, "run_daily_facts", "ck_run_daily_facts_status", "eval_failed", "check_failed")
    _replace_check_value(conn, "library_primitives", "ck_library_primitives_type", "eval", "check")
    _replace_check_value(conn, "evidence", "ck_evidence_producer_type", "eval", "check")


def downgrade() -> None:
    conn = op.get_bind()

    # Reverse the JSON key backfills first (tables still carry their new names).
    _rename_json_keys(conn, "pipelines", "graph_nodes_json", "check", "eval", _CHECK_GRAPH_KEYS)
    _rename_json_keys(conn, "pipeline_snapshots", "graph_json", "check", "eval", _CHECK_GRAPH_KEYS)
    _rename_json_keys(conn, "pipeline_edges", "hitl_review_config", "check", "eval", _CHECK_GRAPH_KEYS)
    _rename_json_keys(conn, "library_primitives", "content_json", "check", "eval", ("check_definitions",))

    # Reverse the evidence key prefix and producer/subject vocabulary.
    conn.execute(sa.text("UPDATE public.evidence SET key = 'eval_' || substr(key, 7) WHERE key LIKE 'check!_%' ESCAPE '!'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.evidence SET producer_type='eval' WHERE producer_type='check'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.evidence SET subject_type='eval' WHERE subject_type='check'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.library_primitives SET primitive_type='eval' WHERE primitive_type='check'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.run_daily_facts SET status='eval_failed' WHERE status='check_failed'"))  # migration-gate: data-only
    conn.execute(sa.text("UPDATE public.runs SET status='eval_failed' WHERE status='check_failed'"))  # migration-gate: data-only

    # Reverse the CHECK *value* rewrites.
    _replace_check_value(conn, "runs", "ck_runs_status", "check_failed", "eval_failed")
    _replace_check_value(conn, "run_daily_facts", "ck_run_daily_facts_status", "check_failed", "eval_failed")
    _replace_check_value(conn, "library_primitives", "ck_library_primitives_type", "check", "eval")
    _replace_check_value(conn, "evidence", "ck_evidence_producer_type", "check", "eval")

    # Reverse the identifier renames (whole tokens only; keep pre-existing
    # names that independently contain ``check``).
    _rename_named_objects(conn, _OBJECT_RENAMES_DOWNGRADE, exclude=_PRE_EXISTING_CHECK_NAMES)
    _rename_columns(
        conn,
        tuple((table, new, old) for table, old, new in _COLUMN_RENAMES),
    )
    _rename_tables(conn, tuple((new, old) for old, new in _TABLE_RENAMES))
    _recreate_triggers(conn, _TRIGGER_RENAMES_DOWNGRADE)
