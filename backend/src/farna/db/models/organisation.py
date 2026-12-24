import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Numeric,
    String,
    Uuid,
    event,
    func,
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, Base, SoftDeleteMixin
from farna.workspace_rules import WorkspaceRulesArtefactImmutableError, workspace_rules_compiled_fields_changed

# The nil-UUID sentinel organisation — the SYSTEM / no-tenant sentinel
# (seeded by migration 0172, ``0172_seed_orphan_organisation``, whose parent
# is 0171_runs_list_performance_indexes). It is infrastructure, not a customer
# org, and backs every write that has no tenant: unauthenticated public error
# ingest (api/routes/errors.py), org-less system errors (core/cron_helpers.py
# and core/error_tracking/saq_hooks.py), the cron system context, and the
# ``token_families.organisation_id`` server default. Rows written under it
# form a partition that is RLS-hidden from tenant sessions (the organisations
# table itself has NO RLS — the row is a visible sentinel, excluded from
# admin org listings).
#
# SYSTEM_ORG_ID is the ONE canonical definition: every call site imports it
# rather than re-typing the literal, so the value cannot drift between
# definitions (previously re-declared locally in cron_helpers.py and
# saq_hooks.py — FAR-1505).
SYSTEM_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

# The library registry sentinel organisation (FAR-826): library
# collection installs materialise registry primitives as shadow rows under it
# (library_service/install.py auto-creates the row on first install). It is
# infrastructure, not a customer org — excluded from admin org listings like
# the nil-UUID orphan. It is the SAME identity as
# core.library_service._seed_data.BUILTIN_ORG_ID (kept as two self-contained
# constants to avoid a db.models -> core layering inversion; the equality is
# pinned by tests/architecture/test_sentinel_org_ids.py).
REGISTRY_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Organisation(SoftDeleteMixin, Base):
    __tablename__ = "organisations"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'suspended', 'deleted')", name="ck_organisations_status"),
        CheckConstraint(
            "NOT triggers_paused OR triggers_paused_at IS NOT NULL",
            name="ck_organisations_triggers_paused_at",
        ),
        CheckConstraint(
            "NOT guardrails_kill_switch OR guardrails_kill_switch_at IS NOT NULL",
            name="ck_organisations_guardrails_kill_switch_at",
        ),
        Index(
            "uq_organisations_slug",
            "slug",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.current_timestamp())
    # created_by is deliberately NOT a foreign key: the first organisation must
    # exist before its first user, so a FK to accounts.id would block bootstrap
    # ordering. Migration 0245_drop_organisations_created_by_fk drops the
    # fk_organisations_created_by constraint the DB previously carried, matching
    # this non-FK ORM declaration.
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)

    settings_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    otel_config_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    plan_id: Mapped[str | None] = mapped_column(String(255))
    # Tenancy-bounded authorization kill-switch (ADR 047 DECISION 3). Dedicated
    # boolean column — NOT settings_json — atomic at statement level and
    # multi-backend safe. Default TRUE: enforcement is on unless explicitly off.
    authz_enforce: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Org-wide "pause all pipeline triggers" kill-switch. When TRUE, NEW
    # trigger-initiated runs (webhook/cron/polling/agent_signal/replay) are
    # blocked at the create_run gate; manual runs, MCP trigger_pipeline, and
    # scheduled reports are NOT paused. ``triggers_paused_at`` records when the
    # pause was last enabled (CHECK-constrained to be non-NULL while paused).
    triggers_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    triggers_paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Guardrails org-wide kill-switch (FAR-223 item 9): when TRUE every bound
    # guardrail downgrades to OBSERVE at run start (shadow-only — compute +
    # log, never block, never redact). It is NEVER a full disable — observe
    # mode still computes and logs. ``guardrails_kill_switch_at`` records when
    # it was last enabled (CHECK-constrained to be non-NULL while on, mirroring
    # the triggers-pause precedent).
    guardrails_kill_switch: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    guardrails_kill_switch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    daily_spend_limit: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    # The per-org cost values are NOT on this row. FAR-1833 moved the hard spend
    # ceilings (per-run and org lifetime) and the consumed total onto
    # ``organisation_cost_state`` keyed by ``org_id``, read/written under the
    # per-org cost-state advisory lock
    # (``farna.core.runner_capacity.lock_org_cost_state``). Keeping the cost
    # path off the ``organisations`` row removes the lock coupling (the D9
    # deadlock) between the finalize gate+accrual and the ceiling set/clear
    # endpoints. The retired ``max_run_cost_cents`` / ``spend_ceiling_cents`` /
    # ``org_cumulative_spend_cents`` columns and the
    # ``ck_organisations_cum_spend`` CHECK were dropped by migration
    # ``0349_drop_organisations_cost_columns`` (FAR-2027), together with their
    # mappings here, so the ORM metadata matches the live schema.
    deletion_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    deletion_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    export_bundle_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    # Guardrail config-as-code snapshot pin (FAR-219 T3): applied/proposed
    # content hashes, serialized YAML and status. Absence = never applied.
    guardrail_pins_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    # Read-only Workspace rules state (RULES-01/02): repository source, compiled
    # rule artefact, pinned digest and compiled digest. The compiled fields are
    # immutable in the product; only the repository source may change.
    workspace_rules_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict, server_default=text("'{}'"))


@event.listens_for(Organisation, "before_update")
def _block_workspace_rules_compiled_update(_mapper: object, _connection: object, target: Organisation) -> None:
    history = sa_inspect(target).attrs.workspace_rules_json.history
    if not history.has_changes():
        return
    old: Any = history.deleted[0] if history.deleted else {}
    new: Any = history.added[0] if history.added else {}
    if (isinstance(old, Mapping) or isinstance(new, Mapping)) and workspace_rules_compiled_fields_changed(old, new):
        raise WorkspaceRulesArtefactImmutableError(
            f"Organisation {getattr(target, 'id', '?')} compiled workspace rule artefact cannot be updated in place",
        )
