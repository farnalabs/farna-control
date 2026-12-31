"""Migration 0413 marks the records SCIM has written (FAR-3646)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0419_scim_managed_marker.py"

_ATTRIBUTE_COLUMNS = (
    "scim_external_id",
    "scim_display_name",
    "scim_name_given",
    "scim_name_middle",
    "scim_name_family",
    "scim_name_formatted",
    "scim_department",
    "scim_division",
    "scim_organization",
    "scim_employee_number",
    "scim_manager_value",
    "scim_emails",
    "scim_unassigned",
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0419_scim_managed_marker", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_is_the_single_linear_head_and_expand_only() -> None:
    module = _load_migration()
    assert module.revision == "0419_scim_managed_marker"
    assert module.down_revision == "0418_guardrail_evasion_measurements"
    assert assert_single_linear_head(script_directory()) == "0419_scim_managed_marker"
    assert not classify_file(_MIGRATION_PATH)


def test_team_backfill_docstring_matches_the_sql_events() -> None:
    module = _load_migration()
    docstring = module.__doc__
    assert docstring is not None
    assert "scim_group_created" in docstring
    assert "scim_group_updated" in docstring
    assert "``scim_group_deleted`` event does not mark a team" in docstring


def test_backfill_marks_only_records_with_scim_evidence() -> None:
    module = _load_migration()
    engine = create_engine("sqlite://")
    columns = ", ".join(f"{name} TEXT" for name in _ATTRIBUTE_COLUMNS)

    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TABLE org_memberships (account_id TEXT, organisation_id TEXT, {columns})")
        conn.exec_driver_sql("CREATE TABLE teams (id TEXT, organisation_id TEXT, scim_external_id TEXT)")
        conn.exec_driver_sql("CREATE TABLE accounts (id TEXT, auth_provider TEXT)")
        conn.exec_driver_sql("CREATE TABLE audit_events (organisation_id TEXT, resource_type TEXT, resource_id TEXT, event_type TEXT, payload_json TEXT)")
        for account_id in ("hand", "external", "attribute", "created", "audited", "refused", "elsewhere"):
            conn.exec_driver_sql(f"INSERT INTO accounts VALUES ('{account_id}', '{'scim' if account_id == 'created' else 'oidc'}')")  # noqa: S608 - fixed literals from this test
            conn.exec_driver_sql(f"INSERT INTO org_memberships (account_id, organisation_id) VALUES ('{account_id}', 'org')")  # noqa: S608 - fixed literals from this test
        conn.exec_driver_sql("UPDATE org_memberships SET scim_external_id = 'x' WHERE account_id = 'external'")
        conn.exec_driver_sql("UPDATE org_memberships SET scim_department = 'Eng' WHERE account_id = 'attribute'")
        for team_id in ("hand", "external", "audited"):
            conn.exec_driver_sql(f"INSERT INTO teams (id, organisation_id) VALUES ('{team_id}', 'org')")  # noqa: S608 - fixed literals from this test
        conn.exec_driver_sql("UPDATE teams SET scim_external_id = 'g' WHERE id = 'external'")
        for org, resource_type, resource_id, event_type, outcome in (
            ("org", "scim_user", "audited", "scim_user_updated", "success"),
            ("org", "scim_user", "refused", "scim_user_updated", "error"),
            ("other", "scim_user", "elsewhere", "scim_user_updated", "success"),
            ("org", "scim_group", "audited", "scim_group_created", "success"),
        ):
            payload = f'{{"outcome": "{outcome}"}}'
            conn.exec_driver_sql(f"INSERT INTO audit_events VALUES ('{org}', '{resource_type}', '{resource_id}', '{event_type}', '{payload}')")  # noqa: S608 - fixed literals from this test

        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            users = {row[0] for row in conn.exec_driver_sql("SELECT account_id FROM org_memberships WHERE scim_managed")}
            teams = {row[0] for row in conn.exec_driver_sql("SELECT id FROM teams WHERE scim_managed")}
            module.downgrade()
            remaining = [column["name"] for column in inspect(conn).get_columns("teams")]

    engine.dispose()

    assert users == {"external", "attribute", "created", "audited"}
    assert teams == {"external", "audited"}
    assert "scim_managed" not in remaining
