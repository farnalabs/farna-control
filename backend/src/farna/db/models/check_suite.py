import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Integer, Numeric, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

# Reserved ``legacy_suite_id`` for check definitions that had a NULL legacy
# ``suite_id`` string. The backfill migration (0126) creates ONE such sentinel
# CheckSuite per organisation (enforced by the UNIQUE(organisation_id,
# legacy_suite_id) constraint). A real user-named suite colliding with this
# exact string is astronomically unlikely; documented as reserved.
SENTINEL_LEGACY_SUITE_ID = "__NO_SUITE__"


class CheckSuite(OrgScoped):
    """First-class grouping entity for check definitions (FAR-374 Phase 1).

    Promotes the free-text ``CheckDefinition.suite_id`` tag into a real entity.
    ``legacy_suite_id`` preserves the original string value for the backfill and
    for read-back compatibility; new suites created through the UI leave it
    NULL. ``check_definition_ids`` is a denormalised JSON list of the check
    definitions that currently belong to the suite (kept in sync by the
    service layer in later phases).

    ``created_at`` / ``updated_at`` are provided by the ``TimestampMixin`` base.
    Not versioned in Phase 1 (versioning is a later phase).
    """

    __tablename__ = "check_suites"
    __table_args__ = (
        CheckConstraint(
            "visibility IN ('org', 'team')",
            name="ck_check_suites_visibility",
        ),
        # A team-scoped suite MUST name its owning team (mirrors model_backends).
        CheckConstraint(
            "visibility = 'org' OR owner_team_id IS NOT NULL",
            name="ck_check_suites_team_owner",
        ),
        # One backfilled suite per (organisation, legacy string tag). Postgres
        # treats NULL legacy_suite_id as distinct per row, so new UI-created
        # suites (legacy_suite_id NULL) are not constrained by this.
        UniqueConstraint(
            "organisation_id",
            "legacy_suite_id",
            name="uq_check_suites_org_legacy_suite_id",
        ),
    )

    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True)
    visibility: Mapped[str] = mapped_column(String(10), nullable=False, server_default="org")
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # Denormalised list of checks.id belonging to this suite.
    # Physical jsonb (0130); JSONB_COL keeps the ORM declaration honest while
    # preserving SQLite (test-only) parity.
    check_definition_ids: Mapped[list[uuid.UUID]] = mapped_column(JSONB_COL, nullable=False, default=list)
    # Optional reference to an input set / dataset (Phase 2 concept). NULL in
    # Phase 1 — reserved column so later phases don't need a migration.
    input_set_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Original free-text suite tag (FAR-374 backfill). NULL for suites created
    # through the new UI.
    legacy_suite_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Check-suite versioning (FAR-382): mirrors ``Check.version`` — an
    # integer starting at 1, bumped on edit so a suite-level change is an
    # explicitly version-scoped event. ``pre_version_raw`` snapshots the suite
    # definition as it existed before the current version was stamped (nullable
    # for suites that have never been edited since versioning).
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    pre_version_raw: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=True, index=True)

    # ------------------------------------------------------------------ #
    # Regression alerting config (FAR-379) — org-scoped via OrgScoped.   #
    # ------------------------------------------------------------------ #
    # Rolling N-run baseline window used when resolving the comparison baseline:
    # ``N`` forms the baseline from the N most-recent completed same-tuple prior
    # runs (``detect_regressions`` aggregates them); ``None`` keeps the
    # single-latest baseline. The window controls HOW MANY prior runs form the
    # baseline, never WHETHER to compare or alert — a NULL window still resolves
    # a single-latest baseline and alerting is governed by the regression signal.
    baseline_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Pass-rate drop threshold (as a fraction, 0..1) the observed drop must
    # exceed before an alert is dispatched. ``None`` = defer entirely to the
    # Phase 3 ``regressed`` detection flag. Mirrors the definition-level
    # ``pass_threshold`` semantic — a 0..1 fraction, ``Numeric(8,4)`` here.
    minimum_delta: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), nullable=True)
    # Silence window (minutes) between regression alerts for a suite — the
    # per-suite rate limit so a single sustained regression does not spam the
    # log on every run within the window. ``None`` = no time-based rate limit
    # (idempotency on ``suite_run_id`` still applies).
    cooldown: Mapped[int | None] = mapped_column(Integer, nullable=True)
