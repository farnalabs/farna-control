"""Test cleanup helper for hard-deleting seeded agents with version history."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def delete_agent_rows(
    conn: AsyncConnection,
    *,
    org_id: uuid.UUID,
    agent_ids: Sequence[uuid.UUID],
) -> None:
    """Delete seeded agent rows together with their RESTRICT/immutable versions."""
    ids = [aid for aid in agent_ids if aid is not None]
    if not ids:
        return
    for agent_id in ids:
        await conn.execute(
            text("UPDATE agents SET current_version_id = NULL WHERE id = :id AND organisation_id = :oid"),
            {"id": str(agent_id), "oid": str(org_id)},
        )
    await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'on', true)"))
    for agent_id in ids:
        await conn.execute(
            text("UPDATE agent_versions SET parent_version_id = NULL WHERE organisation_id = :oid AND parent_version_id IN (SELECT id FROM agent_versions WHERE organisation_id = :oid AND agent_id = :aid)"),
            {"oid": str(org_id), "aid": str(agent_id)},
        )
        await conn.execute(
            text("UPDATE agent_versions SET parent_version_id = NULL WHERE organisation_id = :oid AND agent_id = :aid"),
            {"oid": str(org_id), "aid": str(agent_id)},
        )
    for agent_id in ids:
        await conn.execute(
            text("DELETE FROM agent_versions WHERE organisation_id = :oid AND agent_id = :aid"),
            {"oid": str(org_id), "aid": str(agent_id)},
        )
    await conn.execute(text("SELECT set_config('app.agent_versions_purge', 'off', true)"))
    for agent_id in ids:
        await conn.execute(
            text("DELETE FROM agents WHERE id = :id AND organisation_id = :oid"),
            {"id": str(agent_id), "oid": str(org_id)},
        )
