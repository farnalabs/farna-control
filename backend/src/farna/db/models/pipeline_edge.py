import uuid
from typing import Any

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint, Uuid, event
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import OrgScoped
from farna.db.pipeline_ownership import stamp_owner_from_pipeline


class PipelineEdge(OrgScoped):
    __tablename__ = "pipeline_edges"
    __table_args__ = (
        CheckConstraint(
            "edge_type IN ('normal', 'reject', 'conditional', 'loop')",
            name="ck_pipeline_edges_type",
        ),
        UniqueConstraint(
            "pipeline_id",
            "source_node_id",
            "target_node_id",
            "edge_type",
            name="uq_pipeline_edges_path",
        ),
    )

    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("pipelines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # ADR 070 Phase 1A: the owning team, inherited from ``pipelines.owner_team_id``
    # (migration 0369). An edge is part of the pipeline's live graph, so it follows
    # the pipeline's CURRENT owner - a reassignment moves the graph with the
    # pipeline (unlike a run's owner, which is resolved at ``created_at``).
    # ``ON DELETE RESTRICT`` mirrors ``pipelines.owner_team_id``.
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True)
    # FAR-644: no FK to nodes.id — ``nodes`` is the deprecated composite-template
    # store; edge endpoints are JSON-graph ids (pipelines.graph_nodes_json) that
    # never materialise as ``nodes`` rows (see migration 0170's correction), so
    # an enforced FK would reject every legitimate edge write.
    source_node_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    target_node_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    edge_type: Mapped[str] = mapped_column(String(15), nullable=False, server_default="normal")
    # FAR-416 (FAR-402 F1): port addressing over the flat run_context/artifact
    # dict. Defaults mirror the pre-port flat-state keys so legacy edges route
    # identically. Migration 0141 adds these NOT NULL columns but intentionally
    # DROPs the DB-level default so the constraint is enforced on new rows; a
    # server_default here would make the ORM omit the column from INSERTs (and
    # then hit the NOT NULL violation on rows that don't set a port explicitly,
    # e.g. clone). Use a Python-side default so the value is always emitted on
    # INSERT while still allowing explicit port values to override it.
    source_port: Mapped[str] = mapped_column(String(64), nullable=False, default="out")
    target_port: Mapped[str] = mapped_column(String(64), nullable=False, default="in")
    # MutableDict.as_mutable(JSON): in-place gate-config mutations are tracked
    # as dirty (hitl-gate-removal-guard-plan.md v19 §3 item 7 — defense in
    # depth so a load-then-mutate pattern can never silently bypass a write).
    hitl_review_config: Mapped[dict[str, Any] | None] = mapped_column(MutableDict.as_mutable(JSON))
    condition_expression: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # FAR-402 P5 (§4F): a transition-edge retry block (re-executes the source
    # node) and an ``on_failure_target`` (a compensation node). Mutually
    # exclusive per failure — the GraphValidator emits a typed error if both are
    # set on the same edge. Generic JSON for cross-backend parity.
    retry: Mapped[dict[str, Any] | None] = mapped_column(MutableDict.as_mutable(JSON), nullable=True)
    on_failure_target: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # FAR-3651: loop-edge routing metadata. ``max_iterations`` caps the loop
    # counter (NULL / 0 means unlimited); ``default_target`` is the node id the
    # loop exits to once the cap or condition stops it. Both are nullable
    # because every non-loop edge leaves them unset.
    max_iterations: Mapped[int | None] = mapped_column(Integer, nullable=True)
    default_target: Mapped[str | None] = mapped_column(String(64), nullable=True)


# ADR 070 Phase 1A safety net: any ORM insert that did not stamp
# ``owner_team_id`` inherits the parent pipeline's current owner in the same
# transaction (see ``farna.db.pipeline_ownership``). Registered on the model, not
# in a session factory, so it also covers writers that build their own session.
event.listen(PipelineEdge, "before_insert", stamp_owner_from_pipeline())
