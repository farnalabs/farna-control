"""Persistence tests for guardrail evasion measurements (FAR-3780).

Exercised against a REAL SQLite database: the CHECK constraints, newest-first
read and org/pipeline scoping are database behaviour, so a mocked session would
prove nothing. Postgres RLS and the migration deployment are CI-only.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.guardrail_evasion import get_latest_evasion_evidence, persist_evasion_measurement
from farna.db.models.guardrail_evasion import GuardrailEvasionMeasurement

_ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER_ORG = uuid.UUID("22222222-2222-2222-2222-222222222222")
_PIPELINE = uuid.UUID("33333333-3333-3333-3333-333333333333")
_OTHER_PIPELINE = uuid.UUID("44444444-4444-4444-4444-444444444444")
_MEASURED_AT = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


@pytest.fixture
async def maker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'guardrail_evasion.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: GuardrailEvasionMeasurement.__table__.create(sync_conn))
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_maker
    finally:
        await engine.dispose()


def _values(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "organisation_id": _ORG,
        "pipeline_id": _PIPELINE,
        "measured_at": _MEASURED_AT,
        "corpus_version": "1",
        "envelope_version": "1",
        "baseline_detected": 3,
        "tested_variants": 12,
        "evaded_variants": 4,
        "evasion_rate": 4 / 12,
        "sample_minimum": 10,
        "sufficient": True,
        "details": [{"guardrail_id": "g-1", "tested_variants": 12, "evaded_variants": 4}],
    }
    values.update(overrides)
    return values


async def _persist(maker: async_sessionmaker[AsyncSession], **overrides: Any) -> uuid.UUID:
    async with maker() as session, session.begin():
        row = await persist_evasion_measurement(session, **_values(**overrides))
        return row.id


async def test_persist_and_read_round_trip(maker: async_sessionmaker[AsyncSession]) -> None:
    row_id = await _persist(maker)

    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE)

    assert evidence is not None
    assert evidence.id == row_id
    assert evidence.organisation_id == _ORG
    assert evidence.pipeline_id == _PIPELINE
    assert evidence.measured_at.replace(tzinfo=UTC) == _MEASURED_AT
    assert evidence.corpus_version == "1"
    assert evidence.envelope_version == "1"
    assert evidence.baseline_detected == 3
    assert evidence.tested_variants == 12
    assert evidence.evaded_variants == 4
    assert evidence.evasion_rate == pytest.approx(4 / 12)
    assert evidence.sample_minimum == 10
    assert evidence.sufficient is True
    assert evidence.details == ({"guardrail_id": "g-1", "tested_variants": 12, "evaded_variants": 4},)


async def test_read_returns_none_when_no_measurement_exists(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session:
        assert await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE) is None


async def test_latest_read_is_scoped_to_org_and_pipeline(maker: async_sessionmaker[AsyncSession]) -> None:
    await _persist(maker, organisation_id=_ORG, pipeline_id=_PIPELINE, evaded_variants=1, evasion_rate=1 / 12)
    await _persist(maker, organisation_id=_OTHER_ORG, pipeline_id=_PIPELINE, evaded_variants=2, evasion_rate=2 / 12)
    await _persist(maker, organisation_id=_ORG, pipeline_id=_OTHER_PIPELINE, evaded_variants=3, evasion_rate=3 / 12)

    async with maker() as session:
        same_org = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE)
        other_org = await get_latest_evasion_evidence(session, organisation_id=_OTHER_ORG, pipeline_id=_PIPELINE)
        other_pipeline = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_OTHER_PIPELINE)

    assert same_org is not None
    assert same_org.evaded_variants == 1
    assert other_org is not None
    assert other_org.evaded_variants == 2
    assert other_pipeline is not None
    assert other_pipeline.evaded_variants == 3


async def test_latest_read_selects_newest_measurement(maker: async_sessionmaker[AsyncSession]) -> None:
    older_at = _MEASURED_AT - timedelta(hours=2)
    newer_at = _MEASURED_AT + timedelta(hours=1)
    await _persist(maker, measured_at=older_at, evaded_variants=1, evasion_rate=1 / 12)
    await _persist(maker, measured_at=_MEASURED_AT, evaded_variants=2, evasion_rate=2 / 12)
    await _persist(maker, measured_at=newer_at, evaded_variants=5, evasion_rate=5 / 12)

    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE)

    assert evidence is not None
    assert evidence.measured_at.replace(tzinfo=UTC) == newer_at
    assert evidence.evaded_variants == 5


async def test_latest_read_tie_breaks_on_created_at_then_id(maker: async_sessionmaker[AsyncSession]) -> None:
    created_newer = _MEASURED_AT + timedelta(hours=1)
    ids = [uuid.UUID(f"00000000-0000-0000-0000-00000000000{index}") for index in (1, 2, 3)]

    def _row(row_id: uuid.UUID, *, evaded: int, created_at: datetime) -> GuardrailEvasionMeasurement:
        return GuardrailEvasionMeasurement(
            id=row_id,
            organisation_id=_ORG,
            pipeline_id=_PIPELINE,
            measured_at=_MEASURED_AT,
            corpus_version="1",
            envelope_version="1",
            baseline_detected=3,
            tested_variants=12,
            evaded_variants=evaded,
            evasion_rate=evaded / 12,
            sample_minimum=10,
            sufficient=True,
            details_json={"schema_version": 1, "guardrails": []},
            created_at=created_at,
            updated_at=created_at,
        )

    async with maker() as session, session.begin():
        session.add_all(
            [
                _row(ids[0], evaded=1, created_at=created_newer),
                _row(ids[1], evaded=2, created_at=created_newer),
                _row(ids[2], evaded=3, created_at=_MEASURED_AT),
            ]
        )

    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE)

    assert evidence is not None
    assert evidence.id == ids[1]
    assert evidence.evaded_variants == 2


async def test_insufficient_measurement_persists_null_rate(maker: async_sessionmaker[AsyncSession]) -> None:
    await _persist(maker, sufficient=False, tested_variants=5, evaded_variants=2, evasion_rate=None)

    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE)

    assert evidence is not None
    assert evidence.sufficient is False
    assert evidence.evasion_rate is None
    assert evidence.sample_minimum == 10


@pytest.mark.parametrize(
    "overrides",
    [
        {"baseline_detected": -1},
        {"tested_variants": -1, "evaded_variants": 0},
        {"evaded_variants": -1},
        {"evaded_variants": 13},
        {"sample_minimum": 0},
        {"evasion_rate": 1.5},
        {"evasion_rate": -0.1},
        {"sufficient": True, "tested_variants": 9, "evaded_variants": 1, "evasion_rate": 1 / 9},
        {"sufficient": False, "tested_variants": 12, "evasion_rate": None},
        {"sufficient": True, "evasion_rate": None},
        {"sufficient": False, "tested_variants": 5, "evaded_variants": 1, "evasion_rate": 0.2},
    ],
    ids=(
        "negative-baseline",
        "negative-tested",
        "negative-evaded",
        "evaded-exceeds-tested",
        "non-positive-sample-minimum",
        "rate-above-one",
        "rate-below-zero",
        "sufficient-below-sample",
        "insufficient-with-enough-sample",
        "sufficient-with-null-rate",
        "insufficient-with-non-null-rate",
    ),
)
async def test_database_check_constraints_reject_false_records(
    maker: async_sessionmaker[AsyncSession],
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(IntegrityError):
        await _persist(maker, **overrides)
    async with maker() as session:
        assert await get_latest_evasion_evidence(session, organisation_id=_ORG, pipeline_id=_PIPELINE) is None
