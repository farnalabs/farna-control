import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, OrgScoped

_ACTIVE_WHERE = "deactivated_at IS NULL"


class OrgMembership(OrgScoped):
    __tablename__ = "org_memberships"
    __table_args__ = (
        UniqueConstraint("account_id", "organisation_id", name="uq_org_memberships_account_org"),
        CheckConstraint("role IN ('admin', 'operator', 'runner', 'viewer')", name="ck_org_memberships_role"),
        # Active-admin lookup for (organisation, role): backs the
        # last-admin guard count (assert_not_last_admin) and the SCIM
        # admin scan, both filtering
        # WHERE organisation_id = ? AND role = 'admin' plus the shared
        # deactivated_at IS NULL liveness scope. The pre-existing
        # single-column organisation_id index cannot serve the role
        # equality; the partial predicate keeps tombstoned rows out.
        Index(
            "ix_org_memberships_org_role_active",
            "organisation_id",
            "role",
            postgresql_where=text(_ACTIVE_WHERE),
            sqlite_where=text(_ACTIVE_WHERE),
        ),
        # SCIM Users are membership-scoped, so the IdP-assigned externalId is
        # stored on the membership and unique within the organisation where
        # present. NULL marks "no externalId"; multiple NULLs are allowed.
        Index(
            "uq_org_memberships_org_scim_external_id",
            "organisation_id",
            "scim_external_id",
            unique=True,
            postgresql_where=text("scim_external_id IS NOT NULL"),
            sqlite_where=text("scim_external_id IS NOT NULL"),
        ),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False, server_default="runner")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.current_timestamp(), nullable=False)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scim_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # SCIM has written this membership (see farna.core.scim_managed).
    scim_managed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False, server_default=text("false"))
    scim_external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # FAR-3227: SCIM User attributes are membership-scoped (a SCIM User resource
    # is the org membership, not the account-global identity). Scalar columns for
    # the single-valued attributes and a JSONB list for the multi-valued emails.
    scim_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_name_given: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_name_middle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_name_family: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_name_formatted: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_emails: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB_COL, nullable=True)
    scim_department: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_division: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_organization: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_employee_number: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_manager_value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scim_unassigned: Mapped[list[str] | None] = mapped_column(JSONB_COL, nullable=True)
