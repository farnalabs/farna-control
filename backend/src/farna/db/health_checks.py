"""Boot health predicates (FAR-671) — pure, no ``modulo`` app imports.

Promoted from the private ``farna.api.main._db_is_at_migration_head`` so the
native launcher (ADR 031) can reuse the exact migration-head fast-path check.
The predicate is dependency-light: alembic and SQLAlchemy are imported lazily
inside the function; nothing at module import time. The engine is passed in
by the caller (duck-typed ``connect()``), keeping this module free of
engine-factory imports.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)


def resolve_alembic_ini() -> Path:
    """Locate backend/alembic.ini relative to this module (cwd-independent).

    Same robustness contract as the historical ``farna.api.main
    ._resolve_alembic_ini`` — but anchored at this module's own file so the
    native launcher and the API process resolve the same config.
    """
    candidate = Path(__file__).resolve().parents[3] / "alembic.ini"
    if candidate.exists():
        return candidate
    return Path("alembic.ini")


def resolve_migration_script_location(alembic_ini: Path) -> Path:
    """Return the absolute migration tree associated with an Alembic config.

    The installed macOS launcher may start from its data directory rather than
    the bundle. Deriving this path from the config's actual backend root keeps
    source and relocated bundles working without changing the process cwd.
    """
    migration_path = alembic_ini.resolve().parent / "src" / "farna" / "db" / "migrations"
    if not migration_path.is_dir():
        raise FileNotFoundError(f"Alembic migration tree does not exist: {migration_path}")
    return migration_path


def build_alembic_config(alembic_ini: Path | None = None) -> Any:
    """Build an Alembic ``Config`` whose ``script_location`` is absolute.

    ``alembic.ini`` records ``script_location`` as a path relative to the
    process working directory, so constructing ``Config`` straight from it
    only works when the caller happens to run from ``backend/``. A native
    install runs the CLI from wherever the operator is, which made the
    canary's ``backup`` record ``Schema versions: unknown`` after
    ``Path doesn't exist: src/farna/db/migrations`` (FAR-2986). Pinning the
    resolved directory here keeps every caller - the boot fast-path used by
    ``doctor`` and ``farna-control backup``/``restore`` - independent of the
    working directory, and reuses the same module-relative ini lookup the
    rest of the boot guards use.
    """
    from alembic.config import Config

    ini_path = alembic_ini if alembic_ini is not None else resolve_alembic_ini()
    config = Config(str(ini_path))
    config.set_main_option("script_location", str(resolve_migration_script_location(ini_path)))
    return config


def _read_alembic_head(ini_path: Path) -> str | None:
    """Parse the migration tree and return its single head, or None on failure.

    Runs in a worker thread (``asyncio.to_thread``) so the synchronous Alembic
    script-directory parse never blocks the API event loop.
    """
    from alembic.script import ScriptDirectory

    try:
        return ScriptDirectory.from_config(build_alembic_config(ini_path)).get_current_head()
    except Exception:
        return None


async def db_is_at_migration_head(engine: Any, alembic_ini: Path | None = None) -> bool:
    """Return True when the DB's ``alembic_version`` already equals the head.

    Boot fast-path: multiple machines boot simultaneously on a fresh deploy and
    every process group runs migrations serialised by the advisory lock —
    machines that did not win the lock waited for the full poll budget before
    FATALing, even when the schema was already up to date. When the DB is
    already at head there is no work to do, so the advisory lock acquisition and
    the alembic run are pure contention and are skipped entirely.

    Fail-safe: any failure (missing table, multiple heads, connection error)
    returns False so the caller proceeds through the normal retry/lock path.
    """
    from sqlalchemy import text

    ini_path = alembic_ini if alembic_ini is not None else resolve_alembic_ini()
    head = await asyncio.to_thread(_read_alembic_head, ini_path)
    if not head:
        return False
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT version_num FROM alembic_version"))
            versions = {row[0] for row in result.fetchall()}
    except Exception:
        return False
    return versions == {head}
