"""Eval -> Check rename, R1 expand-only compatibility migration (ADR 075).

This is the additive R1 half of the Eval -> Check rename. The previous release
and the next release are expected to serve the same database during a rolling
deploy, so this migration NEVER renames, drops, or narrows a legacy object. It
only adds the Check-era schema and keeps the legacy and new spellings in sync
until a later R2 contract release removes the compatibility layer.

What this migration adds
------------------------
1. Seven brand-new Check tables with the final Check-era shape (columns, PKs,
   defaults, FKs, uniques, checks, indexes, RLS policies and role grants):
   ``checks``, ``check_suites``, ``check_datasets``, ``check_cases``,
   ``check_results``, ``check_backfill_violations`` and ``check_suite_runs``.
   Their UUID ids use the same shared ``gen_random_uuid()`` default as the
   legacy tables, so neither side can allocate a colliding id and existing rows
   keep their legacy id when mirrored into the new table.
2. New nullable Check-era columns on the eight referencing legacy tables:
   ``policy_gates.check_id``, ``policy_gate_decisions.check_id`` /
   ``check_result_id``, ``trigger_event_findings.check_id``,
   ``system_map_nodes.check_id``, ``feedback_records.check_gap``,
   ``triggers.check_suite_id``, ``agents.checks`` and
   ``variant_groups.degraded_checks``. Legacy columns are left untouched.
3. Bounded, idempotent backfills from legacy rows into the new tables and
   columns (primary-key anti-joins + ``ON CONFLICT DO NOTHING`` for inserts,
   ``WHERE new_col IS NULL`` for column copies).
4. Temporary bidirectional compatibility triggers/functions:
   * row-mirroring triggers between each legacy/new table pair (INSERT, UPDATE
     and DELETE, shared ids, recursion guard via a transaction-local GUC);
   * BEFORE INSERT/UPDATE pair-sync triggers keeping each legacy/new column
     pair populated from whichever side the writer supplied;
   * a recursive JSON key mirror that keeps both the legacy ``eval_*`` and new
     ``check_*`` spellings in stored pipeline/snapshot/edge/library JSON;
   * an evidence-vocabulary compatibility trigger that maps new Check-era raw
     writes (producer ``check``, subject ``check``, ``check_`` key prefix) onto
     the legacy storable vocabulary (``eval`` / ``eval_``) so they satisfy the
     legacy CHECK constraint and keep the legacy key prefix;
   * tenant-guard triggers on the new Check tables / the new check_id column
     using the existing ``enforce_same_organisation`` function.

Known R1 constraint limit (deliberately NOT worked around)
-----------------------------------------------------------
The legacy CHECK constraints on ``runs.status`` / ``run_daily_facts.status``
(``eval_failed``), ``library_primitives.primitive_type`` (``eval``) and
``evidence.producer_type`` (``eval``) reject the new Check vocabulary
(``check_failed`` / ``check``). Widening a CHECK requires dropping and
recreating it, which is contraction and is forbidden in an expand-only R1
migration (and rejected by the migration gate). This migration therefore does
NOT rewrite those constrained stored values and does NOT install a trigger that
would silently mask a value rewrite; the R1 application layer keeps storing the
legacy vocabulary and translates at its boundary. The evidence compatibility
trigger normalizes new raw Check-era writes onto the legacy stored vocabulary
(``check`` -> ``eval`` producer/subject, ``check_`` -> ``eval_`` key prefix)
without rewriting existing rows, so legacy rows and legacy app instances keep
working unchanged. The CHECK relaxations, value rewrites and contract cleanup
belong to the later R2 contract release.

Downgrade
---------
Removes ONLY the objects this R1 migration added (new triggers/functions, new
indexes/constraints/columns on legacy tables, and the seven new tables). No
legacy table, column, constraint, trigger or function is touched. Dropping the
new columns is DATA LOSS for Check-era data written after this migration.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0386_eval_to_check_rename"
down_revision: str | None = "0385_run_binding_snapshots"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Return a safe SQL identifier for migration f-string interpolation (FAR-915)."""
    if not _IDENTIFIER_RE.match(name):
        raise ValueError(f"unsafe SQL identifier in Check-rename migration: {name!r}")
    return name


_UUID_DEFAULT_SQL = "gen_random_uuid()"
_ORGANISATIONS_ID_FK = "organisations.id"
_TEAMS_ID_FK = "teams.id"
_ACCOUNTS_ID_FK = "accounts.id"
_SET_NULL_ONDELETE = "SET NULL"
_ACTIVE_ROW_PREDICATE_SQL = "deleted_at IS NULL"
_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")
_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""
_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.__TABLE__ OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_RECURSION_GUARD_SETTING = "app.r1_check_rename_sync"

#: Legacy -> new table names. Retained under the historical constant name for
#: baseline-coverage tests; the migration CREATES the new tables and mirrors
#: the old ones instead of renaming anything.
_TABLE_RENAMES: tuple[tuple[str, str], ...] = (
    ("evals", "checks"),
    ("eval_suites", "check_suites"),
    ("eval_datasets", "check_datasets"),
    ("eval_cases", "check_cases"),
    ("eval_results", "check_results"),
    ("eval_backfill_violations", "check_backfill_violations"),
    ("suite_runs", "check_suite_runs"),
)

#: (legacy table, legacy column, new table, new column) for the renamed-table
#: column pairs. ``None`` new table means the table keeps its legacy name.
_COLUMN_RENAMES: tuple[tuple[str, str, str], ...] = (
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

#: Column pairs on shared legacy tables that stay in the same table and are
#: synchronised in place by a BEFORE INSERT/UPDATE trigger.
_SHARED_COLUMN_PAIRS: tuple[tuple[str, str, str], ...] = (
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

#: Complete mirrored column mapping for every legacy/new table pair. The list
#: order is identical on both sides and every renamed column is mapped here.
_ROW_MIRROR_PAIRS: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    (
        "evals",
        "checks",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("version", "version"),
            ("pre_version_raw", "pre_version_raw"),
            ("pipeline_id", "pipeline_id"),
            ("node_id", "node_id"),
            ("name", "name"),
            ("suite_id", "suite_id"),
            ("eval_suite_id", "check_suite_id"),
            ("account_id", "account_id"),
            ("eval_type", "check_type"),
            ("config_json", "config_json"),
            ("pass_threshold", "pass_threshold"),
            ("deleted_at", "deleted_at"),
            ("deleted_by", "deleted_by"),
            ("acceptance_rate", "acceptance_rate"),
            ("is_muted", "is_muted"),
            ("muted_at", "muted_at"),
            ("muted_by", "muted_by"),
            ("mute_threshold", "mute_threshold"),
            ("mute_min_outcomes", "mute_min_outcomes"),
        ),
    ),
    (
        "eval_suites",
        "check_suites",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("owner_team_id", "owner_team_id"),
            ("visibility", "visibility"),
            ("name", "name"),
            ("description", "description"),
            ("eval_definition_ids", "check_definition_ids"),
            ("input_set_ref", "input_set_ref"),
            ("legacy_suite_id", "legacy_suite_id"),
            ("version", "version"),
            ("pre_version_raw", "pre_version_raw"),
            ("baseline_window", "baseline_window"),
            ("minimum_delta", "minimum_delta"),
            ("cooldown", "cooldown"),
        ),
    ),
    (
        "eval_datasets",
        "check_datasets",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("owner_team_id", "owner_team_id"),
            ("visibility", "visibility"),
            ("name", "name"),
            ("version", "version"),
            ("deleted_at", "deleted_at"),
            ("deleted_by", "deleted_by"),
        ),
    ),
    (
        "eval_cases",
        "check_cases",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("dataset_id", "dataset_id"),
            ("input_hash", "input_hash"),
            ("deleted_at", "deleted_at"),
            ("deleted_by", "deleted_by"),
            ("input_payload", "input_payload"),
            ("expected_output", "expected_output"),
        ),
    ),
    (
        "eval_results",
        "check_results",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("run_id", "run_id"),
            ("suite_run_id", "suite_run_id"),
            ("node_id", "node_id"),
            ("eval_id", "check_id"),
            ("eval_definition_version", "check_definition_version"),
            ("passed", "passed"),
            ("outcome", "outcome"),
            ("score", "score"),
            ("judge_result_json", "judge_result_json"),
            ("judge_confidence_kind", "judge_confidence_kind"),
            ("error_code", "error_code"),
            ("detail", "detail"),
            ("observed", "observed"),
            ("evaluated_at", "evaluated_at"),
            ("resolution", "resolution"),
            ("resolution_reason", "resolution_reason"),
            ("resolved_at", "resolved_at"),
            ("resolved_by", "resolved_by"),
        ),
    ),
    (
        "eval_backfill_violations",
        "check_backfill_violations",
        (
            ("id", "id"),
            ("migration_revision", "migration_revision"),
            ("eval_definition_id", "check_definition_id"),
            ("eval_name", "check_name"),
            ("eval_type", "check_type"),
            ("node_id", "node_id"),
            ("violated_exclusions", "violated_exclusions"),
            ("created_at", "created_at"),
        ),
    ),
    (
        "suite_runs",
        "check_suite_runs",
        (
            ("id", "id"),
            ("organisation_id", "organisation_id"),
            ("created_at", "created_at"),
            ("updated_at", "updated_at"),
            ("owner_team_id", "owner_team_id"),
            ("owner_unresolved", "owner_unresolved"),
            ("suite_id", "suite_id"),
            ("dataset_id", "dataset_id"),
            ("dataset_version", "dataset_version"),
            ("definition_checksum", "definition_checksum"),
            ("model_backend_id", "model_backend_id"),
            ("scenario_signature", "scenario_signature"),
            ("baseline_tuple", "baseline_tuple"),
            ("baseline_run_id", "baseline_run_id"),
            ("baseline_locked", "baseline_locked"),
            ("state", "state"),
            ("version", "version"),
            ("total_cases", "total_cases"),
            ("passed_cases", "passed_cases"),
            ("failed_cases", "failed_cases"),
            ("excluded_case_count", "excluded_case_count"),
            ("total_cost_usd", "total_cost_usd"),
            ("claimed_cost", "claimed_cost"),
            ("comparison_json", "comparison_json"),
            ("regressed", "regressed"),
            ("notified_at", "notified_at"),
            ("completed_at", "completed_at"),
            ("error_detail", "error_detail"),
            ("extra", "extra"),
        ),
    ),
)

_ORG_POLICY_TABLES: tuple[str, ...] = (
    "checks",
    "check_cases",
    "check_results",
    "check_suite_runs",
)
_TEAM_POLICY_TABLES: tuple[str, ...] = (
    "check_suites",
    "check_datasets",
)
_FORCE_RLS_TABLES: tuple[str, ...] = (
    "checks",
    "check_cases",
    "check_datasets",
    "check_suites",
    "check_suite_runs",
)
_NEW_TABLES: tuple[str, ...] = tuple(new for _old, new in _TABLE_RENAMES)

_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.{table} USING ((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid))"
_TEAM_POLICY_SQL = (
    "CREATE POLICY rls_team_isolation ON public.{table} USING ("
    "((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid) AND ("
    "((visibility)::text = 'org'::text) OR (visibility IS NULL) OR (owner_team_id IS NULL) OR "
    "(owner_team_id IN ( SELECT team_memberships.team_id FROM public.team_memberships "
    "WHERE (team_memberships.account_id = (NULLIF(current_setting('app.user_id'::text, true), ''::text))::uuid))) "
    "OR (NULLIF(current_setting('app.org_role'::text, true), ''::text) = 'admin'::text) "
    "OR (NULLIF(current_setting('app.execution_context'::text, true), ''::text) = 'true'::text))))"
)

_JSON_KEYS = (
    ("eval_definitions", "check_definitions"),
    ("eval_condition", "check_condition"),
    ("eval_name", "check_name"),
    ("eval_before_interrupt", "check_before_interrupt"),
)

_JSON_DUAL_FUNCTION_SQL = """
CREATE FUNCTION public.r1_dual_vocab_json(doc jsonb) RETURNS jsonb
    LANGUAGE plpgsql IMMUTABLE
    AS $$
DECLARE
    k text;
    v jsonb;
    result jsonb;
BEGIN
    IF doc IS NULL THEN
        RETURN NULL;
    END IF;
    IF jsonb_typeof(doc) = 'object' THEN
        result := '{}'::jsonb;
        FOR k, v IN SELECT key, value FROM jsonb_each(doc) LOOP
            result := result || jsonb_build_object(k, public.r1_dual_vocab_json(v));
        END LOOP;
        IF result ? 'check_definitions' THEN
            result := jsonb_set(result, '{eval_definitions}', result -> 'check_definitions');
        ELSIF result ? 'eval_definitions' THEN
            result := jsonb_set(result, '{check_definitions}', result -> 'eval_definitions');
        END IF;
        IF result ? 'check_condition' THEN
            result := jsonb_set(result, '{eval_condition}', result -> 'check_condition');
        ELSIF result ? 'eval_condition' THEN
            result := jsonb_set(result, '{check_condition}', result -> 'eval_condition');
        END IF;
        IF result ? 'check_name' THEN
            result := jsonb_set(result, '{eval_name}', result -> 'check_name');
        ELSIF result ? 'eval_name' THEN
            result := jsonb_set(result, '{check_name}', result -> 'eval_name');
        END IF;
        IF result ? 'check_before_interrupt' THEN
            result := jsonb_set(result, '{eval_before_interrupt}', result -> 'check_before_interrupt');
        ELSIF result ? 'eval_before_interrupt' THEN
            result := jsonb_set(result, '{check_before_interrupt}', result -> 'eval_before_interrupt');
        END IF;
        RETURN result;
    ELSIF jsonb_typeof(doc) = 'array' THEN
        IF jsonb_array_length(doc) = 0 THEN
            RETURN doc;
        END IF;
        SELECT jsonb_agg(public.r1_dual_vocab_json(value)) INTO result FROM jsonb_array_elements(doc);
        RETURN COALESCE(result, '[]'::jsonb);
    END IF;
    RETURN doc;
END $$;
""".strip()

_JSON_SYNC_SPECS: tuple[tuple[str, str, str], ...] = (
    ("pipelines", "graph_nodes_json", "json"),
    ("pipeline_snapshots", "graph_json", "jsonb"),
    ("pipeline_edges", "hitl_review_config", "json"),
    ("library_primitives", "content_json", "jsonb"),
)

_PAIR_SYNC_FUNCTION_SQL = """
CREATE FUNCTION public.r1_sync_column_pair() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    old_col text := TG_ARGV[0];
    new_col text := TG_ARGV[1];
    src jsonb := to_jsonb(NEW);
    old_src jsonb;
    old_val jsonb := src -> old_col;
    new_val jsonb := src -> new_col;
    old_null boolean := old_val IS NULL OR old_val = 'null'::jsonb;
    new_null boolean := new_val IS NULL OR new_val = 'null'::jsonb;
    old_changed boolean;
    new_changed boolean;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF new_null AND NOT old_null THEN
            NEW := jsonb_populate_record(NEW, jsonb_build_object(new_col, old_val));
        ELSIF old_null AND NOT new_null THEN
            NEW := jsonb_populate_record(NEW, jsonb_build_object(old_col, new_val));
        ELSIF NOT new_null AND NOT old_null AND old_val IS DISTINCT FROM new_val THEN
            NEW := jsonb_populate_record(NEW, jsonb_build_object(old_col, new_val));
        END IF;
        RETURN NEW;
    END IF;
    old_src := to_jsonb(OLD);
    old_changed := (src -> old_col) IS DISTINCT FROM (old_src -> old_col);
    new_changed := (src -> new_col) IS DISTINCT FROM (old_src -> new_col);
    IF new_changed AND NOT old_changed THEN
        NEW := jsonb_populate_record(NEW, jsonb_build_object(old_col, new_val));
    ELSIF old_changed AND NOT new_changed THEN
        NEW := jsonb_populate_record(NEW, jsonb_build_object(new_col, old_val));
    ELSIF old_changed AND new_changed AND old_val IS DISTINCT FROM new_val THEN
        NEW := jsonb_populate_record(NEW, jsonb_build_object(old_col, new_val));
    END IF;
    RETURN NEW;
END $$;
""".strip()

_EVIDENCE_SYNC_FUNCTION_SQL = """
CREATE FUNCTION public.r1_sync_evidence_vocabulary() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.producer_type = 'check' THEN
        NEW.producer_type := 'eval';
    END IF;
    IF NEW.subject_type = 'check' THEN
        NEW.subject_type := 'eval';
    END IF;
    IF NEW.key LIKE 'check!_%' ESCAPE '!' THEN
        NEW.key := 'eval_' || substr(NEW.key, 7);
    END IF;
    RETURN NEW;
END $$;
""".strip()


def _mirror_function_sql(
    src_table: str,
    dst_table: str,
    mapping: tuple[tuple[str, str], ...],
) -> str:
    """Create the mirror function SQL for one direction of a table pair."""
    src_table = _validate_identifier(src_table)
    dst_table = _validate_identifier(dst_table)
    mapping = tuple((_validate_identifier(src), _validate_identifier(dst)) for src, dst in mapping)
    ht = f"public.r1_sync_{src_table}_to_{dst_table}"
    dst_cols = ", ".join(dst for _src, dst in mapping)
    values = ", ".join(f"NEW.{src}" for src, _dst in mapping)
    updates = ", ".join(f"{dst} = EXCLUDED.{dst}" for _src, dst in mapping if dst != "id")
    return (
        f"CREATE FUNCTION {ht}() RETURNS trigger LANGUAGE plpgsql AS $$\n"  # noqa: S608  # nosec B608 - identifiers come from module constants
        "BEGIN\n"
        f"    IF current_setting('{_RECURSION_GUARD_SETTING}', true) = 'on' THEN\n"
        "        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;\n"
        "        RETURN NEW;\n"
        "    END IF;\n"
        f"    PERFORM set_config('{_RECURSION_GUARD_SETTING}', 'on', true);\n"
        "    IF TG_OP = 'DELETE' THEN\n"
        f"        DELETE FROM public.{dst_table} WHERE id = OLD.id;\n"
        "    ELSE\n"
        f"        INSERT INTO public.{dst_table} ({dst_cols}) VALUES ({values})\n"
        f"        ON CONFLICT (id) DO UPDATE SET {updates};\n"
        "    END IF;\n"
        f"    PERFORM set_config('{_RECURSION_GUARD_SETTING}', 'off', true);\n"
        "    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;\n"
        "    RETURN NEW;\n"
        "END $$;"
    )


def _mirror_trigger_sql(src_table: str, dst_table: str) -> str:
    src_table = _validate_identifier(src_table)
    dst_table = _validate_identifier(dst_table)
    return f"CREATE TRIGGER r1_sync_{src_table}_to_{dst_table} AFTER INSERT OR UPDATE OR DELETE ON public.{src_table} FOR EACH ROW EXECUTE FUNCTION public.r1_sync_{src_table}_to_{dst_table}()"


def _json_sync_function_sql(table: str, column: str, col_type: str) -> str:
    table = _validate_identifier(table)
    column = _validate_identifier(column)
    cast = "jsonb" if col_type == "jsonb" else "json"
    return f"CREATE FUNCTION public.r1_json_sync_{table}() RETURNS trigger LANGUAGE plpgsql AS $$\nBEGIN\n    IF NEW.{column} IS NOT NULL THEN\n        NEW.{column} := public.r1_dual_vocab_json(NEW.{column}::jsonb)::{cast};\n    END IF;\n    RETURN NEW;\nEND $$;"


def _json_sync_trigger_sql(table: str, column: str) -> str:
    table = _validate_identifier(table)
    column = _validate_identifier(column)
    return f"CREATE TRIGGER r1_sync_json_{table} BEFORE INSERT OR UPDATE OF {column} ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.r1_json_sync_{table}()"


def _pair_sync_trigger_name(table: str, new_col: str) -> str:
    return f"r1_sync_pair_{_validate_identifier(table)}_{_validate_identifier(new_col)}"


def _backfill_new_table_sql(old_table: str, new_table: str, mapping: tuple[tuple[str, str], ...]) -> str:
    old_table = _validate_identifier(old_table)
    new_table = _validate_identifier(new_table)
    mapping = tuple((_validate_identifier(src), _validate_identifier(dst)) for src, dst in mapping)
    new_cols = ", ".join(dst for _src, dst in mapping)
    old_cols = ", ".join(f"o.{src}" for src, _dst in mapping)
    return f"INSERT INTO public.{new_table} ({new_cols}) SELECT {old_cols} FROM public.{old_table} AS o WHERE NOT EXISTS (SELECT 1 FROM public.{new_table} AS n WHERE n.id = o.id) ON CONFLICT (id) DO NOTHING"  # noqa: S608  # nosec B608 - identifiers come from module constants


def _create_new_tables() -> None:
    # ---- check_suites -----------------------------------------------------
    op.create_table(
        "check_suites",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("owner_team_id", sa.Uuid(), nullable=True),
        sa.Column("visibility", sa.String(length=10), server_default="org", nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=True),
        sa.Column("check_definition_ids", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("input_set_ref", sa.String(length=255), nullable=True),
        sa.Column("legacy_suite_id", sa.String(length=255), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("pre_version_raw", sa.JSON(), nullable=True),
        sa.Column("baseline_window", sa.Integer(), nullable=True),
        sa.Column("minimum_delta", sa.Numeric(precision=8, scale=4), nullable=True),
        sa.Column("cooldown", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="check_suites_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="check_suites_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["owner_team_id"], [_TEAMS_ID_FK], ondelete="RESTRICT", name="check_suites_owner_team_id_fkey"),
        sa.UniqueConstraint("organisation_id", "legacy_suite_id", name="uq_check_suites_org_legacy_suite_id"),
        sa.CheckConstraint("visibility IN ('org', 'team')", name="ck_check_suites_visibility"),
        sa.CheckConstraint("visibility = 'org' OR owner_team_id IS NOT NULL", name="ck_check_suites_team_owner"),
        sa.CheckConstraint("baseline_window IS NULL OR baseline_window >= 1", name="ck_check_suites_baseline_window_gte_1"),
        sa.CheckConstraint("cooldown IS NULL OR cooldown >= 0", name="ck_check_suites_cooldown_gte_0"),
        sa.CheckConstraint("minimum_delta IS NULL OR (minimum_delta >= 0 AND minimum_delta <= 1)", name="ck_check_suites_minimum_delta"),
        sa.CheckConstraint("version >= 1", name="ck_check_suites_version_gte_1"),
    )
    op.create_index("ix_check_suites_organisation_id", "check_suites", ["organisation_id"])
    op.create_index("ix_check_suites_owner_team_id", "check_suites", ["owner_team_id"])

    # ---- check_datasets ---------------------------------------------------
    op.create_table(
        "check_datasets",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("owner_team_id", sa.Uuid(), nullable=True),
        sa.Column("visibility", sa.String(length=10), server_default="org", nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="check_datasets_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="check_datasets_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["owner_team_id"], [_TEAMS_ID_FK], ondelete=_SET_NULL_ONDELETE, name="check_datasets_owner_team_id_fkey"),
        sa.CheckConstraint("visibility IN ('org', 'team')", name="ck_check_datasets_visibility"),
        sa.CheckConstraint("version >= 1", name="ck_check_datasets_version_gte_1"),
    )
    op.create_index("ix_check_datasets_organisation_id", "check_datasets", ["organisation_id"])
    op.create_index("ix_check_datasets_owner_team_id", "check_datasets", ["owner_team_id"])
    op.create_index("uq_check_datasets_org_name_active", "check_datasets", ["organisation_id", "name"], unique=True, postgresql_where=sa.text(_ACTIVE_ROW_PREDICATE_SQL))

    # ---- checks -----------------------------------------------------------
    op.create_table(
        "checks",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("pre_version_raw", sa.JSON(), nullable=True),
        sa.Column("pipeline_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("suite_id", sa.Text(), nullable=True),
        sa.Column("check_suite_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("check_type", sa.Text(), nullable=False),
        sa.Column("config_json", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("pass_threshold", sa.Numeric(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.Uuid(), nullable=True),
        sa.Column("acceptance_rate", sa.Float(), nullable=True),
        sa.Column("is_muted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("muted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("muted_by", sa.Uuid(), nullable=True),
        sa.Column("mute_threshold", sa.Float(), nullable=True),
        sa.Column("mute_min_outcomes", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="checks_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="checks_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["pipeline_id"], ["pipelines.id"], ondelete="CASCADE", name="checks_pipeline_id_fkey"),
        sa.ForeignKeyConstraint(["check_suite_id"], ["check_suites.id"], ondelete=_SET_NULL_ONDELETE, name="checks_check_suite_id_fkey"),
        sa.ForeignKeyConstraint(["account_id"], [_ACCOUNTS_ID_FK], ondelete="RESTRICT", name="checks_account_id_fkey"),
        sa.ForeignKeyConstraint(["muted_by"], [_ACCOUNTS_ID_FK], ondelete=_SET_NULL_ONDELETE, name="checks_muted_by_fkey"),
        sa.UniqueConstraint("id", "organisation_id", name="uq_checks_id_organisation_id"),
        sa.CheckConstraint("check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set')", name="ck_checks_type"),
        sa.CheckConstraint("pass_threshold IS NULL OR pass_threshold BETWEEN 0 AND 1", name="ck_checks_pass_threshold"),
        sa.CheckConstraint("mute_threshold IS NULL OR mute_threshold BETWEEN 0 AND 1", name="ck_checks_mute_threshold"),
        sa.CheckConstraint("mute_min_outcomes IS NULL OR mute_min_outcomes > 0", name="ck_checks_mute_min_outcomes"),
    )
    op.create_index("ix_checks_account_id", "checks", ["account_id"])
    op.create_index("ix_checks_organisation_id", "checks", ["organisation_id"])
    op.create_index("ix_checks_pipeline_id", "checks", ["pipeline_id"])
    op.create_index("ix_checks_org_is_muted", "checks", ["organisation_id", "is_muted"], postgresql_where=sa.text(_ACTIVE_ROW_PREDICATE_SQL))

    # ---- check_cases ------------------------------------------------------
    op.create_table(
        "check_cases",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.Uuid(), nullable=True),
        sa.Column("input_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("expected_output", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id", name="check_cases_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="check_cases_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["dataset_id"], ["check_datasets.id"], ondelete="RESTRICT", name="check_cases_dataset_id_fkey"),
    )
    op.create_index("ix_check_cases_dataset_id", "check_cases", ["dataset_id"])
    op.create_index("ix_check_cases_input_hash", "check_cases", ["input_hash"])
    op.create_index("ix_check_cases_org_dataset", "check_cases", ["organisation_id", "dataset_id"])
    op.create_index("ix_check_cases_organisation_id", "check_cases", ["organisation_id"])
    op.create_index("uq_check_cases_dataset_hash_active", "check_cases", ["dataset_id", "input_hash"], unique=True, postgresql_where=sa.text(_ACTIVE_ROW_PREDICATE_SQL))

    # ---- check_suite_runs -------------------------------------------------
    op.create_table(
        "check_suite_runs",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("owner_team_id", sa.Uuid(), nullable=True),
        sa.Column("owner_unresolved", sa.Boolean(), nullable=True),
        sa.Column("suite_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("definition_checksum", sa.String(length=64), nullable=False),
        sa.Column("model_backend_id", sa.Uuid(), nullable=False),
        sa.Column("scenario_signature", sa.String(length=64), nullable=True),
        sa.Column("baseline_tuple", sa.JSON(), nullable=True),
        sa.Column("baseline_run_id", sa.Uuid(), nullable=True),
        sa.Column("baseline_locked", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("state", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("total_cases", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("passed_cases", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed_cases", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("excluded_case_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("total_cost_usd", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("claimed_cost", sa.Numeric(precision=14, scale=6), server_default=sa.text("'0'::numeric"), nullable=True),
        sa.Column("comparison_json", sa.JSON(), nullable=True),
        sa.Column("regressed", sa.Boolean(), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_detail", sa.String(length=2000), nullable=True),
        sa.Column("extra", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="check_suite_runs_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="check_suite_runs_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["owner_team_id"], [_TEAMS_ID_FK], ondelete="RESTRICT", name="check_suite_runs_owner_team_id_fkey"),
        sa.ForeignKeyConstraint(["suite_id"], ["check_suites.id"], ondelete="RESTRICT", name="check_suite_runs_suite_id_fkey"),
        sa.ForeignKeyConstraint(["dataset_id"], ["check_datasets.id"], ondelete="RESTRICT", name="check_suite_runs_dataset_id_fkey"),
        sa.ForeignKeyConstraint(["model_backend_id"], ["model_backends.id"], ondelete="RESTRICT", name="check_suite_runs_model_backend_id_fkey"),
        sa.ForeignKeyConstraint(["baseline_run_id"], ["check_suite_runs.id"], ondelete=_SET_NULL_ONDELETE, name="check_suite_runs_baseline_run_id_fkey"),
        sa.CheckConstraint("state IN ('pending','running','completed','partial','failed','cancelled')", name="ck_suite_runs_state"),
        sa.CheckConstraint("total_cases >= 0 AND passed_cases >= 0 AND failed_cases >= 0 AND excluded_case_count >= 0", name="ck_suite_runs_case_counts"),
        sa.CheckConstraint("(passed_cases + failed_cases) + excluded_case_count <= total_cases", name="ck_suite_runs_case_counts_consistent"),
        sa.CheckConstraint("dataset_version >= 1", name="ck_suite_runs_dataset_version_gte_1"),
        sa.CheckConstraint("version >= 0", name="ck_suite_runs_version_gte_0"),
        sa.CheckConstraint("total_cost_usd IS NULL OR total_cost_usd >= 0", name="ck_suite_runs_total_cost_non_negative"),
        sa.CheckConstraint("excluded_case_count >= 0", name="ck_check_suite_run_excluded_cases"),
        sa.CheckConstraint("failed_cases >= 0", name="ck_check_suite_run_failed_cases"),
        sa.CheckConstraint("failed_cases <= total_cases", name="ck_check_suite_run_failed_le_total"),
        sa.CheckConstraint("passed_cases >= 0", name="ck_check_suite_run_passed_cases"),
        sa.CheckConstraint("passed_cases <= total_cases", name="ck_check_suite_run_passed_le_total"),
        sa.CheckConstraint("total_cases >= 0", name="ck_check_suite_run_total_cases"),
        sa.CheckConstraint("claimed_cost IS NULL OR claimed_cost >= 0", name="ck_check_suite_runs_claimed_cost"),
    )
    op.create_index("ix_check_suite_runs_suite_id", "check_suite_runs", ["suite_id"])
    op.create_index("ix_check_suite_runs_dataset_id", "check_suite_runs", ["dataset_id"])
    op.create_index("ix_check_suite_runs_model_backend_id", "check_suite_runs", ["model_backend_id"])
    op.create_index("ix_check_suite_runs_baseline_run_id", "check_suite_runs", ["baseline_run_id"])
    op.create_index("ix_check_suite_runs_owner_team_id", "check_suite_runs", ["owner_team_id"])
    op.create_index("ix_check_suite_runs_organisation_id", "check_suite_runs", ["organisation_id"])
    op.create_index("ix_check_suite_runs_suite_dataset", "check_suite_runs", ["suite_id", "dataset_id"])
    op.create_index("ix_check_suite_runs_state_created", "check_suite_runs", ["organisation_id", "state", "created_at"])
    op.create_index("ix_check_suite_runs_active_check", "check_suite_runs", ["organisation_id", "suite_id", "dataset_id", "state"])
    op.create_index("ix_check_suite_runs_org_created", "check_suite_runs", ["organisation_id", "created_at"])
    op.create_index("ix_check_suite_runs_org_suite_notified", "check_suite_runs", ["organisation_id", "suite_id", "notified_at"])

    # ---- check_results ----------------------------------------------------
    op.create_table(
        "check_results",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("suite_run_id", sa.Uuid(), nullable=True),
        sa.Column("node_id", sa.Uuid(), nullable=True),
        sa.Column("check_id", sa.Uuid(), nullable=False),
        sa.Column("check_definition_version", sa.Integer(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("judge_result_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("judge_confidence_kind", sa.String(length=32), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.String(length=2000), nullable=True),
        sa.Column("observed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("resolution", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("resolution_reason", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="check_results_pkey"),
        sa.ForeignKeyConstraint(["organisation_id"], [_ORGANISATIONS_ID_FK], ondelete="CASCADE", name="check_results_organisation_id_fkey"),
        sa.ForeignKeyConstraint(["check_id", "organisation_id"], ["checks.id", "checks.organisation_id"], ondelete="CASCADE", name="fk_check_results_check_org"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE", name="check_results_run_id_fkey"),
        sa.ForeignKeyConstraint(["suite_run_id"], ["check_suite_runs.id"], ondelete="CASCADE", name="fk_check_results_suite_run_id"),
        sa.ForeignKeyConstraint(["resolved_by"], [_ACCOUNTS_ID_FK], ondelete=_SET_NULL_ONDELETE, name="check_results_resolved_by_fkey"),
        sa.CheckConstraint("outcome IN ('pass', 'fail', 'error')", name="ck_check_results_outcome"),
        sa.CheckConstraint(
            "judge_confidence_kind IS NULL OR judge_confidence_kind IN ('vendor_claimed_calibrated', 'model_self_reported', 'unavailable')",
            name="ck_check_results_judge_confidence_kind",
        ),
        sa.CheckConstraint("resolution IN ('accepted', 'dismissed', 'superseded', 'pending')", name="ck_check_results_resolution"),
        sa.CheckConstraint("(run_id IS NULL) <> (suite_run_id IS NULL)", name="ck_check_results_run_xor_suite"),
    )
    op.create_index("ix_check_results_check_id", "check_results", ["check_id"])
    op.create_index("ix_check_results_check_id_resolution", "check_results", ["check_id", "resolution"])
    op.create_index("ix_check_results_org_check_id", "check_results", ["organisation_id", "check_id"])
    op.create_index("ix_check_results_org_evaluated_at", "check_results", ["organisation_id", "evaluated_at"])
    op.create_index("ix_check_results_organisation_id", "check_results", ["organisation_id"])
    op.create_index("ix_check_results_run_id", "check_results", ["run_id"])
    op.create_index("ix_check_results_suite_run_id", "check_results", ["suite_run_id"])

    # ---- check_backfill_violations ---------------------------------------
    op.create_table(
        "check_backfill_violations",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("migration_revision", sa.Text(), nullable=False),
        sa.Column("check_definition_id", sa.Uuid(), nullable=False),
        sa.Column("check_name", sa.Text(), nullable=True),
        sa.Column("check_type", sa.Text(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=True),
        sa.Column("violated_exclusions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="check_backfill_violations_pkey"),
        sa.UniqueConstraint("migration_revision", "check_definition_id", name="uq_check_backfill_violations_rev_check"),
    )


def _add_referencing_columns() -> None:
    op.add_column("policy_gates", sa.Column("check_id", sa.Uuid(), nullable=True))
    op.add_column("policy_gate_decisions", sa.Column("check_id", sa.Uuid(), nullable=True))
    op.add_column("policy_gate_decisions", sa.Column("check_result_id", sa.Uuid(), nullable=True))
    op.add_column("trigger_event_findings", sa.Column("check_id", sa.Uuid(), nullable=True))
    op.add_column("system_map_nodes", sa.Column("check_id", sa.Uuid(), nullable=True))
    op.add_column("feedback_records", sa.Column("check_gap", sa.Boolean(), nullable=True))
    op.add_column("triggers", sa.Column("check_suite_id", sa.Uuid(), nullable=True))
    op.add_column("agents", sa.Column("checks", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    # Nullable additive column: the legacy column is NOT NULL, and a server
    # default on the new column would make a legacy-side INSERT (which omits
    # the new column) indistinguishable from a new-side write of false in the
    # pair-sync trigger. The trigger fills it in both directions.
    op.add_column("variant_groups", sa.Column("degraded_checks", sa.Boolean(), nullable=True))


def _create_compat_functions() -> None:
    op.execute(_JSON_DUAL_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_PAIR_SYNC_FUNCTION_SQL)  # migration-gate: additive-sql
    op.execute(_EVIDENCE_SYNC_FUNCTION_SQL)  # migration-gate: additive-sql
    for src_table, dst_table, mapping in _ROW_MIRROR_PAIRS:
        sql = _mirror_function_sql(src_table, dst_table, mapping)
        op.execute(sql)  # migration-gate: additive-sql
        reverse_mapping = tuple((dst, src) for src, dst in mapping)
        reverse_sql = _mirror_function_sql(dst_table, src_table, reverse_mapping)
        op.execute(reverse_sql)  # migration-gate: additive-sql
    for table, column, col_type in _JSON_SYNC_SPECS:
        op.execute(_json_sync_function_sql(table, column, col_type))  # migration-gate: additive-sql


def _backfill_new_tables() -> None:
    # FK-safe order: suites/datasets first, then checks/cases/suite_runs, then
    # results and violations.
    by_new_table = {new_table: (old_table, mapping) for old_table, new_table, mapping in _ROW_MIRROR_PAIRS}
    for new_table in (
        "check_suites",
        "check_datasets",
        "checks",
        "check_cases",
        "check_suite_runs",
        "check_results",
        "check_backfill_violations",
    ):
        old_table, mapping = by_new_table[new_table]
        if new_table == "check_suite_runs":
            insert_mapping = tuple((src, dst) for src, dst in mapping if dst != "baseline_run_id")
            sql = _backfill_new_table_sql(old_table, new_table, insert_mapping)
            op.execute(sql)  # migration-gate: data-only
            # The self-referencing baseline_run_id is filled in a second bounded
            # pass once every target row exists (a forward reference inside one
            # INSERT can fail a non-deferrable self-FK).
            old_ident = _validate_identifier(old_table)
            new_ident = _validate_identifier(new_table)
            copy_baseline_sql = f"UPDATE public.{new_ident} AS c SET baseline_run_id = o.baseline_run_id FROM public.{old_ident} AS o WHERE c.id = o.id AND c.baseline_run_id IS DISTINCT FROM o.baseline_run_id AND o.baseline_run_id IS NOT NULL"  # noqa: S608  # nosec B608 - identifiers come from module constants
            op.execute(copy_baseline_sql)  # migration-gate: data-only
            continue
        sql = _backfill_new_table_sql(old_table, new_table, mapping)
        op.execute(sql)  # migration-gate: data-only


def _backfill_shared_columns() -> None:
    for raw_table, raw_old_col, raw_new_col in _SHARED_COLUMN_PAIRS:
        table = _validate_identifier(raw_table)
        old_col = _validate_identifier(raw_old_col)
        new_col = _validate_identifier(raw_new_col)
        sql = f"UPDATE public.{table} SET {new_col} = {old_col} WHERE {new_col} IS NULL AND {old_col} IS NOT NULL"  # noqa: S608  # nosec B608 - identifiers come from module constants
        op.execute(sql)  # migration-gate: data-only


def _backfill_json_and_evidence() -> None:
    for raw_table, raw_column, col_type in _JSON_SYNC_SPECS:
        table = _validate_identifier(raw_table)
        column = _validate_identifier(raw_column)
        cast = "jsonb" if col_type == "jsonb" else "json"
        sql = f"UPDATE public.{table} SET {column} = public.r1_dual_vocab_json({column}::jsonb)::{cast} WHERE {column} IS NOT NULL AND public.r1_dual_vocab_json({column}::jsonb) IS DISTINCT FROM {column}::jsonb"  # noqa: S608  # nosec B608 - identifiers come from module constants
        op.execute(sql)  # migration-gate: data-only
    # Evidence rows are NOT rewritten: R1 keeps the legacy producer/subject/key
    # vocabulary stored, and the compatibility trigger maps new Check-era raw
    # writes onto it (legacy app instances keep reading the stored spellings).


def _create_existing_table_constraints_and_indexes() -> None:
    # FK constraints are added NOT VALID (metadata-only, no validation scan
    # under lock) and then validated after the backfill above.
    fk_specs: tuple[tuple[str, str, str, str], ...] = (
        (
            "policy_gates",
            "fk_policy_gates_check_org",
            "FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE CASCADE",
            "ALTER TABLE public.policy_gates VALIDATE CONSTRAINT fk_policy_gates_check_org",
        ),
        (
            "policy_gate_decisions",
            "fk_policy_gate_decisions_check_org",
            "FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE RESTRICT",
            "ALTER TABLE public.policy_gate_decisions VALIDATE CONSTRAINT fk_policy_gate_decisions_check_org",
        ),
        (
            "trigger_event_findings",
            "fk_trigger_event_findings_check_org",
            "FOREIGN KEY (check_id, organisation_id) REFERENCES public.checks (id, organisation_id) ON DELETE CASCADE",
            "ALTER TABLE public.trigger_event_findings VALIDATE CONSTRAINT fk_trigger_event_findings_check_org",
        ),
        (
            "system_map_nodes",
            "system_map_nodes_check_id_fkey",
            "FOREIGN KEY (check_id) REFERENCES public.checks (id) ON DELETE SET NULL",
            "ALTER TABLE public.system_map_nodes VALIDATE CONSTRAINT system_map_nodes_check_id_fkey",
        ),
        (
            "triggers",
            "fk_triggers_check_suite_id",
            "FOREIGN KEY (check_suite_id) REFERENCES public.check_suites (id) ON DELETE RESTRICT",
            "ALTER TABLE public.triggers VALIDATE CONSTRAINT fk_triggers_check_suite_id",
        ),
    )
    for table, constraint, definition, validate_sql in fk_specs:
        sql = f"ALTER TABLE public.{table} ADD CONSTRAINT {constraint} {definition} NOT VALID"
        op.execute(sql)  # migration-gate: additive-sql
        op.execute(validate_sql)  # migration-gate: additive-sql

    index_statements: tuple[str, ...] = (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_policy_gates_check_id_live ON public.policy_gates (check_id) WHERE deleted_at IS NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_policy_gate_decisions_check_result_id ON public.policy_gate_decisions (check_result_id) WHERE check_result_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS ix_trigger_event_findings_check_id ON public.trigger_event_findings (check_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_trigger_event_findings_org_event_check ON public.trigger_event_findings (organisation_id, trigger_event_id, check_id)",
        "CREATE INDEX IF NOT EXISTS ix_system_map_nodes_check_id ON public.system_map_nodes (check_id)",
        "CREATE INDEX IF NOT EXISTS ix_triggers_check_suite_id ON public.triggers (check_suite_id)",
        "CREATE INDEX IF NOT EXISTS ix_variant_groups_degraded_checks ON public.variant_groups (degraded_checks)",
    )
    for sql in index_statements:
        op.execute(sql)  # migration-gate: additive-sql
    # Adopt the concurrently-safe unique index as the model-declared unique
    # constraint (metadata-only; the index already enforced uniqueness).
    op.execute("ALTER TABLE public.trigger_event_findings ADD CONSTRAINT uq_trigger_event_findings_org_event_check UNIQUE USING INDEX uq_trigger_event_findings_org_event_check")  # migration-gate: additive-sql


def _create_compat_triggers() -> None:
    for src_table, dst_table, _mapping in _ROW_MIRROR_PAIRS:
        sql1 = _mirror_trigger_sql(src_table, dst_table)
        op.execute(sql1)  # migration-gate: additive-sql
        sql2 = _mirror_trigger_sql(dst_table, src_table)
        op.execute(sql2)  # migration-gate: additive-sql

    for table, old_col, new_col in _SHARED_COLUMN_PAIRS:
        name = _pair_sync_trigger_name(table, new_col)
        sql = f"CREATE TRIGGER {name} BEFORE INSERT OR UPDATE ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.r1_sync_column_pair('{old_col}', '{new_col}')"
        op.execute(sql)  # migration-gate: additive-sql

    for table, column, _col_type in _JSON_SYNC_SPECS:
        sql = _json_sync_trigger_sql(table, column)
        op.execute(sql)  # migration-gate: additive-sql

    evidence_sync_trigger_sql = "CREATE TRIGGER r1_sync_evidence_vocabulary BEFORE INSERT OR UPDATE ON public.evidence FOR EACH ROW EXECUTE FUNCTION public.r1_sync_evidence_vocabulary()"
    op.execute(evidence_sync_trigger_sql)  # migration-gate: additive-sql


def _install_tenant_guards_and_rls() -> None:
    # New-table tenant guard triggers using the existing helper function.
    check_results_check_trigger_sql = "CREATE TRIGGER trg_check_results_check_id_tenant BEFORE INSERT OR UPDATE OF check_id, organisation_id ON public.check_results FOR EACH ROW EXECUTE FUNCTION public.enforce_same_organisation('checks', 'check_id')"
    op.execute(check_results_check_trigger_sql)  # migration-gate: additive-sql
    check_results_run_trigger_sql = "CREATE TRIGGER trg_check_results_run_id_tenant BEFORE INSERT OR UPDATE OF run_id, organisation_id ON public.check_results FOR EACH ROW EXECUTE FUNCTION public.enforce_same_organisation('runs', 'run_id')"
    op.execute(check_results_run_trigger_sql)  # migration-gate: additive-sql
    system_map_nodes_check_trigger_sql = "CREATE TRIGGER trg_system_map_nodes_check_id_tenant BEFORE INSERT OR UPDATE OF check_id, organisation_id ON public.system_map_nodes FOR EACH ROW EXECUTE FUNCTION public.enforce_same_organisation('checks', 'check_id')"
    op.execute(system_map_nodes_check_trigger_sql)  # migration-gate: additive-sql

    for table in _FORCE_RLS_TABLES:
        op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", table))  # migration-gate: additive-sql
    for table in _NEW_TABLES:
        for role in _APP_ROLES:
            op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))  # migration-gate: additive-sql
    for table in _ORG_POLICY_TABLES:
        _validate_identifier(table)
        enable_sql = f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY"
        op.execute(enable_sql)  # migration-gate: additive-sql
        if table in _FORCE_RLS_TABLES:
            force_sql = f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY"
            op.execute(force_sql)  # migration-gate: additive-sql
        op.execute(_ORG_POLICY_SQL.format(table=table))  # migration-gate: additive-sql
    for table in _TEAM_POLICY_TABLES:
        _validate_identifier(table)
        enable_sql = f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY"
        op.execute(enable_sql)  # migration-gate: additive-sql
        if table in _FORCE_RLS_TABLES:
            force_sql = f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY"
            op.execute(force_sql)  # migration-gate: additive-sql
        op.execute(_TEAM_POLICY_SQL.format(table=table))  # migration-gate: additive-sql


def upgrade() -> None:
    _create_new_tables()
    _add_referencing_columns()
    _create_compat_functions()
    _backfill_new_tables()
    _backfill_shared_columns()
    _backfill_json_and_evidence()
    _create_existing_table_constraints_and_indexes()
    _create_compat_triggers()
    _install_tenant_guards_and_rls()


def downgrade() -> None:
    # Remove ONLY objects added by this R1 migration.
    trigger_statements: list[str] = []
    for old_table, new_table, _mapping in _ROW_MIRROR_PAIRS:
        trigger_statements.append(f"DROP TRIGGER IF EXISTS r1_sync_{old_table}_to_{new_table} ON public.{old_table}")
        trigger_statements.append(f"DROP TRIGGER IF EXISTS r1_sync_{new_table}_to_{old_table} ON public.{new_table}")
    for table, _old_col, new_col in _SHARED_COLUMN_PAIRS:
        trigger_statements.append(f"DROP TRIGGER IF EXISTS {_pair_sync_trigger_name(table, new_col)} ON public.{table}")
    for table, _column, _col_type in _JSON_SYNC_SPECS:
        trigger_statements.append(f"DROP TRIGGER IF EXISTS r1_sync_json_{table} ON public.{table}")
    trigger_statements.extend(
        [
            "DROP TRIGGER IF EXISTS r1_sync_evidence_vocabulary ON public.evidence",
            "DROP TRIGGER IF EXISTS trg_check_results_check_id_tenant ON public.check_results",
            "DROP TRIGGER IF EXISTS trg_check_results_run_id_tenant ON public.check_results",
            "DROP TRIGGER IF EXISTS trg_system_map_nodes_check_id_tenant ON public.system_map_nodes",
        ]
    )
    for sql in trigger_statements:
        op.execute(sql)

    function_statements: list[str] = [
        "DROP FUNCTION IF EXISTS public.r1_dual_vocab_json(jsonb)",
        "DROP FUNCTION IF EXISTS public.r1_sync_column_pair()",
        "DROP FUNCTION IF EXISTS public.r1_sync_evidence_vocabulary()",
    ]
    for old_table, new_table, _mapping in _ROW_MIRROR_PAIRS:
        function_statements.append(f"DROP FUNCTION IF EXISTS public.r1_sync_{old_table}_to_{new_table}()")
        function_statements.append(f"DROP FUNCTION IF EXISTS public.r1_sync_{new_table}_to_{old_table}()")
    for table, _column, _col_type in _JSON_SYNC_SPECS:
        function_statements.append(f"DROP FUNCTION IF EXISTS public.r1_json_sync_{table}()")
    for sql in function_statements:
        op.execute(sql)

    for sql in (
        "DROP INDEX IF EXISTS uq_policy_gates_check_id_live",
        "DROP INDEX IF EXISTS uq_policy_gate_decisions_check_result_id",
        "DROP INDEX IF EXISTS ix_trigger_event_findings_check_id",
        "DROP INDEX IF EXISTS ix_system_map_nodes_check_id",
        "DROP INDEX IF EXISTS ix_triggers_check_suite_id",
        "DROP INDEX IF EXISTS ix_variant_groups_degraded_checks",
    ):
        op.execute(sql)
    for table, constraint in (
        ("policy_gates", "fk_policy_gates_check_org"),
        ("policy_gate_decisions", "fk_policy_gate_decisions_check_org"),
        ("trigger_event_findings", "fk_trigger_event_findings_check_org"),
        ("trigger_event_findings", "uq_trigger_event_findings_org_event_check"),
        ("system_map_nodes", "system_map_nodes_check_id_fkey"),
        ("triggers", "fk_triggers_check_suite_id"),
    ):
        drop_constraint_sql = f"ALTER TABLE public.{_validate_identifier(table)} DROP CONSTRAINT IF EXISTS {_validate_identifier(constraint)}"
        op.execute(drop_constraint_sql)

    op.drop_column("variant_groups", "degraded_checks")
    op.drop_column("agents", "checks")
    op.drop_column("triggers", "check_suite_id")
    op.drop_column("feedback_records", "check_gap")
    op.drop_column("system_map_nodes", "check_id")
    op.drop_column("trigger_event_findings", "check_id")
    op.drop_column("policy_gate_decisions", "check_result_id")
    op.drop_column("policy_gate_decisions", "check_id")
    op.drop_column("policy_gates", "check_id")

    for new_table in (
        "check_backfill_violations",
        "check_results",
        "check_suite_runs",
        "check_cases",
        "checks",
        "check_datasets",
        "check_suites",
    ):
        op.drop_table(new_table)
