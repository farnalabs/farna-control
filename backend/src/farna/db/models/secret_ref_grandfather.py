"""Grandfather stamps for pre-existing org-vault secret reference bindings."""

from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, Index, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import OrgScoped


class SecretRefGrandfather(OrgScoped):
    """One exact stored secret-reference binding recognised by migration 0395."""

    __tablename__ = "secret_ref_grandfathers"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id",
            "surface",
            "resource_id",
            "target",
            "secret_key",
            name="uq_secret_ref_grandfathers_binding",
        ),
        CheckConstraint("surface <> ''", name="ck_secret_ref_grandfathers_surface_not_empty"),
        CheckConstraint("target <> ''", name="ck_secret_ref_grandfathers_target_not_empty"),
        CheckConstraint("secret_key <> ''", name="ck_secret_ref_grandfathers_secret_key_not_empty"),
        Index(
            "ix_secret_ref_grandfathers_org_surface_resource",
            "organisation_id",
            "surface",
            "resource_id",
        ),
    )

    surface: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    target: Mapped[str] = mapped_column(String(512), nullable=False)
    secret_key: Mapped[str] = mapped_column(String(255), nullable=False)
