"""Shared test helper: bind a run snapshot to a runnable local installation profile.

``create_run`` rejects any run whose frozen snapshot has no eligible required
execution-environment binding (ARCH-04), so SQLite-backed tests that exercise
run creation seed a bound ``local`` profile (the always-registered runtime
provider) and point the snapshot at it.
"""

from __future__ import annotations

import uuid
from typing import Any

from farna.db.models.environment_profile import EnvironmentProfile


async def seed_bound_local_profile(
    session: Any,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    profile_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Insert a runnable ``local``-provider profile and return its id.

    On PostgreSQL the profile must carry a workspace (the migration CHECK
    ``ck_environment_profiles_workspace_id_required``); when the caller does not
    pass ``workspace_id`` the organisation's Default workspace is resolved. The
    SQLite unit-schema fixtures intentionally create a minimal table set without
    ``workspaces`` and do not carry the migration-only CHECK, so the column is
    left unset there unless the caller passes an id.
    """
    from farna.db.crud.workspace import ensure_default_workspace

    bound_id = profile_id if profile_id is not None else uuid.uuid4()
    if workspace_id is None and session.get_bind().dialect.name == "postgresql":
        workspace = await ensure_default_workspace(session, org_id=org_id)
        workspace_id = workspace.id
    session.add(
        EnvironmentProfile(
            id=bound_id,
            organisation_id=org_id,
            name=f"bound-local-{bound_id.hex[:12]}",
            account_id=account_id if account_id is not None else org_id,
            provider_type="local",
            visibility="org",
            workspace_id=workspace_id,
            capabilities_json=[],
            config_json={},
            secret_refs_json=[],
        )
    )
    await session.flush()
    return bound_id


async def bind_snapshot_to_local_profile(
    session: Any,
    snapshot: Any,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Create a bound local profile and point *snapshot* at it."""
    profile_id = await seed_bound_local_profile(session, org_id=org_id, account_id=account_id)
    snapshot.environment_profile_id = profile_id
    await session.flush()
    return profile_id


async def insert_local_profile(
    conn: Any,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    profile_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Insert a runnable ``local``-provider profile via raw SQL (Postgres tests)."""
    from sqlalchemy import text

    bound_id = profile_id if profile_id is not None else uuid.uuid4()
    await conn.execute(
        text("INSERT INTO environment_profiles (id, organisation_id, name, provider_type, config_json, capabilities_json, secret_refs_json, account_id, workspace_id) VALUES (:id, :oid, :name, 'local', '{}'::json, '[]'::json, '[]'::json, :aid, test_default_workspace(:oid))"),
        {
            "id": str(bound_id),
            "oid": str(org_id),
            "name": f"bound-local-{bound_id.hex[:12]}",
            "aid": str(account_id),
        },
    )
    return bound_id
