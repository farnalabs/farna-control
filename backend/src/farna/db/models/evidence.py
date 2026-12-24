"""Generic Evidence table — append-only fact store (FAR-966 chunk 7, §3.1).

Stores key/value evidence facts scoped to a subject (composite
``{subject_type, subject_id}``) within an organisation.  Rows are
append-only: no UPDATE or DELETE operations are exposed.

The ``value`` column is JSONB and carries boolean, number, or null
(indeterminate) values.  ``producer_type`` is constrained by a CHECK
to the five-value vocabulary (``check``, ``policy_gate``, ``run``,
``system_state``, ``derived``). Under R1 the stored DB vocabulary stays
legacy (``eval``, ``eval_`` key prefix, subject ``eval``) while the model
surfaces the logical Check vocabulary via vocab_compat.

RLS org-isolation is enforced by migration 0263_evidence_layer.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, Base, TimestampMixin
from farna.vocab_compat import (
    StorageEvidenceKeyType,
    StorageEvidenceProducerType,
    StorageEvidenceSubjectType,
)

# Authoritative logical producer-type vocabulary. The R1 stored CHECK
# constraint stays on the legacy ``eval`` spelling and vocab_compat translates
# at the ORM boundary.
PRODUCER_TYPES: frozenset[str] = frozenset({"check", "policy_gate", "run", "system_state", "derived"})


class Evidence(Base, TimestampMixin):
    """Append-only evidence fact store (§3.1).

    The ORM exposes no ``update()`` or ``delete()`` methods; the table
    is append-only by convention and enforced at the application layer.
    """

    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(
            # R1 expand-only storage vocabulary (legacy ``eval``); the ORM
            # TypeDecorator binds/surfaces the logical ``check`` token.
            "producer_type IN ('eval','policy_gate','run','system_state','derived')",
            name="ck_evidence_producer_type",
        ),
        UniqueConstraint(
            "organisation_id",
            "subject_type",
            "subject_id",
            "key",
            "created_at",
            "id",
            name="uq_evidence_distinct_on",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("organisations.id", ondelete="CASCADE"),
        nullable=False,
    )

    key: Mapped[str] = mapped_column(StorageEvidenceKeyType(), nullable=False)
    subject_type: Mapped[str] = mapped_column(StorageEvidenceSubjectType(), nullable=False)
    subject_id: Mapped[str] = mapped_column(Text(), nullable=False)
    # ADR 070 Phase 1A: the owning team of a RUN-subject fact, stamped at write
    # time by the producer that knows the run (``append_evidence(owner_team_id=
    # ...)``) from ``runs`` - never the live pipeline (see ``db/run_ownership.py``).
    # Deliberately NULL for every non-run subject (``trigger_event``, ...): those
    # facts have no run to inherit from, so they are not team-owned and must never
    # be given a fabricated team. ON DELETE RESTRICT mirrors ``runs.owner_team_id``.
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), index=True)
    value: Mapped[Any] = mapped_column(JSONB_COL, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    producer_type: Mapped[str] = mapped_column(StorageEvidenceProducerType(), nullable=False)
    producer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
