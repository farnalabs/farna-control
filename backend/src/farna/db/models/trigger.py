import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Uuid,
    case,
    event,
    func,
    text,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped, SoftDeleteMixin
from farna.db.pipeline_ownership import stamp_owner_from_pipeline

#: Logical first-class trigger type for Sentry / Datadog alert webhooks.
#: Stored as the frozen CHECK-allowed ``webhook`` trigger_type plus the
#: ``alert_provider`` discriminator (ADR 075 R1 compatibility shape: widening a
#: CHECK is contraction and forbidden in an expand-only migration).
OBSERVABILITY_ALERT_TRIGGER_TYPE = "observability_alert"
OBSERVABILITY_ALERT_STORED_TYPE = "webhook"
OBSERVABILITY_ALERT_PROVIDERS: frozenset[str] = frozenset({"sentry", "datadog"})


class Trigger(SoftDeleteMixin, OrgScoped):
    __tablename__ = "triggers"
    __table_args__ = (
        CheckConstraint(
            "trigger_type IN ('manual', 'webhook', 'cron', 'polling', 'agent_signal', 'ongoing', 'slack_app_mention')",
            name="ck_triggers_type",
        ),
        # An observability-alert trigger is stored as trigger_type='webhook'
        # plus an alert_provider discriminator (sentry / datadog). NULL on every
        # other trigger. Matches migration 0405.
        CheckConstraint(
            "alert_provider IS NULL OR (trigger_type = 'webhook' AND alert_provider IN ('sentry', 'datadog'))",
            name="ck_triggers_alert_provider",
        ),
        CheckConstraint("max_concurrent_runs > 0", name="ck_triggers_max_concurrent_runs"),
        # Ongoing triggers (FAR-158) are cost-controlled at the DB level: a daily
        # spend limit is REQUIRED (non-null, > 0) and the target pool size
        # ``max_concurrent_runs`` is bounded 1..20. Both are partial CHECKs — they
        # only apply to ``trigger_type = 'ongoing'`` rows — mirroring migration
        # 0094_ongoing_trigger_type.
        CheckConstraint(
            "trigger_type <> 'ongoing' OR (daily_spend_limit IS NOT NULL AND daily_spend_limit > 0)",
            name="ck_triggers_ongoing_spend_limit",
        ),
        CheckConstraint(
            "trigger_type <> 'ongoing' OR (max_concurrent_runs BETWEEN 1 AND 20)",
            name="ck_triggers_ongoing_target_range",
        ),
        # FAR-377 run-kind discriminator: 'run' (the existing behaviour, fires a
        # pipeline Run) or 'suite_run' (fires a CheckSuiteRun execution instead).
        CheckConstraint("run_kind IN ('run', 'suite_run')", name="ck_triggers_run_kind"),
        # FAR-681 slice 2: (organisation, pipeline, name) is the declarative-
        # apply trigger identity — unique among LIVE rows (soft-deleted rows
        # release their name, the 0127 pattern). Matches migration 0201.
        Index(
            "uq_triggers_org_pipeline_name",
            "organisation_id",
            "pipeline_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND name IS NOT NULL"),
            sqlite_where=text("deleted_at IS NULL AND name IS NOT NULL"),
        ),
    )

    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # ADR 070 Phase 1A: the owning team, inherited from ``pipelines.owner_team_id``
    # (migration 0369) so the Phase 1B team predicate can key on this row instead
    # of joining to ``pipelines``. Unlike a run's owner - a historical fact
    # resolved at ``created_at`` - a trigger is part of the pipeline's live
    # definition, so it follows the pipeline's CURRENT owner: a reassignment moves
    # the trigger with the pipeline. ``ON DELETE RESTRICT`` mirrors
    # ``pipelines.owner_team_id``: a team that still owns triggers cannot be
    # hard-deleted.
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True)
    # FAR-681 slice 2 / FAR-2227: the trigger's required name; (pipeline, name)
    # is also the declarative-apply identity. Backfilled and made NOT NULL by
    # migration 0339.
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Stored trigger type. The public attribute is the ``trigger_type`` hybrid
    # below, which surfaces ``observability_alert`` when ``alert_provider`` is
    # set while the column itself stays inside the frozen CHECK vocabulary.
    stored_trigger_type: Mapped[str] = mapped_column("trigger_type", String(20), nullable=False)
    # FAR-59: observability alert provider discriminator ('sentry' / 'datadog').
    # NULL for every classic trigger; set only on observability-alert triggers.
    alert_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    max_concurrent_runs: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    daily_spend_limit: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True)
    # Cron-specific fields (nullable for non-cron trigger types)
    cron_expression: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cron_timezone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_fire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # FAR-190 no-delivery streak engine — the lower boundary of an ongoing
    # trigger's no-delivery streak. The streak is bounded by
    # GREATEST(last_delivery_at, streak_epoch): the epoch is anchored at
    # migration backfill, at creation, and on EVERY active=True transition (via
    # the shared cron_helpers.anchor_trigger_streak_epoch helper) so pre-existing
    # no-delivery history can never mass-deactivate on tick 1 and a re-enabled
    # trigger's streak restarts from its re-enable moment. NULL (rolling-deploy
    # skew) fails SAFE: the engine's boundary COALESCEs it to now(), so a NULL
    # epoch can never be deactivated until the row is re-anchored. server_default
    # mirrors the migration backfill so no insert path can leave an unanchored
    # row.
    streak_epoch: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.current_timestamp(), nullable=True)
    # FAR-377 run-kind discriminator. 'run' (DEFAULT) fires a pipeline Run;
    # 'suite_run' fires a CheckSuiteRun execution. Additive — existing rows are 'run'.
    run_kind: Mapped[str] = mapped_column(String(20), nullable=False, server_default="run")
    # FAR-377: the check suite a 'suite_run' trigger executes. The check dataset +
    # schedule config + model backend + scenario inputs live in ``config_json``;
    # ``pipeline_id`` remains NOT NULL as the suite's owning/placeholder pipeline.
    check_suite_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("check_suites.id", ondelete="RESTRICT"), nullable=True, index=True)

    # FAR-59: the logical trigger type. An observability-alert trigger (stored
    # as trigger_type='webhook' + alert_provider) reads as ``observability_alert``
    # in Python and in SQL predicates, so serializers, list filters and MCP
    # reads all agree without rewriting the frozen CHECK vocabulary.
    @hybrid_property
    def trigger_type(self) -> str:
        if self.alert_provider is not None:
            return OBSERVABILITY_ALERT_TRIGGER_TYPE
        return self.stored_trigger_type

    @trigger_type.inplace.setter
    def _trigger_type_setter(self, value: str) -> None:
        if value == OBSERVABILITY_ALERT_TRIGGER_TYPE:
            raise ValueError("observability_alert triggers are stored as trigger_type='webhook' with alert_provider set; build one with stored_trigger_type='webhook' and alert_provider")
        self.stored_trigger_type = value

    @trigger_type.inplace.expression
    @classmethod
    def _trigger_type_expression(cls) -> ColumnElement[str]:
        return case(
            (cls.alert_provider.isnot(None), OBSERVABILITY_ALERT_TRIGGER_TYPE),
            else_=cls.stored_trigger_type,
        )


# ADR 070 Phase 1A safety net: any ORM insert that did not stamp
# ``owner_team_id`` inherits the parent pipeline's current owner in the same
# transaction (see ``farna.db.pipeline_ownership``). Registered on the model, not
# in a session factory, so it also covers writers that build their own session.
event.listen(Trigger, "before_insert", stamp_owner_from_pipeline())
