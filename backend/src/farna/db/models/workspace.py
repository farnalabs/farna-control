"""Workspace grouping container (ADR 077 §1).

A Workspace is a team-scoped container: ``owner_team_id`` + ``visibility`` with
the same access predicate as pipelines, registered in ``tenant_scope.py`` as a
``team`` table and enforced by the ``rls_team_isolation`` policy. Phase 1
exposes org-visible workspaces only; the team-private shape is modelled now so
Phase 2 is additive.
"""

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from farna.db.models.base import ONDELETE_SET_NULL, OrgScoped, SoftDeleteMixin

if TYPE_CHECKING:
    from farna.db.models.organisation import Organisation


class Workspace(SoftDeleteMixin, OrgScoped):  # SoftDeleteMixin FIRST (house pattern)
    __tablename__ = "workspaces"
    __table_args__ = (
        CheckConstraint("visibility IN ('org', 'team')", name="ck_workspaces_visibility"),
        CheckConstraint(
            "visibility = 'org' OR owner_team_id IS NOT NULL",
            name="ck_workspaces_team_owner",
        ),
        # Case-insensitive uniqueness per organisation among live rows. The
        # partial predicate lets a soft-deleted workspace release its name.
        Index(
            "uq_workspaces_org_name",
            "organisation_id",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("teams.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    visibility: Mapped[str] = mapped_column(String(10), nullable=False, server_default="org")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("accounts.id", ondelete=ONDELETE_SET_NULL),
        nullable=True,
        index=True,
    )

    organisation: Mapped["Organisation"] = relationship()
