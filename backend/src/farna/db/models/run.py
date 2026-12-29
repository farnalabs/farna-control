import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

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
    Text,
    UniqueConstraint,
    Uuid,
    case,
    literal_column,
    text,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import expression
from sqlalchemy.sql.compiler import SQLCompiler

from farna.db.models.base import JSONB_COL, JSONB_COL_NONE_AS_NULL, ONDELETE_SET_NULL, OrgScoped
from farna.db.models.trigger import OBSERVABILITY_ALERT_TRIGGER_TYPE
from farna.lifecycle import (
    ACTIVE_RUN_STATUSES,
    ALL_RUN_STATUSES,
    AWAITING_HUMAN_STATUS,
    HITL_ACTIONABLE_RUN_STATUSES,
    HITL_CLAIMABLE_RUN_STATUSES,
    HITL_PARKED_STATUS,
    ONGOING_ACTIVE_STATUSES,
    PIPELINE_CAPACITY_STATUSES,
    REDISPATCHABLE_STATUSES,
    RUN_STATUS_WHITELIST,
    SUCCESS_STATUSES,
    TERMINAL_STATUSES,
)
from farna.vocab_compat import (
    STORAGE_TERMINAL_STATUS_SQL,
    StorageStatusType,
    storage_status_sql_in_list,
)

# FAR-2705: the run-status vocabulary and every derived projection now live in
# the dependency-free leaf ``farna.lifecycle`` (the transition table is
# the single source of truth). The names are re-exported here because this model
# module is the historical import site for every consumer, and ``__all__`` marks
# them as intentional re-exports (never dead imports).
__all__ = [
    "ACTIVE_RUN_STATUSES",
    "AWAITING_HUMAN_STATUS",
    "HITL_ACTIONABLE_RUN_STATUSES",
    "HITL_CLAIMABLE_RUN_STATUSES",
    "HITL_PARKED_STATUS",
    "ONGOING_ACTIVE_STATUSES",
    "PIPELINE_CAPACITY_STATUSES",
    "REDISPATCHABLE_STATUSES",
    "RUN_STATUS_WHITELIST",
    "SUCCESS_STATUSES",
    "TERMINAL_STATUSES",
]

#: Shared CHECK/index fragment prefix, so every ``status IN (...)`` predicate is
#: built from one literal rather than three copies (S1192).
_STATUS_IN_PREFIX = "status IN ("

#: The ``ck_runs_status`` CHECK text is DERIVED from the lifecycle vocabulary —
#: never a second hand-written literal list. A status added to the table lands
#: in the constraint automatically. R1 keeps the legacy stored vocabulary
#: (``eval_failed``) in the database constraint while the lifecycle and ORM
#: surface the logical Check vocabulary (``check_failed``); the unit test parses
#: this constraint back and asserts it equals the mapped storage vocabulary.
CK_RUNS_STATUS_SQL: str = _STATUS_IN_PREFIX + storage_status_sql_in_list(ALL_RUN_STATUSES) + ")"

if TYPE_CHECKING:
    from farna.db.models.organisation import Organisation
    from farna.db.models.pipeline import Pipeline
    from farna.db.models.pipeline_snapshot import PipelineSnapshot
    from farna.db.models.team import Team


# TERMINAL_STATUSES / SUCCESS_STATUSES / ACTIVE_RUN_STATUSES are imported above
# from ``farna.lifecycle`` — the transition table there is the single
# source of truth (FAR-2705). The vocabulary is a subset of the
# ``ck_runs_status`` CHECK constraint below; the never-entered
# ``waiting_for_lock`` sub-state was excised in migration 0074/0075 (rows
# backfilled to ``pending``) and MUST NOT reappear.
#
# ``unknown`` is a non-terminal recovery status (outcome indeterminate, still
# holds its slot until an operator reconciles it). ``hitl_parked`` is a
# non-terminal parked state (gate expired unanswered; the run is out of review
# state but not finalised). Both are active; only the pipeline-capacity
# projection excludes parked runs.

# ---------------------------------------------------------------------------
# FAR-1233 — WHY a run was cancelled. The CLOSED vocabulary behind
# ``runs.cancel_reason``, enforced at the DB by ``ck_runs_cancel_reason``
# (created by migration 0260; the constraint text is maintained by migration
# 0275_run_cancel_reason_vocabulary, which reconciled it to this vocabulary
# after FAR-1104 renamed the values).
#
# ``NULL`` is a first-class value: every run cancelled BEFORE 0260 has no
# reason recorded and the run detail page renders a neutral
# "reason not recorded" fallback rather than guessing.
#
# Adding a cause means adding the constant here, widening the CHECK value in
# ``ck_runs_cancel_reason`` via a NEW migration (the constraint text ships in
# migration 0275 — never edit a shipped migration; migration-owned, per the
# repo parity rule: the DB-side vocabulary backstop is not duplicated in the
# ORM), and the write site — together, never as a follow-up.
# ---------------------------------------------------------------------------
CANCEL_REASON_USER_REQUESTED: Final[str] = "user_requested"
CANCEL_REASON_AGENT_REQUESTED: Final[str] = "agent_requested"
CANCEL_REASON_HITL_REVIEW_EXPIRED: Final[str] = "hitl_review_expired"
CANCEL_REASON_HITL_REVIEW_MISSING: Final[str] = "hitl_review_missing"
CANCEL_REASON_VALUES: frozenset[str] = frozenset(
    {
        CANCEL_REASON_USER_REQUESTED,
        CANCEL_REASON_AGENT_REQUESTED,
        CANCEL_REASON_HITL_REVIEW_EXPIRED,
        CANCEL_REASON_HITL_REVIEW_MISSING,
    }
)

# ``runs.cancelled_by`` sentinel for a system-owned cancellation (a watchdog /
# terminalizer, or a caller with no authenticated account in scope). Every
# other value is the acting account id rendered as text.
CANCELLED_BY_SYSTEM: Final[str] = "system"

# ---------------------------------------------------------------------------
# FAR-1141 / ADR-042 — WHERE the run's work was executed. The CLOSED
# vocabulary behind ``runs.execution_origin`` (migration 0288), single-sourced
# here so the write site (``crud.run.create_run``), the readers (runs API,
# ``run_daily_facts`` copy) and any future consumer share ONE spelling.
#
#   * EXECUTION_ORIGIN_DISPATCHED — the run's frozen snapshot graph contains
#     at least one ``dispatch`` node, i.e. part of the work is executed
#     OUTSIDE Modulo and merely witnessed/triggered by it.
#   * ``NULL`` — executed by Modulo, OR the run predates this column (legacy).
#     Existing rows are deliberately never backfilled (ADR 042: existing runs
#     keep their current provenance unchanged).
#
# No DB CHECK constraint backs this yet (see migration 0288): with exactly one
# member and every write site importing the constant, a constraint would cost
# a full-table validation scan on ``runs`` for no additional safety. Adding a
# value means adding it here AND widening any future constraint in the same
# change.
# ---------------------------------------------------------------------------
EXECUTION_ORIGIN_DISPATCHED: Final[str] = "dispatched"
EXECUTION_ORIGIN_VALUES: frozenset[str] = frozenset({EXECUTION_ORIGIN_DISPATCHED})

# ---------------------------------------------------------------------------
# FAR-153 / §15.1 (agent-failure UX v6) — WHY a run is an attempt of another.
# The CLOSED vocabulary behind ``runs.run_group_kind``:
#
#   * RUN_GROUP_KIND_RETRY — a retry attempt: a CHILD row whose graph runs
#     CLEAN on a fresh ``langgraph_thread_id`` (the default ``create_run``
#     thread; no override).
#   * RUN_GROUP_KIND_RESUME — a resume attempt: a CHILD row that inherits
#     its parent's ``langgraph_thread_id`` via ``create_run(thread_id=...)``
#     so it continues the parent's checkpoint.
#   * ``NULL`` — a root run, or a signal / correction / work-item child
#     (those keep their existing rollup behaviour; the new grouping logic
#     filters ``run_group_kind IN ('retry','resume')``).
#
# Like ``EXECUTION_ORIGIN_VALUES`` above, no DB CHECK backs this yet (§15.12
# schema diff lists no constraint): a CHECK validated against the populated
# ``runs`` table costs a full-table scan for no safety the write site does
# not already provide — ``crud.run.create_run`` refuses any value outside
# this set at the persist boundary. Adding a value means adding it here AND
# widening any future constraint in the same change.
# ---------------------------------------------------------------------------
RUN_GROUP_KIND_RETRY: Final[str] = "retry"
RUN_GROUP_KIND_RESUME: Final[str] = "resume"
RUN_GROUP_KIND_VALUES: frozenset[str] = frozenset({RUN_GROUP_KIND_RETRY, RUN_GROUP_KIND_RESUME})


# HITL_PARKED_STATUS / AWAITING_HUMAN_STATUS, PIPELINE_CAPACITY_STATUSES,
# HITL_ACTIONABLE_RUN_STATUSES, HITL_CLAIMABLE_RUN_STATUSES and
# ONGOING_ACTIVE_STATUSES are all imported above from
# ``farna.lifecycle`` (FAR-2705). Their derivation:
#
# * PIPELINE_CAPACITY_STATUSES is the executing projection: a run parked on a
#   human decision is not executing (the 2026-09-04 incident: 20
#   awaiting_human runs consumed a 20-cap pipeline for 26h). The ORG-level
#   ``run_concurrency_limit`` gate still counts parked runs (it uses
#   ``ACTIVE_RUN_STATUSES - {'pending'}``), so they remain org-bounded.
# * HITL_ACTIONABLE_RUN_STATUSES is the gate-claim endpoints: every status a
#   gate can be claimed from (``awaiting_human``, ``hitl_parked``) plus every
#   status a claim leaves the run in (``claimed``, ``hitl_parked``). An
#   undecided gate on any other status is data rot.
# * HITL_CLAIMABLE_RUN_STATUSES is exactly the claim sources (``awaiting_human``
#   and ``hitl_parked`` — park != decide, so a parked run's gate stays
#   claimable). ``claimed`` is accepted only for the same-account re-claim arm
#   (FAR-686), never by the base set.
# * ONGOING_ACTIVE_STATUSES (FAR-158) is queued plus in-flight runs: an ongoing
#   trigger tops its pipeline up to ``max_concurrent_runs`` of them. Parked runs
#   are excluded so a never-answered gate cannot starve the pool, and
#   ``unknown`` is excluded so a stuck recovery never triggers a top-up (it is
#   not a fresh unit of work).


class _GenRandomUuid(expression.FunctionElement[str]):
    """Dialect-portable server_default for ``runs.claim_token``.

    Migration 0074 makes ``claim_token`` NOT NULL with a
    ``gen_random_uuid()::text`` server_default on Postgres. The ORM model
    mirrors that so ORM-created schemas (unit tests on in-memory SQLite, dev
    mode) stay valid: Postgres renders the native function, SQLite falls back
    to ``hex(randomblob(16))`` (a valid 32-char hex UUID).
    """

    type = String(128)
    inherit_cache = True


@compiles(_GenRandomUuid)
def _compile_postgres_default(_element: _GenRandomUuid, _compiler: SQLCompiler, **kw: Any) -> str:
    return "gen_random_uuid()::text"


@compiles(_GenRandomUuid, "sqlite")
def _compile_sqlite_default(_element: _GenRandomUuid, _compiler: SQLCompiler, **kw: Any) -> str:
    return "lower(hex(randomblob(16)))"


class Run(OrgScoped):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(
            "trigger_type IN ('manual', 'webhook', 'cron', 'polling', 'agent_signal', 'ongoing', 'correction', 'slack_app_mention', 'rerun')",
            name="ck_runs_trigger_type",
        ),
        CheckConstraint(
            "alert_provider IS NULL OR alert_provider IN ('sentry', 'datadog')",
            name="ck_runs_alert_provider",
        ),
        CheckConstraint(
            CK_RUNS_STATUS_SQL,
            name="ck_runs_status",
        ),
        # FAR-3739: capacity-queue priority snapshot (0..9, lower runs sooner).
        # Resolved once inside create_run (parent run's value when parent_run_id
        # is set, else the pipeline's value) and never rewritten afterwards.
        # Migration 0412.
        CheckConstraint(
            "queue_priority BETWEEN 0 AND 9",
            name="ck_runs_queue_priority",
        ),
        UniqueConstraint("organisation_id", "run_number", name="uq_runs_org_run_number"),
        # Probe sample query (organisation_id, started_at) — migration 0066.
        Index("ix_runs_probe", "organisation_id", "started_at"),
        # Per-trigger daily-spend-limit enforcement readers (cron_helpers /
        # polling) + billing overview — (organisation_id, created_at). This is
        # served by ix_runs_org_created_pipeline (organisation_id, created_at)
        # INCLUDE (pipeline_id) declared below; the dedicated ix_runs_refusal
        # index was intentionally dropped by migration 0197_runs_index_and_constraint_fixes
        # because it was a strict prefix and only doubled write amplification.
        # Per-pipeline trigger rate-limit backstop (migration 0117 / #1105) —
        # one active run per (pipeline, rate_limit_key). create_run admits
        # atomically and translates the IntegrityError to a rate-limit error.
        Index(
            "uq_runs_pipeline_rate_limit_key",
            "pipeline_id",
            "rate_limit_key",
            unique=True,
            postgresql_where=text("rate_limit_key IS NOT NULL"),
        ),
        # FAR-332 batch-scoped variant comparison — one batch = one batch_id
        # shared by every run fired together; the (variant_group_id, batch_id)
        # composite powers the batch compare read. Migration 0118.
        Index("ix_runs_variant_group_batch", "variant_group_id", "batch_id"),
        # Runs-page list total COUNT (migration 0171) — the list's count query
        # filters org + join pipelines (needs pipeline_id per run). The INCLUDE
        # column keeps that COUNT index-only (no heap fetch per run) without
        # widening the (organisation_id, created_at) key that also serves the
        # created_at DESC page ordering. Active-run counts (org/pipeline +
        # status IN (...)) are already served by migration 0155's
        # ix_runs_organisation_status / ix_runs_pipeline_status, which — like
        # 0155's other hot-query indexes — are intentionally NOT declared here;
        # a duplicate org+status index would tax the hottest write path of the
        # biggest table (status is updated on every run transition).
        Index(
            "ix_runs_org_created_pipeline",
            "organisation_id",
            "created_at",
            postgresql_include=["pipeline_id"],
        ),
        # Error-code analytics (migration 0202) — error_tracking.py:345-349
        # filters on (organisation_id, error_code IN capacity markers) and the
        # RLS-scoped failure-reason breakdown (crud/run.py:3168-3180) filters
        # error_code IS NOT NULL and groups by it.
        Index(
            "ix_runs_org_error_code",
            "organisation_id",
            "error_code",
            postgresql_where=text("error_code IS NOT NULL"),
        ),
        # FAR-2055: the compliance evidence index counts
        # ``count(DISTINCT snapshot_id)`` over an org
        # (compliance/evidence_index.py). The single-column organisation and
        # snapshot indexes cannot answer that without a heap fetch per run;
        # this composite makes the aggregate an index-only scan. ``snapshot_id``
        # is immutable on a run, so the write cost is one narrow entry per run
        # creation (not one per status transition). Mirrors migration 0328.
        Index("ix_runs_org_snapshot_id", "organisation_id", "snapshot_id"),
        # FAR-1438 — workspace-input drift compensating sweep
        # (core/cron_helpers.py::_sweep_workspace_input_drift_flags): its
        # bounded SELECT filters status IN (TERMINAL_STATUSES) AND
        # workspace_inputs_drift_detected IS NULL, ORDER BY id, LIMIT 200 and
        # runs every reconcile tick (60s). Migration 0238 added the column
        # with no index, so once the historical NULL set drains the planner
        # seq-scans the whole runs table per tick. The partial predicate is
        # the sweep's WHERE VERBATIM (both conjuncts), so every entry already
        # passes the filter and the (id) key serves ORDER BY id as a plain
        # ordered scan stopping at LIMIT 200. Migration 0278; parity with the
        # sweep predicate is guarded by
        # tests/unit/db/test_migration_0278_runs_workspace_drift_sweep_index.py.
        # FAR-1487 (migration 0284) re-created it with ``rejected`` in the IN
        # list so the widened TERMINAL_STATUSES sweep still matches the predicate.
        Index(
            "ix_runs_workspace_drift_sweep",
            "id",
            postgresql_where=text(_STATUS_IN_PREFIX + STORAGE_TERMINAL_STATUS_SQL + ") AND workspace_inputs_drift_detected IS NULL"),
            sqlite_where=text(_STATUS_IN_PREFIX + STORAGE_TERMINAL_STATUS_SQL + ") AND workspace_inputs_drift_detected IS NULL"),
        ),
        # FAR-2116 — pipeline-decay alerting (core/pipeline_decay_alerts.py).
        # The sweep runs on EVERY reconcile tick (60s) and reads a 2-hour
        # rolling window of webhook-triggered terminal runs, grouped by
        # pipeline. Without a supporting index that is a full scan of ``runs``
        # (the largest table) once a minute, forever. The partial predicate is
        # the sweep's OWN static filter verbatim (``trigger_type`` + the
        # terminal-status list), so only webhook runs that reached a terminal
        # state ever enter the index — a small, self-pruning slice — and
        # ``completed_at`` (the range key) makes the window a bounded index
        # scan. The INCLUDE columns make the aggregate index-only.
        # Migration 0334; the predicate/status-vocabulary parity is guarded by
        # tests/unit/db/test_migration_0334_runs_webhook_decay_sweep_index.py.
        Index(
            "ix_runs_webhook_decay_sweep",
            "completed_at",
            postgresql_include=[
                "organisation_id",
                "pipeline_id",
                "status",
                "node_deadline_watchdog_fired_count",
            ],
            postgresql_where=text("trigger_type = 'webhook' AND status IN (" + STORAGE_TERMINAL_STATUS_SQL + ")"),
            sqlite_where=text("trigger_type = 'webhook' AND status IN (" + STORAGE_TERMINAL_STATUS_SQL + ")"),
        ),
        # FAR-3739 (migration 0412): the dispatcher_reconcile candidate-page
        # keyset order is the static triple (queue_priority, created_at, id),
        # so the partial index was replaced in place with the priority-first
        # four-column key under the same REDISPATCHABLE_STATUSES predicate.
        Index(
            "ix_runs_reconcile_candidate_page",
            "organisation_id",
            "queue_priority",
            "created_at",
            "id",
            postgresql_where=text(_STATUS_IN_PREFIX + storage_status_sql_in_list(REDISPATCHABLE_STATUSES) + ")"),
            sqlite_where=text(_STATUS_IN_PREFIX + storage_status_sql_in_list(REDISPATCHABLE_STATUSES) + ")"),
        ),
        # FAR-153 / §15.1 — the two partial unique indexes that REPLACE the
        # former global UNIQUE(langgraph_thread_id) (dropped by migration
        # 0302_runs_run_grouping):
        #
        # 1. Exactly ONE resume child per parent: a second resume of the same
        #    stalled parent is rejected at the DB (409 at the API), while a
        #    resume child that itself stalls can be resumed again because its
        #    parent is a DIFFERENT row — so resume-of-resume chains work.
        Index(
            "uq_runs_resume_parent",
            "parent_run_id",
            unique=True,
            postgresql_where=text("run_group_kind = 'resume'"),
            sqlite_where=text("run_group_kind = 'resume'"),
        ),
        # 2. Global thread uniqueness for every NON-resume row (roots,
        #    retries, signal/correction/work-item children, legacy rows):
        #    only a resume child may share its parent's thread, and only to
        #    continue that parent's checkpoint — the "only their parent's"
        #    half is enforced by ``crud.run.create_run``, which reads the
        #    parent and rejects a resume whose thread_id is not the
        #    parent's langgraph_thread_id (the indexes below exclude resume
        #    rows, so they cannot make that check themselves).
        #    ``IS NOT`` on SQLite has the
        #    same null-safe semantics as ``IS DISTINCT FROM`` on Postgres
        #    (NULL kind IS NOT 'resume' -> true), so both dialects index
        #    exactly the rows the spec names.
        Index(
            "uq_runs_thread_non_resume",
            "langgraph_thread_id",
            unique=True,
            postgresql_where=text("run_group_kind IS DISTINCT FROM 'resume'"),
            sqlite_where=text("run_group_kind IS NOT 'resume'"),
        ),
    )

    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("pipeline_snapshots.id", ondelete="RESTRICT"), nullable=False, index=True)
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("triggers.id", ondelete=ONDELETE_SET_NULL), index=True)
    stored_trigger_type: Mapped[str] = mapped_column("trigger_type", String(20), nullable=False)
    alert_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)

    @hybrid_property
    def trigger_type(self) -> str:
        if self.alert_provider is not None:
            return OBSERVABILITY_ALERT_TRIGGER_TYPE
        return self.stored_trigger_type

    @trigger_type.inplace.setter
    def _trigger_type_setter(self, value: str) -> None:
        if value == OBSERVABILITY_ALERT_TRIGGER_TYPE:
            raise ValueError("observability_alert runs use stored trigger_type webhook with alert_provider set; create one through create_run with alert_provider")
        self.stored_trigger_type = value

    @trigger_type.inplace.expression
    @classmethod
    def _trigger_type_expression(cls) -> ColumnElement[str]:
        return case(
            (cls.alert_provider.isnot(None), literal_column("'observability_alert'")),
            else_=cls.stored_trigger_type,
        )

    # FAR-1141 / ADR-042: the run-level execution origin — ONE of
    # EXECUTION_ORIGIN_VALUES, or NULL for "executed by Modulo / recorded
    # before this shipped". Stamped once by ``crud.run.create_run`` from the
    # run's frozen snapshot graph (never the live pipeline) and never
    # rewritten afterwards, so it survives re-claims and re-dispatches the
    # same way ``node_deadline_watchdog_fired_count`` does (neither the atomic
    # claim SQL nor the fenced pending-reset names this column).
    # Nullable + no server default (migration 0288): additive, no table
    # rewrite, existing rows untouched. API-projected on the runs list item
    # and the run detail response — it is the claim-ready surface ADR-042
    # requires to distinguish the two origins.
    execution_origin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(StorageStatusType(30), nullable=False, server_default="pending")
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("runs.id", ondelete=ONDELETE_SET_NULL), nullable=True, index=True)
    # FAR-153 / §15.1 — run-group identity. ``run_group_id`` is the ROOT run
    # id of the retry/resume group this attempt belongs to (indexed: group
    # queries read WHERE run_group_id = :root). NULL for roots, for signal /
    # correction / work-item children (their rollup behaviour is unchanged),
    # and for legacy rows until the FAR-147 backfill classifies them — never
    # backfilled here (additive column, no table rewrite; 0288 precedent).
    # No FK: the root row may itself be purged by retention while a younger
    # attempt survives, and a dangling group id is the intended read
    # (grouping is by value, not by join). ``run_group_kind`` names WHY this
    # row joined the group — one of RUN_GROUP_KIND_VALUES or NULL — and is
    # what the two partial unique indexes in ``__table_args__`` key on.
    run_group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, index=True)
    run_group_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    run_number: Mapped[int] = mapped_column(Integer, nullable=False)
    # FAR-3739: capacity-queue priority snapshot (0..9, lower runs sooner;
    # 5 = Normal default). Resolved once inside create_run (child inherits its
    # parent run; otherwise copies the pipeline row's value) and never
    # rewritten afterwards, so later pipeline edits do not reorder queued
    # runs and a HITL resume keeps the stored value. CHECK
    # ck_runs_queue_priority; migration 0412.
    queue_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), index=True)
    # ADR 070 §4 / Phase 1A - the LEGACY-UNOWNED marker.
    #
    # TRUE marks a run of a CURRENTLY team-owned pipeline whose team owner could
    # not be resolved from the pipeline's ownership history (the audit-event chain
    # is missing, broken, or says the pipeline had no team at ``created_at``).
    # Such a run keeps ``owner_team_id IS NULL`` and is legacy: it is
    # admin-only after the Phase 1B policy flip, never "org-visible".
    #
    # NULL = not legacy. It covers every other run: one whose owner is stamped
    # (``owner_team_id IS NOT NULL``) and one whose pipeline is org-level today
    # (``owner_team_id IS NULL`` AND the pipeline is unowned - a genuinely
    # org-level run, distinguishable from this marker by the pipeline's own
    # owner). The Phase 1B data precondition therefore reads:
    # zero rows where ``owner_team_id IS NULL`` AND the pipeline is team-owned
    # AND ``owner_unresolved IS NOT TRUE`` - enforced by
    # ``tests/integration/db/test_runs_family_owner_team.py``.
    #
    # Nullable (no server default) by design: additive column, no table rewrite
    # of the largest table, and the tri-state (NULL / TRUE) is the whole
    # vocabulary - FALSE would add a second spelling of NULL with no reader.
    # Migration 0365 sets it; no application write path sets or clears it, so it
    # cannot be stamped by accident.
    owner_unresolved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # account_id (FAR-1443): deliberately NOT indexed — no query filters this
    # column (it is written at create and read for display only; the sole
    # WHERE against it is by primary key), so migration 0283 drops
    # ix_runs_account_id. Re-add index=True only together with a query that
    # actually predicates on it.
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete=ONDELETE_SET_NULL))
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # FAR-410 / FAR-402 P5: the logical idempotency identity of the operator
    # re-run, derived deterministically (``<pipeline_id>:<run_number>`` +
    # node + index). An UNKNOWN run re-run by an operator reuses the SAME
    # persisted key so a write that may have reached the upstream is not
    # re-applied as a fresh operation. NULL for pre-P5 runs / runs never
    # re-run; set at create_run when the pipeline carries idempotency config.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # FAR-1233 cancellation transparency: WHY and WHO. ``cancel_reason`` is one
    # of CANCEL_REASON_VALUES (DB backstop ``ck_runs_cancel_reason``, migration
    # 0260, vocabulary text maintained by 0275); NULL for every run cancelled
    # before 0260 — the API serves NULL
    # as-is and the UI renders a neutral "reason not recorded" fallback.
    # ``cancelled_by`` is the acting account id (text) or CANCELLED_BY_SYSTEM.
    # Nullable and additive: existing rows and existing API consumers are
    # unaffected.
    cancel_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Execution heartbeats + dispatch tracking (migration 0027). Used by the
    # shared claim logic and dispatcher_reconcile (SAQ, PR B-2).
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Count of REAL node-execution attempts (post capacity-check, pre-stream in
    # PipelineExecutor.execute). Bounds the NodeCancelledError retry budget —
    # distinct from claim_count, which increments on EVERY SAQ claim including
    # non-executing ones (capacity-deferral demotions, pre-node setup failures)
    # that would otherwise exhaust the retry budget (postmortem FAR-121).
    node_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # FAR-2076: dedicated durable count of EXECUTION ATTEMPTS of the graph —
    # the single source the unified retry budget spends against. Incremented
    # exactly once per admitted ``execute_run`` attempt, in the admission
    # transaction (``PipelineExecutor._claim_under_capacity``), NEVER by the SAQ
    # claim UPDATE and NEVER for a ``resume_run`` claim or a capacity-demoted
    # claim: ``claim_count`` increments on all three, which is why deriving the
    # budget from ``max(node_attempt_count, claim_count - 1)`` terminal-failed
    # healthy runs with budget to spare. A pre-node death (checkpointer setup,
    # graph compile, connector-hub init) DOES count — the attempt was made.
    #
    # Distinct from ``node_attempt_count`` (per-NODE attempts, so a pre-node
    # death has no node to record) and from ``claim_count`` (every SAQ claim).
    # Migration 0327 backfilled it from ``node_attempt_count`` (non-terminal
    # rows only) as a deliberate LOWER bound: under-counting grants a retry,
    # over-counting kills a healthy run.
    execution_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # FAR-1463: absolute node-deadline watchdog (FAR-369) FIRINGS — the durable
    # fingerprint that makes a watchdog firing observable in analytics WITHOUT
    # log access. Incremented on EVERY firing by
    # ``pipeline_execution._fail_overdue_node`` BEFORE the shared retry consult,
    # so BOTH outcomes are counted: the re-dispatch (which otherwise leaves ZERO
    # analytics fingerprints, because the fenced pending-reset nulls
    # ``error_code`` — FAR-1423) and the terminal fail (which also carries
    # ``error_code='node_deadline_exceeded'``). Copied onto ``run_daily_facts``
    # at finalize so the analytics read path never joins ``runs`` (ADR 020) and
    # the marker outlives the 90-day run purge.
    #
    # SURVIVES A RE-DISPATCH: neither ``_CLAIM_UPDATE_SQL`` (sets status /
    # heartbeat_at / claim_count / dispatch_phase / claim_token) nor the fenced
    # pending-reset (sets status='pending', error_code=NULL, error_detail=NULL)
    # names this column, so the count is intact on the next claim — unlike
    # ``dispatch_phase``, which every re-claim deliberately resets to 'claimed'.
    #
    # Distinctness: a node-deadline kill structurally requires an IN-FLIGHT
    # node, so ``>= 1`` proves a node was dispatched and blew its deadline (a
    # run that never dispatched a node always reads 0), while a genuine
    # terminal failure with no firing also reads 0 (``error_code`` separates
    # those two).
    #
    # INTERNAL ONLY: NOT API-projected (absent from ``RunResponse`` /
    # ``_build_list_item`` / the MCP run payloads) — the analytics surface
    # (facts export + ``query_analytics`` buckets) is the read path. NOT NULL
    # DEFAULT 0: rows that predate this migration never recorded a firing.
    node_deadline_watchdog_fired_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    total_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    # Cost breakdown — list of component snapshots (amounts as strings).
    # NULL for pre-migration runs. Migration 0066.
    cost_breakdown: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB_COL)
    # Ledger guards (migration 0066) — terminal-only spend recording (PR A2).
    ledger_written: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    ledger_refused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    node_token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    error_detail: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(255))
    # FAR-153 / §15.1: the GLOBAL unique constraint this column used to carry
    # (migration 0110's ``runs_langgraph_thread_id_key``) is replaced by the
    # two partial unique indexes in ``__table_args__`` — a resume child
    # INTENTIONALLY shares its parent's thread to continue the checkpoint,
    # while every other row keeps global thread uniqueness.
    langgraph_thread_id: Mapped[str] = mapped_column(String(512), nullable=False)
    # DB jsonb — 0110 created it ``json``; 0129 promoted it. JSONB_COL keeps the
    # ORM declaration honest (a bare JSON over a jsonb column binds ``col = {}``
    # as ``$1::JSON`` and Postgres raises 'operator does not exist: jsonb = json').
    input_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    rate_limit_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    # SAQ dispatch tracking (PR B, migration 0031) — dispatcher reflects where
    # the job actually went: 'saq' iff enqueued to SAQ; NULL iff legacy (pre-PR C).
    # NOT indexed (FAR-1443): no query leads with dispatcher — it only ever
    # appears bundled with selective status/heartbeat predicates — and the
    # near-binary column distribution makes it a planner-unfriendly key, so
    # migration 0283 drops ix_runs_dispatcher.
    dispatcher: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # SAQ job id — deterministic saq:job:{queue}:run:{id}. SAQ retries reuse it.
    saq_job_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # DISTINCT per-claim value (NOT saq_job_id — SAQ retries reuse saq_job_id so a
    # token identical to it could never be superseded). F3a claim-token fence.
    # NOT NULL since migration 0074 (NULLs backfilled to gen_random_uuid()::text;
    # server_default keeps old-app INSERTs legal during bluegreen cutover).
    claim_token: Mapped[str] = mapped_column(String(128), nullable=False, server_default=_GenRandomUuid())
    # Enqueue-failure audit timestamp (migration 0074) — set when a SAQ
    # dispatch enqueue fails so dispatcher_reconcile can fail the run.
    enqueue_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # FAR-3135 (migration 0381): the deploy drain DEFERRED this run's admission.
    # A fire-originated run (cron/polling/ongoing/webhook/agent_signal/
    # slack_app_mention) whose snapshot graph dispatches a sandbox agent is
    # PERSISTED in ``pending`` with this marker instead of being refused, so a
    # one-shot fire with nobody present to retry it is not lost during a
    # rollout. The run has executed no node (it was never dispatched), so
    # re-dispatching it cannot repeat an external side effect. ``dispatch_run``
    # holds it while the drain is active and clears this marker (dispatching it)
    # once the drain releases; the ``dispatcher_reconcile`` capacity-deferred
    # leg is its re-dispatch route. Deliberately a DEDICATED timestamp, never a
    # sentinel in ``error_code``/``error_detail``: those are observation
    # surfaces (analytics taxonomy / API), and a healthy queued run must not
    # read as a failure. Excluded from the stale-run ``never_dispatched`` arm
    # like the capacity markers, because a long drain is not a lost dispatch.
    admission_deferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # FAR-1728 (migration 0307): the guardrail-override resume self-heal's
    # DEDICATED discriminator — a BOOLEAN column, never a sentinel string in
    # the observation column ``error_detail`` (which is exposed on REST/MCP
    # responses; a healthy overridden run must not carry a control-flow marker
    # on the wire). SINGLE WRITER: only ``recovery.guardrail_override``'s flip
    # sets it, and only for a node-started (``first_node_dispatched``)
    # check-blocked run — in the same atomic optimistic UPDATE that flips the
    # status. SINGLE CLEARER: the resume claim
    # (``pipeline_execution._RESUME_CLAIM_UPDATE_SQL`` / ``..._WITH_TOKEN``)
    # clears it in the same statement that stamps
    # ``dispatch_phase='claimed'``, so a successful claim takes the row out of
    # the self-heal class and clears the flag in one write. The zero-node
    # override flip (``pending`` — nothing to resume, re-dispatched
    # ``execute_run``) never sets it. INTERNAL ONLY: not API-projected.
    # NOT NULL DEFAULT false (server_default in the migration): pre-existing
    # rows read false, no backfill. Inert on a terminal row left behind by the
    # age gate (the flag is only consulted together with the
    # ``running`` + ``first_node_dispatched`` + stale-heartbeat shape) — the
    # claim-clear covers the healthy path; a wedged row's lingering flag is
    # never read and never surfaces.
    guardrail_override_resume_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    # Sandbox dispatch lifecycle state (migration 0074) — the persistent handle
    # dispatch.py reads to resume/retry a sandbox_agent node after a crash.
    # D8 (FAR-594) JSON vocabulary (written by ``runner_capacity`` /
    # ``node_runner``; consumers read ONLY ``state``/``attempt_key``):
    #   * dispatch marker  — {"state": "dispatching", "attempt_key": …,
    #     "provider": "runner_docker"|"e2b"|"local", "written_at": ISO-8601}
    #     — the D8 atomic dispatch gate commits it as the slot reservation
    #     (provider/written_at may be absent on tier-less writers, which
    #     attribute to the Docker tier — fail-safe);
    #   * script lease     — {"state": "script_executing", "attempt_key": …,
    #     "provider": …, "written_at": …} — the exactly-once fence; the
    #     reconciliation sweep NEVER clears it;
    #   * HITL tombstone   — {"state": "cleared_at_hitl", "written_at": …} —
    #     written at the interrupt boundary (capacity-neutral: the D8 count is
    #     running-only AND excludes this state; visible to the rollback
    #     detector).
    # Pre-D8 values (bare "dispatching" literals, JSON without
    # provider/written_at) count as Docker-tier and age out via the sweep.
    sandbox_dispatch_state: Mapped[str | None] = mapped_column(Text)
    # E2B sandbox id surfaced for observability (migration 0074).
    sandbox_id: Mapped[str | None] = mapped_column(Text)
    # FAR-1088 dispatch-phase instrumentation (migration 0273) — INTERNAL ONLY:
    # NOT API-projected (absent from RunResponse / _build_list_item / MCP
    # payloads). Records which phase of the dispatch pipeline the run last
    # entered, for diagnosing claimed-but-nodeless runs.
    #   * ``dispatch_phase`` — the phase label ('claimed', later
    #     loading_setup/setup_complete/streaming/...); NULL for runs claimed
    #     before this shipped.
    #   * ``dispatch_phase_entered_at`` — when that phase was entered.
    # The floor write is the claim itself: ``pipeline_execution`` stamps
    # 'claimed' inside the atomic claim UPDATE, so a run that was claimed can
    # never lack a phase even if no node ever ran.
    dispatch_phase: Mapped[str | None] = mapped_column(Text)
    dispatch_phase_entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # FAR-1714: the full durable phase timeline the two columns above can only
    # hold the LAST edge of. Append-only JSONB array of
    # ``{"phase": ..., "entered_at": <ISO-8601 timestamptz>}`` — one entry per
    # durable phase write (``_PHASE_UPDATE_SQL``), PLUS one ``"claimed"``
    # entry appended by each of the four claim statements (execute/resume,
    # plain/token), so:
    #   * every attempt's claim time is recoverable (the scalar floor is
    #     overwritten by the later phases),
    #   * the ``claimed`` entries are the ATTEMPT BOUNDARIES — split the
    #     array on them to decompose claim→first-node per attempt;
    #   * entries are CUMULATIVE across re-claims, never reset — the wedged
    #     prior attempt is exactly what incident forensics need.
    # Entries are non-decreasing in ``entered_at`` (the monotonic guard on
    # ``_PHASE_UPDATE_SQL`` pairs every append with ``entered_at=now()``).
    # INTERNAL ONLY: not API-projected (like ``dispatch_phase`` above).
    # NULL for rows that predate migration 0308.
    dispatch_phase_history: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB_COL,
        nullable=True,
    )
    # FAR-1714 / FAR-1511: how many durable phase writes this run ABANDONED
    # at the 2 s bound (``PHASE_WRITE_TIMEOUT_SECONDS`` — timeout or DB
    # error, ``DispatchPhaseWriter._drain``'s arms). The durable saturation
    # signal: prod showed 10-13 drops/min, previously visible only in
    # ephemeral worker logs. NOT reset by a re-claim (neither
    # ``_CLAIM_UPDATE_SQL`` nor the fenced pending-reset names it — the drops
    # are an observation about the DATABASE, cumulative for the run's whole
    # life, additive-only so no attempt can stomp another's count). NOT
    # claim-token fenced for the same reason. NOT API-projected; aggregate
    # with ``SUM(dispatch_phase_write_drops)`` over runs for the org-level
    # saturation view. NOT NULL DEFAULT 0: rows that predate migration 0308
    # never recorded a drop.
    dispatch_phase_write_drops: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # FAR-583 B1: the legacy blob columns (outputs_json / node_telemetry_json /
    # raw_output_markers) are NO LONGER mapped on the ORM — the per-node store
    # `run_node_outputs` is the single blob surface (crud.run_node_outputs).
    # The columns still EXIST in the database until migration 0194 (B2b), so
    # the EMPTY/MISMATCH fallback readers in crud/run_node_outputs keep
    # reading them via raw parameterised SQL. Do not re-add these mappings:
    # the B1 zero-refs architecture test fails any ORM attribute reference.
    # FAR-152 work_intact (migration 0091) — computed at terminalization by the
    # executor from completed-node artifacts + the full DAG (``evidence.compute_work_intact``)
    # and written via a fenced raw UPDATE (``executor._apply_work_intact``). Mapped on
    # the ORM so the FAR-189 classifier can record it as metadata (the old
    # ``getattr(run, "work_intact", None)`` never observed the column).
    work_intact: Mapped[bool | None] = mapped_column(Boolean)
    # Per-node telemetry (status, wall_clock_time_ms, exit_code, ...) was split
    # out of outputs_json by the Agent Return Contract (FAR-125) into the
    # DROPPED legacy column node_telemetry_json, and now lives in the
    # `run_node_outputs` store (see the mapping note above). FAR-189 run-outcome
    # shape {value, reason, delivered_pr_urls, computed_at, work_intact,
    # declared_success_nodes, pr_url_provenance, delivery_confidence}.
    # delivered_pr_urls are agent-reported by the run's own output and
    # UNVERIFIED against an SCM; pr_url_provenance records how each URL was
    # harvested and delivery_confidence states that plainly (agent_reported,
    # FAR-1336/FAR-1388 — rows written before the FAR-1388 rename carry the
    # deprecated pre-rename spelling, are never backfilled, and readers
    # tolerate both). The eight-key shape is forward-only: rows written before
    # FAR-1336 are six-key and are never backfilled, so readers must treat an
    # absent pr_url_provenance/delivery_confidence key as legacy/unknown, not
    # an error. UNIQUE(run_id) is the runs PK; the record is
    # written atomically with terminalization by the shared fenced terminal
    # write (crud/run) and refreshed (upsert) on re-terminalization. Physical
    # jsonb since 0110; JSONB_COL keeps the ORM declaration honest while
    # preserving SQLite (test-only) parity.
    run_classification: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    # FAR-213 blocked-partial summary (migration 0111) — structured
    # run-termination compensation record written when a run terminalizes
    # ``check_failed``/``check_blocked`` from a guardrail block: executed nodes
    # (in order), per-node publish status (published/compensated/
    # not-compensated), output references (never duplicated raw payloads), and
    # per-attempt compensation outcomes. JSONB in the 0111 migration;
    # JSONB_COL keeps the ORM declaration honest while preserving
    # SQLite (test-only) parity.
    blocked_partial_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    # FAR-223 item 11 guardrail_summary telemetry (migration 0113) — a
    # point-in-time snapshot of the guardrail interception written at
    # create_run when guardrails ran; NULL otherwise. Shape:
    # {bound, evaluated, passed, violated, observed, errored, redacted,
    # skipped, expected_skips, unexpected_skips}. 0129 promoted it to jsonb;
    # JSONB_COL keeps the ORM declaration honest while preserving
    # SQLite (test-only) parity.
    guardrail_summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL)
    # FAR-2054 seam-scoped guardrail coverage (migration 0325) — the exhaustive
    # per-seam list written at create_run: [{seam, state, provenance, reason}]
    # over the known seams (ingestion_edge / node_output_edge / runtime_loop).
    # ``enforced`` is only ever stored with ADR-042 ``attested`` provenance
    # (Modulo acted); ``runtime_loop`` is always ``not_applicable`` because
    # Alpha does not consume a runtime tool-event stream. JSONB in 0325;
    # JSONB_COL keeps the ORM declaration honest while preserving
    # SQLite (test-only) parity. NULL only for runs created before this shipped.
    seam_coverage_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB_COL)
    # FAR-801: workspace-input drift detection flag — written by the audit
    # layer (record_drift) in the SAME transaction as the audit row so
    # terminalization sees the flag before it classifies the run.  NULL =
    # unknown / most-recently-no-inputs (no workspace inputs configured or
    # drift detection never ran).
    workspace_inputs_drift_detected: Mapped[bool | None] = mapped_column(Boolean)
    # Journey / work-item tracking (FAR-142, migration 0083) — additive,
    # nullable, never backfilled.  ``work_item_id`` is the chain anchor written
    # ONCE at create (floor id or adopted from the parent run) and NEVER
    # mutated; ``work_item_refs`` is a JSON array of {kind, ref, source,
    # status?} entries. Physical jsonb (0110, for the partial GIN index);
    # JSONB_COL_NONE_AS_NULL keeps the ORM declaration honest AND preserves the
    # Python-None -> SQL NULL binding this column was declared with. ``is_replay``
    # is set by replay_event; ``variant_group_id`` by run_variant_weighted.
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    work_item_refs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB_COL_NONE_AS_NULL, nullable=True)
    is_replay: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    variant_group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("variant_groups.id", ondelete=ONDELETE_SET_NULL))
    # FAR-332 batch-scoped variant comparison (migration 0118). Every run fired
    # together in one ``run_variant_batch`` shares the same ``batch_id``; the
    # compare route loads runs purely by batch_id (never a live group), so
    # soft-deleting the group does not break comparison.
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    # Frozen snapshot/override capture at fire time (FAR-332 3c) — the single
    # source of truth for "which input each variant ran with". Shape:
    # {variant_id, variant_name, snapshot_id, run_context_overrides, batch_id}.
    # The compare view reads this, never the live snapshot, so later edits to
    # the variant group cannot rewrite history. Physical jsonb since 0129;
    # JSONB_COL_NONE_AS_NULL preserves both the honest declaration and the
    # Python-None -> SQL NULL binding this column was declared with.
    variant_config_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL_NONE_AS_NULL, nullable=True)
    # FAR-902: schema enforcement metadata — populated at finalization from
    # per-node enforcement records.  ``schema_validator_mode`` is the mode
    # the run actually executed under (resolved from enforcement records);
    # ``schema_validation_outcome`` is the run-level aggregate outcome
    # (derived from per-attempt outcomes).  Both NULL for pre-902 runs.
    schema_validator_mode: Mapped[str | None] = mapped_column(String(30))
    schema_validation_outcome: Mapped[str | None] = mapped_column(String(40))
    organisation: Mapped["Organisation"] = relationship()
    pipeline: Mapped["Pipeline"] = relationship()
    snapshot: Mapped["PipelineSnapshot"] = relationship()
    owner_team: Mapped["Team | None"] = relationship()
