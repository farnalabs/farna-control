import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Numeric, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped, SoftDeleteMixin


class Team(SoftDeleteMixin, OrgScoped):  # SoftDeleteMixin FIRST (house pattern)
    __tablename__ = "teams"
    __table_args__ = (
        Index(
            "uq_teams_organisation_name",
            "organisation_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # SCIM Group externalId: unique within the organisation where present,
        # ignoring soft-deleted teams so an IdP can recreate a deleted group.
        Index(
            "uq_teams_organisation_scim_external_id",
            "organisation_id",
            "scim_external_id",
            unique=True,
            postgresql_where=text("scim_external_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("scim_external_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000))
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True)
    notification_endpoints: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    daily_spend_limit: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    # SCIM has written this team (see farna.core.scim_managed).
    scim_managed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False, server_default=text("false"))
    scim_external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
