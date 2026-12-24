"""Version of the runtime-managed LangGraph checkpointer schema DDL.

The checkpointer tables are created by the saver's ``setup()`` outside
Alembic, so this number is the image's checkpointer schema version and is
recorded per statement index in ``checkpoint_migrations.v`` by ``setup()``.
Readiness compares the database's recorded ``MAX(v)`` against it and reports
any skew as ``degraded``, never ``unavailable`` (ADR 072).

It lives here rather than in the checkpointer saver module so the API layer's readiness
module can read it without importing LangGraph (import-linter's API/LangGraph
contract). A unit test pins it equal to ``len(_MIGRATION_SQL) - 1`` — add a
schema-DDL statement and bump this constant together.
"""

from __future__ import annotations

CHECKPOINTER_MIGRATION_VERSION: int = 10
