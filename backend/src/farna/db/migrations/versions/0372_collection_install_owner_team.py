"""FAR-2883 - record the owning team on a collection install.

An install created from a team-visible collection was previously ambiguous: the
provenance row carried no team, so a reader could not tell an org-scoped install
from a team-owned one and no read could enforce the boundary. This adds a
nullable ``owner_team_id`` (FK -> ``teams``, ``ON DELETE RESTRICT``, indexed) to
``collection_install``.

Semantics
---------
The value is stamped at INSTALL time, not derived from the collection on read,
so a historical install keeps the team it belonged to even after the source
collection is re-scoped. ``NULL`` is the explicit org-scoped marker: such an
install is visible to every credential, and a non-NULL owner is only readable by
that team (enforced by the library read routes, ``api.routes.library``).

Existing rows keep ``NULL`` - they predate team ownership and are therefore
org-scoped, which is the correct, non-restrictive default for historical
provenance. There is no backfill: the source collection's CURRENT owner is not
necessarily the owner an old install had when it was created.

Cost / safety
-------------
Nullable with no server default, so ``ADD COLUMN`` is metadata-only on Postgres -
no table rewrite. The index and FK are ordinary transactional DDL.

Downgrade
---------
Drops the column, its index and its FK, restoring the exact pre-0372 shape.
**DATA LOSS** for any owner stamped after this migration.

Revision ID: 0372_collection_install_owner_team
Revises: 0371_hitl_claims_revision
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0372_collection_install_owner_team"
down_revision: str | None = "0371_hitl_claims_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("collection_install", sa.Column("owner_team_id", sa.Uuid(), nullable=True))
    op.create_index(
        "ix_collection_install_owner_team_id",
        "collection_install",
        ["owner_team_id"],
    )
    op.create_foreign_key(
        "fk_collection_install_owner_team_id",
        "collection_install",
        "teams",
        ["owner_team_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_collection_install_owner_team_id",
        "collection_install",
        type_="foreignkey",
    )
    op.drop_index("ix_collection_install_owner_team_id", table_name="collection_install")
    op.drop_column("collection_install", "owner_team_id")
