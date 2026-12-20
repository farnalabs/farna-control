"""Create the SCIM e2e target organisation with a known UUID.

Run inside the backend image by the compose `scim-e2e-seed` service, after the
real bootstrap_role + Alembic chain. The API is then started with
FARNA_CONTROL_SCIM_DEFAULT_ORG_ID pointing at this row.

Test-only helper; never imported by product code.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import asyncpg

_ORG_NAME = "SCIM Front-door E2E Organisation"


def _asyncpg_dsn() -> str:
    raw = os.environ.get("DATABASE_ADMIN_URL") or os.environ.get("DATABASE_URL")
    if not raw:
        raise SystemExit("neither DATABASE_ADMIN_URL nor DATABASE_URL is set")
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg2://", "postgresql://"):
        if raw.startswith(prefix):
            return "postgresql://" + raw[len(prefix) :]
    raise SystemExit(f"unexpected database URL scheme: {raw.split('://', 1)[0]}")


async def _seed_organisation() -> None:
    org_id = uuid.UUID(os.environ["SCIM_E2E_ORG_ID"])
    dsn = _asyncpg_dsn()
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            """
            INSERT INTO organisations (id, name, slug, status, settings_json, otel_config_json)
            VALUES ($1, $2, $3, 'active', '{}'::jsonb, '{}'::jsonb)
            ON CONFLICT (id) DO NOTHING
            """,
            org_id,
            _ORG_NAME,
            f"scim-frontdoor-e2e-{org_id.hex[:8]}",
        )
        present = await connection.fetchval("SELECT count(*) FROM organisations WHERE id = $1", org_id)
        if present != 1:
            raise SystemExit(f"seed organisation {org_id} was not present after insert (count={present})")
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(_seed_organisation())
