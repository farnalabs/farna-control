"""Typed judge backend registry (ADR 066 S3).

Two backing kinds only, enforced at the data layer so the table physically
cannot hold a generative LLM:

* ``decision_model`` — a decision-model vendor (currently Jev) backed by a vault
  credential reference (``secretref://<key>``), never a literal secret value.
* ``model_backend`` — an FK to an existing ``model_backends`` row whose
  credentials are reused, never duplicated. The CHECK constraint forbids any
  vendor/model class on this branch so a model-backed judge can never present
  itself as a calibrated decision model.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, Numeric, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import OrgScoped

_KIND_SQL = "kind IN ('decision_model', 'model_backend')"
_ONE_ACTIVE_DECISION_MODEL_WHERE = "kind = 'decision_model' AND status = 'active'"
# SQLite (the test-only schema via create_all) has no btrim(); trim() has the
# same default-space semantics in both PostgreSQL and SQLite. The migration
# uses btrim() for the production Postgres DDL.
_DECISION_MODEL_SQL = "kind <> 'decision_model' OR (vendor IN ('jev') AND model_class IN ('system_one') AND model_backend_id IS NULL AND credential_secret_key IS NOT NULL AND trim(credential_secret_key) <> '')"
_MODEL_BACKEND_SQL = "kind <> 'model_backend' OR (vendor IS NULL AND model_class IS NULL AND model_backend_id IS NOT NULL AND credential_secret_key IS NULL)"


class TypedJudgeBackend(OrgScoped):
    """One declared judge backing for typed questions."""

    __tablename__ = "typed_judge_backends"
    __table_args__ = (
        UniqueConstraint("organisation_id", "name", name="uq_typed_judge_backends_org_name"),
        ForeignKeyConstraint(
            ["model_backend_id"],
            ["model_backends.id"],
            ondelete="RESTRICT",
            name="fk_typed_judge_backends_model_backend",
        ),
        CheckConstraint(_KIND_SQL, name="ck_typed_judge_backends_kind"),
        CheckConstraint(_DECISION_MODEL_SQL, name="ck_typed_judge_backends_decision_model"),
        CheckConstraint(_MODEL_BACKEND_SQL, name="ck_typed_judge_backends_model_backend"),
        CheckConstraint("status IN ('active', 'inactive')", name="ck_typed_judge_backends_status"),
        CheckConstraint(
            "cost_per_call_usd IS NULL OR cost_per_call_usd >= 0",
            name="ck_typed_judge_backends_cost",
        ),
        # Structural one-active-decision-model invariant: at most one active
        # decision_model row per organisation/vendor/model_class. sqlite_where
        # mirrors postgresql_where so the test-only SQLite schema enforces it
        # too (postgresql_where is ignored on SQLite).
        Index(
            "uq_typed_judge_backends_one_active_decision_model",
            "organisation_id",
            "vendor",
            "model_class",
            unique=True,
            postgresql_where=text(_ONE_ACTIVE_DECISION_MODEL_WHERE),
            sqlite_where=text(_ONE_ACTIVE_DECISION_MODEL_WHERE),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    vendor: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model_class: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model_backend_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    #: Vault reference in canonical ``secretref://<key>`` form — never a value.
    credential_secret_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cost_per_call_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="inactive")
