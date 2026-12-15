"""The database's release identity, stamped by the migration owner.

A dedicated single-row record of the release that produced the schema (ADR 072
Open 2). The migration owner upserts it after a successful upgrade, and the
upgrade preflight reads it with plain SQL before ORM models load, so the release
distance between the database and an image can be computed without guessing a
release from a revision.

Why a dedicated table rather than a ``system_config`` key: it is schema
metadata, not configuration, and it must be a stable single row the migration
step owns. It carries no ``organisation_id`` and no RLS - it is instance-wide
schema provenance, never tenant data.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, SmallInteger, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import Base

#: The one permitted row id; the CHECK constraint enforces the singleton.
SCHEMA_RELEASE_ROW_ID: int = 1


class SchemaRelease(Base):
    """The release that produced this database's schema."""

    __tablename__ = "schema_release"

    id: Mapped[int] = mapped_column(
        SmallInteger,
        primary_key=True,
        default=SCHEMA_RELEASE_ROW_ID,
        server_default=text("1"),
    )
    release: Mapped[str] = mapped_column(String(32), nullable=False)
    stamped_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.current_timestamp(),
        nullable=False,
    )

    __table_args__ = (CheckConstraint("id = 1", name="ck_schema_release_singleton"),)
