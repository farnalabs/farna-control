"""OAuth 2.0 client credentials for the SCIM surface.

Deliberately separate from ``oauth_clients`` (the MCP authorization-code
clients): a SCIM credential must never be usable on the MCP surface and an MCP
client must never be usable on ``/scim/v2``. Keeping two tables makes that true
by construction rather than by a discriminator column every reader has to
remember.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import FK_ACCOUNTS_ID, ONDELETE_SET_NULL, OrgScoped


class ScimOAuthClient(OrgScoped):
    __tablename__ = "scim_oauth_clients"
    __table_args__ = ({"comment": "OAuth 2.0 client credentials for SCIM provisioning"},)

    client_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    # SHA-256 of a 256-bit random secret. A slow password hash buys nothing
    # against a secret of that entropy and would hand an unauthenticated caller
    # a CPU amplifier on the token endpoint.
    client_secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Bumped on every rotation. Access tokens carry the value they were minted
    # under, so a rotation invalidates them on their next request.
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL), nullable=True, index=True)
    secret_rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_token_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
