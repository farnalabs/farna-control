"""Per-account failed-login lockout state."""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import Base, TimestampMixin


class LoginLockout(Base, TimestampMixin):
    __tablename__ = "login_lockouts"

    #: SHA-256 hex of the trimmed, lower-cased email address.
    email_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: Attempts recorded in the current fixed window.
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Lockouts triggered; drives the escalating cool-down.
    strike_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Start of the current failure window.
    window_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: End of the most recent cool-down; a past value means it has expired.
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Instant of the most recent attempt (retention/pruning key).
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
