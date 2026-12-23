"""Focused unit coverage for migration 0393 and the ticket-to-PR delivery model."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

from farna.db.models.ticket_to_pr import TicketToPrDelivery

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0393_ticket_to_pr_deliveries.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0393_ticket_to_pr_deliveries", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_revision_and_down_revision_continue_the_single_head() -> None:
    module = _load_migration()
    assert module.revision == "0393_ticket_to_pr_deliveries"
    assert module.down_revision == "0392_node_environment_profile_pins"


def test_model_columns_match_the_migration_table_columns() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    migration_columns = set(re.findall(r'sa\.Column\("([^"]+)"', source))
    model_columns = set(TicketToPrDelivery.__table__.columns.keys())
    assert model_columns == migration_columns


def test_model_indexes_match_the_migration_indexes() -> None:
    table = TicketToPrDelivery.__table__
    indexes = {index.name: tuple(column.name for column in index.columns) for index in table.indexes}
    assert indexes == {"ix_ticket_to_pr_deliveries_org_created": ("organisation_id", "created_at")}
    assert ("organisation_id",) not in set(indexes.values())
    assert table.c.organisation_id.index is None
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert 'op.create_index("ix_ticket_to_pr_deliveries_org_created", "ticket_to_pr_deliveries", ["organisation_id", "created_at"])' in source
    assert "ix_ticket_to_pr_deliveries_organisation_id" not in source


def test_migration_owns_the_delivery_rls_posture() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ALTER TABLE public.ticket_to_pr_deliveries ENABLE ROW LEVEL SECURITY" in source
    assert "ALTER TABLE public.ticket_to_pr_deliveries FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation ON public.ticket_to_pr_deliveries" in source
