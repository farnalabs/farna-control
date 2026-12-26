"""Unit checks for migration 0405 (observability alert trigger discriminator)."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from farna.db.models.trigger import Trigger
from farna.migration_gate import classify_file
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0405_observability_alert_trigger.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0405_observability_alert_trigger", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_revision_continues_the_single_linear_head() -> None:
    module = _load_migration()

    assert module.revision == "0405_observability_alert_trigger"
    assert module.down_revision == "0404_bundled_runner_capabilities"
    head = assert_single_linear_head(script_directory())
    assert head == "0405_observability_alert_trigger"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_is_expand_only() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    upgrade_body = source.split("def upgrade() -> None:", 1)[1].split("def downgrade() -> None:", 1)[0]

    assert "op.add_column(" in upgrade_body
    assert "op.create_check_constraint(" in upgrade_body
    assert "op.drop_" not in upgrade_body
    assert "op.alter_column(" not in upgrade_body


def _assert_predicate(predicate: str, *, accepted: tuple[str, str | None], rejected: tuple[str, str]) -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TABLE trigger_probe (trigger_type TEXT NOT NULL, alert_provider TEXT, CONSTRAINT ck_probe CHECK ({predicate}))",
        )
        conn.exec_driver_sql(
            "INSERT INTO trigger_probe (trigger_type, alert_provider) VALUES (?, ?)",
            accepted,
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO trigger_probe (trigger_type, alert_provider) VALUES (?, ?)",
            rejected,
        )
    engine.dispose()


@pytest.mark.parametrize("provider", ["sentry", "datadog"])
def test_predicate_accepts_webhook_with_known_provider(provider: str) -> None:
    module = _load_migration()

    _assert_predicate(module.ALERT_PROVIDER_CHECK, accepted=("webhook", provider), rejected=("manual", provider))


def test_predicate_accepts_null_provider_for_every_trigger_type() -> None:
    module = _load_migration()

    _assert_predicate(module.ALERT_PROVIDER_CHECK, accepted=("cron", None), rejected=("webhook", "pagerduty"))


def test_model_check_constraint_matches_migration() -> None:
    module = _load_migration()
    constraints = {constraint.name: constraint for constraint in Trigger.__table__.constraints}

    assert "ck_triggers_alert_provider" in constraints
    assert str(constraints["ck_triggers_alert_provider"].sqltext) == module.ALERT_PROVIDER_CHECK


def test_model_hybrid_property_exposes_observability_alert_type() -> None:
    plain = Trigger(
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        name="plain",
        trigger_type="cron",
        config_json={},
        account_id=uuid.uuid4(),
    )
    assert plain.trigger_type == "cron"
    assert plain.stored_trigger_type == "cron"
    assert plain.alert_provider is None

    alert = Trigger(
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        name="alert",
        stored_trigger_type="webhook",
        alert_provider="sentry",
        config_json={},
        account_id=uuid.uuid4(),
    )
    assert alert.trigger_type == "observability_alert"
    assert alert.stored_trigger_type == "webhook"


def test_model_setter_rejects_logical_observability_alert_value() -> None:
    trigger = Trigger(
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        name="alert",
        trigger_type="webhook",
        config_json={},
        account_id=uuid.uuid4(),
    )

    with pytest.raises(ValueError, match="observability_alert triggers are stored"):
        trigger.trigger_type = "observability_alert"
