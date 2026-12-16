"""Shared real Postgres stack for the docker-marked e2e suites.

This module is NOT a test module (pytest does not collect it): it is the single
owner of the Postgres side every docker-marked e2e suite has to stand up, so the
``testcontainers`` rig plus the deployment-role + Alembic bootstrap exists in ONE
place instead of a per-suite copy that silently drifts.

It was extracted from ``test_runners_strip_e2e.py`` and
``test_two_runners_capacity_e2e.py`` (FAR-3278). The two copies had already
drifted - the strip suite pre-creates the ``alembic_version`` table before the
roles exist and additionally seeds its own RLS app role (``modulo_runners_e2e_app``)
with its grants, which the capacity harness never needed. The shared half
(``asyncpg_url`` + the three deployment roles + ``alembic upgrade heads`` + the
LangGraph checkpoint DDL) lives here; each suite keeps only its own extras.

The migration chain references the deployment's role names, so those roles must
exist before ``alembic upgrade`` runs; that is why the bootstrap and the upgrade
are one call (both suites have to do them in that order).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import patch


def asyncpg_url(raw_url: str) -> str:
    """Coerce a ``testcontainers`` connection URL into an ``asyncpg`` URL."""
    return str(raw_url).replace("postgresql://", "postgresql+asyncpg://", 1).replace("psycopg2", "asyncpg")


async def bootstrap_roles(db_url: str, *, precreate_alembic_version: bool = False) -> None:
    """Create the deployment role names the migration chain references.

    ``precreate_alembic_version`` preserves the strip suite's historical
    behaviour of creating the version table before the roles exist (harmless and
    idempotent; the capacity harness never did it and does not need it).
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            if precreate_alembic_version:
                await conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
            await conn.execute(text('DROP ROLE IF EXISTS "farna_control_migrate"'))
            await conn.execute(text('DROP ROLE IF EXISTS "farna_control_breakglass"'))
            await conn.execute(text('DROP ROLE IF EXISTS "farna_control_app"'))
            await conn.execute(text("CREATE ROLE farna_control_migrate NOSUPERUSER NOLOGIN BYPASSRLS"))
            await conn.execute(text("CREATE ROLE farna_control_breakglass LOGIN BYPASSRLS PASSWORD 'bgpass'"))
            await conn.execute(text("CREATE ROLE farna_control_app NOSUPERUSER NOBYPASSRLS LOGIN PASSWORD 'apppass'"))
            await conn.commit()
    finally:
        await engine.dispose()


def run_migrations(db_url: str, *, backend_root: Path) -> None:
    """Walk the Alembic chain to head (blocking; call off the event loop)."""
    from alembic import command
    from alembic.config import Config

    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", db_url)
    config.set_main_option("script_location", str(backend_root / "src" / "farna" / "db" / "migrations"))
    config.config_file_name = None
    with patch.dict(os.environ, {"DATABASE_ADMIN_URL": db_url, "DATABASE_URL": db_url}):
        command.upgrade(config, "heads")


async def migrate_database(db_url: str, *, backend_root: Path, precreate_alembic_version: bool = False) -> None:
    """Create the deployment roles, then walk the Alembic chain to head.

    The single entry point both docker e2e suites call; the blocking
    ``command.upgrade`` runs in a worker thread so it never nests an event loop
    under the async caller.
    """
    await bootstrap_roles(db_url, precreate_alembic_version=precreate_alembic_version)
    await asyncio.to_thread(run_migrations, db_url, backend_root=backend_root)


async def create_checkpoint_tables(db_url: str) -> None:
    """Create the LangGraph checkpoint tables (outside the Alembic chain).

    ``ModuloPostgresSaver`` owns these tables (they are not part of the Alembic
    migration chain), so a suite that executes real runs has to create them.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from farna.core.pipeline_engine.modulo_saver import ModuloPostgresSaver

    engine = create_async_engine(db_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            for ddl in ModuloPostgresSaver.MIGRATIONS:
                await conn.execute(text(ddl))
            await conn.commit()
    finally:
        await engine.dispose()
