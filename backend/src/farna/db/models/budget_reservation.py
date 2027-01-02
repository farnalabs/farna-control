import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import Base, OrgScoped

RESERVATION_STATE_ACTIVE = "active"
RESERVATION_STATE_SETTLED = "settled"
RESERVATION_STATE_RELEASED = "released"
RESERVATION_STATES: tuple[str, ...] = (
    RESERVATION_STATE_ACTIVE,
    RESERVATION_STATE_SETTLED,
    RESERVATION_STATE_RELEASED,
)

BUDGET_SCOPE_ORGANISATION = "organisation"
BUDGET_SCOPE_TEAM = "team"
TEAM_SCOPE_PREFIX = "team:"


class RunBudgetReservation(OrgScoped):
    __tablename__ = "run_budget_reservations"
    __table_args__ = (
        UniqueConstraint("run_id", "scope_key", name="uq_run_budget_reservations_run_scope"),
        CheckConstraint("state IN ('active', 'settled', 'released')", name="ck_run_budget_reservations_state"),
        CheckConstraint("estimated_usd >= 0", name="ck_run_budget_reservations_estimated_usd"),
        CheckConstraint("settled_usd IS NULL OR settled_usd >= 0", name="ck_run_budget_reservations_settled_usd"),
        Index("ix_run_budget_reservations_org_day_state", "organisation_id", "run_date", "state"),
        Index(
            "ix_run_budget_reservations_terminal_prune",
            text("COALESCE(settled_at, created_at)"),
            postgresql_where=text("state IN ('settled', 'released')"),
            sqlite_where=text("state IN ('settled', 'released')"),
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(80), nullable=False)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    estimated_usd: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default=RESERVATION_STATE_ACTIVE, server_default=RESERVATION_STATE_ACTIVE)
    settled_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DailyBudgetReservation(Base):
    __tablename__ = "daily_budget_reservations"
    __table_args__ = (CheckConstraint("reserved_usd >= 0", name="ck_daily_budget_reservations_reserved_usd"),)

    organisation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("organisations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    scope_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved_usd: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, default=Decimal(0), server_default="0")
