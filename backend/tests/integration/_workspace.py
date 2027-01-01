"""Test helpers for the FAR-3678/FAR-3808 workspace requirement on definition creation."""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from farna.db.crud.workspace import ensure_default_workspace


async def default_workspace_id(db_engine: AsyncEngine, org_id: uuid.UUID) -> uuid.UUID:
    """Return (creating if absent) the org's Default workspace id.

    Uses the test-only ``test_default_workspace`` SQL helper installed by the
    integration conftest; the database superuser/test role can resolve it
    without an RLS request context.
    """
    async with db_engine.begin() as conn:
        return (await conn.execute(text("SELECT test_default_workspace(:oid)"), {"oid": str(org_id)})).scalar_one()


async def ensure_workspace_id(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Return (creating if absent) the org's Default workspace id for a CRUD create."""
    workspace = await ensure_default_workspace(session, org_id=org_id, created_by=account_id)
    return workspace.id
