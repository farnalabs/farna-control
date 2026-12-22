"""Per-account failed-login lockout state.

One row per normalised-email hash. The row is the durable cool-down for the
per-account dimension of brute-force protection, so a lockout survives a
process or Redis restart in a self-hosted deployment.

The table carries no ``organisation_id``: it is a global pre-auth control keyed
by the email hash, and an unknown email address must be tracked identically to
an existing account so the lockout response is not an account-enumeration
oracle.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import Base, TimestampMixin


class LoginLockout(Base, TimestampMixin):
    __tablename__ = "login_lockouts"

    #: SHA-256 hex of the trimmed, lower-cased email address. The address itself
    #: is never stored here.
    email_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: Failed credential attempts inside the current fixed window.
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Number of lockouts triggered; drives the escalating cool-down.
    strike_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Start of the current failure window (None between lockouts).
    window_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Instant the current cool-down ends; None when the account is not locked.
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Instant of the most recent recorded failure (retention/pruning key).
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
