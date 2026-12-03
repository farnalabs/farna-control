"""FAR-2939 — a run that finds nothing still produces a coverage record.

Proves the coverage report shape, the duplicate outcome, and that the runtime
persists a coverage row when the upstream run found no findings.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.core.continuous_improvement import runtime
from farna.core.continuous_improvement.coverage import (
    COVERAGE_OUTCOME_DUPLICATE,
    COVERAGE_OUTCOME_FOUND,
    COVERAGE_OUTCOME_NOTHING_FOUND,
    build_coverage_report,
)
from farna.db.models.base import Base
from farna.db.models.continuous_improvement import ContinuousImprovementCoverage

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")


def test_nothing_found_is_a_real_outcome() -> None:
    report = build_coverage_report(checked=("dead code", "duplication"), findings_found=0, emitted=0, suppressed=0)
    assert report.outcome == COVERAGE_OUTCOME_NOTHING_FOUND
    assert report.checked == ("dead code", "duplication")


def test_found_outcome() -> None:
    report = build_coverage_report(checked=("dead code",), findings_found=1, emitted=1, suppressed=0)
    assert report.outcome == COVERAGE_OUTCOME_FOUND


def test_all_suppressed_is_duplicate() -> None:
    report = build_coverage_report(checked=("dead code",), findings_found=1, emitted=0, suppressed=1)
    assert report.outcome == COVERAGE_OUTCOME_DUPLICATE


def test_checked_must_not_be_empty() -> None:
    with pytest.raises(ValueError, match="at least one checked scope"):
        build_coverage_report(checked=(), findings_found=0, emitted=0, suppressed=0)


def test_counts_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        build_coverage_report(checked=("dead code",), findings_found=-1, emitted=0, suppressed=0)


def test_counts_must_add_up() -> None:
    with pytest.raises(ValueError, match="emitted \\+ suppressed"):
        build_coverage_report(checked=("dead code",), findings_found=2, emitted=1, suppressed=0)


def test_checked_is_deduplicated_in_document_order() -> None:
    report = build_coverage_report(checked=("b", "a", "b", "  "), findings_found=0, emitted=0, suppressed=0)
    assert report.checked == ("b", "a")


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ci_coverage.db'}")
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=[ContinuousImprovementCoverage.__table__]))
    try:
        yield created
    finally:
        await created.dispose()


@pytest.mark.asyncio
async def test_a_run_that_finds_nothing_still_writes_a_coverage_row(engine: AsyncEngine) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
        report = await runtime.record_coverage(
            session,
            pipeline_id=_PIPELINE_ID,
            run_id=None,
            upstream_output={"findings_found": 0, "emitted": 0, "suppressed": 0},
            own_output={"checked": ["dead code", "duplication"], "summary": "Checked two scopes, found nothing."},
            now=_NOW,
        )

    assert report.outcome == COVERAGE_OUTCOME_NOTHING_FOUND
    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementCoverage))).scalars().all()
    assert len(rows) == 1
    assert rows[0].checked == ["dead code", "duplication"]
    assert rows[0].outcome == COVERAGE_OUTCOME_NOTHING_FOUND
    assert rows[0].pipeline_id == _PIPELINE_ID
