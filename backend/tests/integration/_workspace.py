"""Test helpers for the FAR-3678 workspace requirement on pipeline creation."""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def default_workspace_id(db_engine: AsyncEngine, org_id: uuid.UUID) -> uuid.UUID:
    """Return (creating if absent) the org's Default workspace id.

    Uses the test-only ``test_default_workspace`` SQL helper installed by the
    integration conftest; the database superuser/test role can resolve it
    without an RLS request context.
    """
    async with db_engine.begin() as conn:
        return (await conn.execute(text("SELECT test_default_workspace(:oid)"), {"oid": str(org_id)})).scalar_one()
