import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    event,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from farna.db.models.base import JSONB_COL, OrgScoped

if TYPE_CHECKING:
    from farna.db.models.check_suite_run import CheckSuiteRun


class CheckResult(OrgScoped):
    __tablename__ = "check_results"
    __table_args__ = (
        # FAR-969: org-scoped composite FK. A plain FK to ``checks.id`` does not
        # enforce same-org binding: Postgres referential-integrity checks run
        # with elevated privilege and therefore bypass the ``rls_org_isolation``
        # policy on ``checks``. Referencing the ``(id, organisation_id)`` pair —
        # backed by ``uq_checks_id_organisation_id`` — makes a cross-organisation
        # ``check_id`` unrepresentable, matching the pattern already used by
        # ``policy_gates`` and ``policy_gate_decisions``.
        ForeignKeyConstraint(
            ["check_id", "organisation_id"],
            ["checks.id", "checks.organisation_id"],
            ondelete="CASCADE",
            name="fk_check_results_check_org",
        ),
        # ADR 066 D5/D6: ``outcome`` is the truth, with ``error`` a third state
        # meaning "no verdict was produced". Deliberately no server default —
        # a write that forgets the outcome must fail rather than record a fail.
        CheckConstraint(
            "outcome IN ('pass', 'fail', 'error')",
            name="ck_check_results_outcome",
        ),
        # ADR 066 §0: confidence provenance is a closed vocabulary.
        CheckConstraint(
            "judge_confidence_kind IS NULL OR judge_confidence_kind IN ('vendor_claimed_calibrated', 'model_self_reported', 'unavailable')",
            name="ck_check_results_judge_confidence_kind",
        ),
        # ADR 066 D14: cost provenance is a closed vocabulary (nullable on
        # non-judge rows).
        CheckConstraint(
            "cost_basis IS NULL OR cost_basis IN ('vendor_reported', 'provider_reported', 'unpriced')",
            name="ck_check_results_cost_basis",
        ),
        # FAR-2028: finding resolution vocabulary.
        CheckConstraint(
            "resolution IN ('accepted', 'dismissed', 'superseded', 'pending')",
            name="ck_check_results_resolution",
        ),
        # FAR-2055: the compliance evidence index counts
        # ``count(DISTINCT check_id)`` over an org
        # (compliance/evidence_index.py). The single-column check_id index and
        # the (organisation_id, evaluated_at) index (migration 0218) cannot
        # answer it without a heap fetch per row; this composite makes the
        # aggregate index-only and org-bounded. Mirrors migration 0328.
        Index("ix_check_results_org_check_id", "organisation_id", "check_id"),
    )

    # ``run_id`` is nullable since FAR-376: a CheckSuiteRun-produced per-case outcome
    # is attributed to a ``suite_run`` (below), not to a pipeline ``Run``. The
    # legacy pipeline-window path still populates ``run_id``; the legacy
    # ``detect_regressions`` query joins ``runs`` (INNER JOIN) so it naturally
    # excludes the NULL-``run_id`` suite-run rows and never mixes them in.
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # FAR-376: per-case outcome attribution to a ``CheckSuiteRun``. Nullable — rows
    # produced by the legacy pipeline path keep it NULL.
    suite_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("check_suite_runs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # FAR-644: no FK to nodes.id — ``nodes`` is the deprecated composite-template
    # store; these node ids are JSON-graph ids (pipelines.graph_nodes_json) that
    # never materialise as ``nodes`` rows (see migration 0170's correction), so
    # an enforced FK would reject every legitimate write.
    node_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    # FAR-969: ``check_id`` is the local half of the composite org-scoped FK
    # declared in ``__table_args__`` (``fk_check_results_check_org``) — it carries
    # no standalone ``ForeignKey`` so the pair is enforced together.
    check_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False, index=True)
    # Check-definition version snapshot (FAR-382): the integer ``version`` of the
    # check definition that scored this result, captured at write time so a later
    # version bump (rubric change) never makes an old result look like a
    # regression. NULL for legacy rows written before versioning was cut over —
    # such rows should be resolved to the definition's current (latest) version.
    check_definition_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ``passed`` is the compatibility projection of ``outcome`` (ADR 066 D5),
    # never the truth. ``error`` projects to False so a block gate fails closed.
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # FAR-2058 stage 2: the rollout window is closed, so the database owns the
    # invariant. There is deliberately no server default: a writer that omits
    # the verdict must fail rather than silently record a failure.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Schema-versioned verdict envelope (ADR 066 D5). Physical jsonb; the
    # shared JSONB_COL alias keeps SQLite (test-only) parity.
    judge_result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL, nullable=True)
    # Denormalised confidence provenance (envelope key ``confidence_kind``).
    judge_confidence_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ADR 066 D18: question-set identity (sha256 over questions + pass_rule +
    # verdict_kind) so regression segments never mix question sets.
    question_set_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ADR 066 D7: whether the verdict's cascade ran an escalated rung.
    escalated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    # ADR 066 D14: estimated judge cost provenance and nominal estimate. NULL on
    # non-judge rows; ``unpriced`` with NULL estimate means "cost unavailable".
    cost_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    # Coded reason when ``outcome == 'error'`` (the judge sub-namespace of the
    # run error taxonomy). NULL on pass/fail.
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(2000))
    observed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.current_timestamp(), nullable=False)
    # Finding resolution (FAR-2028): accepted / dismissed / superseded / pending.
    # Applies to both check and guardrail findings (guardrails are check_type='guardrail').
    resolution: Mapped[str] = mapped_column(String(20), nullable=False, server_default="pending", default="pending")
    resolution_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)

    suite_run: Mapped["CheckSuiteRun"] = relationship(back_populates="check_results")


@event.listens_for(CheckResult, "before_insert")
def _require_outcome_on_insert(mapper: Any, connection: Any, target: CheckResult) -> None:
    """Application-layer NOT NULL while the DB column is still nullable.

    The 0330 EXPAND migration cannot set NOT NULL while the previous image is
    serving (that image has no ``outcome`` and would fail every insert). This
    guard is the contract in the meantime: a NEW-image write that forgets the
    value fails loudly instead of introducing a NULL. It covers ORM INSERTs
    (the only production write path); STAGE 2 makes the database enforce it.
    """
    if target.outcome is None:
        raise ValueError("CheckResult.outcome is required (FAR-2040 expand contract): set it on every insert; stage 2 sets the database column NOT NULL.")
