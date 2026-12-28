"""FAR-2861: the regression query must execute on Postgres with no pipeline filter.

``GET /api/v1/admin/checks/regressions`` without ``?pipeline_id=`` used to bind
``pipeline_id=None`` into a raw ``(:pipeline_id IS NULL OR r.pipeline_id =
:pipeline_id)`` predicate. asyncpg cannot infer that parameter's type
(``AmbiguousParameterError``, SQLSTATE 42P18), SQLAlchemy maps it to
``ProgrammingError``, and the route answered 501 after a long prepare/retry —
the authenticated fuzz's 15s timeout on that endpoint, and the stalled worker
that timed out concurrent admin GETs.

A mocked session cannot expose this: the failure happens in the asyncpg
statement PREPARE, below the SQLAlchemy call the unit tests inspect. This test
runs the real query against the migrated Postgres fixture, which is the smallest
surface that actually exercises the dialect.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine.regression import detect_regressions

pytestmark = pytest.mark.integration


async def test_detect_regressions_without_pipeline_filter_executes(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
) -> None:
    """No pipeline filter: the query must execute and return an empty alert list."""
    alerts = await detect_regressions(rls_session, test_org, days=7)

    assert alerts == []


async def test_detect_regressions_with_pipeline_filter_executes(
    rls_session: AsyncSession,
    test_org: uuid.UUID,
) -> None:
    """A supplied pipeline filter must also execute (the scoped query arm)."""
    alerts = await detect_regressions(rls_session, test_org, days=7, pipeline_id=uuid.uuid4())

    assert alerts == []
