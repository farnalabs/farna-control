from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from farna.db.crud.run import (
    _build_created_run,
    _CreateRunIdentity,
    _CreateRunOptionsView,
    _GuardrailInterception,
    _validate_run_alert_provider,
    create_run,
)
from farna.db.models.run import Run
from farna.db.models.run_daily_facts import RunDailyFact
from farna.db.models.trigger import Trigger
from farna.db.models.trigger_event import TriggerEvent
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
    assert module.down_revision == "0404_observation_capture_redaction"
    head = assert_single_linear_head(script_directory())
    assert head == "0420_definition_workspace_scope"
    assert head == "0420_definition_workspace_scope"


def test_migration_passes_the_expand_only_classifier() -> None:
    assert not classify_file(_MIGRATION_PATH)


def test_upgrade_is_expand_only() -> None:
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    upgrade_body = source.split("def upgrade() -> None:", 1)[1].split("def downgrade() -> None:", 1)[0]

    assert "op.add_column(" in upgrade_body
    assert '"runs"' in source
    assert '"trigger_events"' in source
    assert '"run_daily_facts"' in source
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


def test_value_predicate_rejects_unknown_provider() -> None:
    module = _load_migration()

    _assert_predicate(module.ALERT_PROVIDER_VALUE_CHECK, accepted=("webhook", "datadog"), rejected=("webhook", "pagerduty"))
    _assert_predicate(module.ALERT_PROVIDER_VALUE_CHECK, accepted=("manual", None), rejected=("manual", "pagerduty"))


def test_model_check_constraints_match_migration() -> None:
    module = _load_migration()
    trigger_constraints = {constraint.name: constraint for constraint in Trigger.__table__.constraints}
    run_constraints = {constraint.name: constraint for constraint in Run.__table__.constraints}
    event_constraints = {constraint.name: constraint for constraint in TriggerEvent.__table__.constraints}
    fact_constraints = {constraint.name: constraint for constraint in RunDailyFact.__table__.constraints}

    assert str(trigger_constraints["ck_triggers_alert_provider"].sqltext) == module.ALERT_PROVIDER_CHECK
    assert str(run_constraints["ck_runs_alert_provider"].sqltext) == module.ALERT_PROVIDER_VALUE_CHECK
    assert str(event_constraints["ck_trigger_events_alert_provider"].sqltext) == module.ALERT_PROVIDER_VALUE_CHECK
    assert str(fact_constraints["ck_run_daily_facts_alert_provider"].sqltext) == module.ALERT_PROVIDER_VALUE_CHECK


def test_run_and_event_models_expose_alert_provenance() -> None:
    run = Run(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        stored_trigger_type="webhook",
        alert_provider="sentry",
        input_hash="hash",
        input_payload={},
        run_number=1,
        idempotency_key="key",
        langgraph_thread_id="thread",
    )

    assert run.trigger_type == "observability_alert"
    assert run.stored_trigger_type == "webhook"

    event = TriggerEvent(
        organisation_id=uuid.uuid4(),
        trigger_id=uuid.uuid4(),
        stored_trigger_type="webhook",
        alert_provider="datadog",
        raw_payload_hash="hash",
        validation_result="accepted",
    )

    assert event.trigger_type == "observability_alert"
    assert event.stored_trigger_type == "webhook"
    assert event.alert_provider == "datadog"


def test_run_and_event_setters_reject_the_logical_alert_type() -> None:
    event = TriggerEvent(
        organisation_id=uuid.uuid4(),
        trigger_id=uuid.uuid4(),
        trigger_type="webhook",
        raw_payload_hash="hash",
        validation_result="accepted",
    )

    with pytest.raises(ValueError, match="observability_alert trigger events are stored"):
        event.trigger_type = "observability_alert"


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

    with pytest.raises(ValueError, match="observability_alert triggers use stored trigger_type webhook"):
        trigger.trigger_type = "observability_alert"


def test_run_setter_rejects_the_logical_alert_type() -> None:
    run = Run(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="webhook",
        input_hash="hash",
        input_payload={},
        run_number=1,
        idempotency_key="key",
        langgraph_thread_id="thread",
    )

    with pytest.raises(ValueError, match="observability_alert runs use stored trigger_type webhook"):
        run.trigger_type = "observability_alert"


async def test_create_run_requires_an_alert_provider_for_observability_alert() -> None:
    with pytest.raises(ValueError, match="observability_alert runs require an alert_provider"):
        await create_run(
            AsyncMock(),
            org_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            snapshot_id=uuid.uuid4(),
            trigger_type="observability_alert",
            input_payload={},
        )


def test_validate_run_alert_provider_accepts_matching_provider() -> None:
    assert _validate_run_alert_provider("observability_alert", "sentry") == "sentry"
    assert _validate_run_alert_provider("webhook", None) is None


async def test_create_run_rejects_alert_provider_for_other_triggers() -> None:
    with pytest.raises(ValueError, match="alert_provider is only valid for observability_alert runs"):
        await create_run(
            AsyncMock(),
            org_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            snapshot_id=uuid.uuid4(),
            trigger_type="webhook",
            input_payload={},
            alert_provider="sentry",
        )


def _build_run_for_trigger_type(*, trigger_type: str, alert_provider: str | None) -> Run:
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    options = _CreateRunOptionsView(
        account_id=None,
        trigger_id=None,
        owner_team_id=None,
        parent_run_id=None,
        rate_limit_key=None,
        work_item_id=None,
        work_item_refs=None,
        is_replay=None,
        variant_group_id=None,
        batch_id=None,
        variant_config_snapshot=None,
        feedback_correction=None,
        coalesce_key=None,
        ci_failure_coalesce_key=None,
        run_group_id=None,
        run_group_kind=None,
        thread_id=None,
        connector_binding_resolver=None,
        alert_provider=alert_provider,
    )
    identity = _CreateRunIdentity(
        thread_id=f"{org_id}:{run_id}",
        run_number=1,
        idempotency_key="key",
        work_item_id=None,
        work_item_refs=None,
        owner_team_id=None,
    )
    interception = _GuardrailInterception(
        payload={},
        results=[],
        redactions=[],
        blocked=False,
        block_message="",
        blocking_check_name="",
        observed_by_check={},
        summary_json=None,
    )
    return _build_created_run(
        run_id=run_id,
        org_id=org_id,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        queue_priority=5,
        trigger_type=trigger_type,
        execution_origin=None,
        stored_payload={},
        identity=identity,
        options=options,
        interception=interception,
        seam_coverage=[],
    )


def test_build_created_run_persists_observability_provenance() -> None:
    alert_run = _build_run_for_trigger_type(trigger_type="observability_alert", alert_provider="sentry")
    plain_run = _build_run_for_trigger_type(trigger_type="webhook", alert_provider=None)

    assert alert_run.trigger_type == "observability_alert"
    assert alert_run.stored_trigger_type == "webhook"
    assert alert_run.alert_provider == "sentry"
    assert plain_run.trigger_type == "webhook"
    assert plain_run.alert_provider is None


def test_hybrid_trigger_type_expressions_compile_without_bound_parameters() -> None:
    for model in (Trigger, Run, TriggerEvent):
        stmt = select(model.trigger_type, func.count()).group_by(model.trigger_type)
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "THEN 'observability_alert'" in sql
        assert "%(param_" not in sql
        assert "observability_alert" not in {str(value) for value in compiled.params.values()}
