"""Persistence tests for detection-only hook and projected-rule outputs (FLOOR-03).

Exercised against a REAL SQLite database (file-backed, foreign keys on): the
CHECK constraints, the run cascade and the CRUD read/write path are SQL
behaviour, so a mocked session would only prove a mock. Postgres RLS and the
migration deployment are CI-only.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.detection_only import (
    list_detection_only_outputs,
    persist_detection_only_output,
    record_detection_only_output,
    record_hook_output_for_run,
    record_projected_rule_output_for_run,
)
from farna.db.models.detection_only_output import DetectionOnlyOutputRecord
from farna.detection_only import (
    DETECTION_ONLY_LABEL,
    DetectionSourceKind,
    PreventionClaimError,
    record_hook_output,
)
from farna.provenance_classes import ProvenanceClass

_RUN = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER_RUN = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'detection_only_outputs.db'}",
        connect_args={"timeout": 10},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE runs (id VARCHAR(32) PRIMARY KEY)")
        await conn.run_sync(DetectionOnlyOutputRecord.__table__.create)
        await conn.exec_driver_sql(
            "INSERT INTO runs (id) VALUES (:run), (:other_run)",
            {"run": _RUN.hex, "other_run": _OTHER_RUN.hex},
        )

    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_maker
    finally:
        await engine.dispose()


async def _rows(maker: async_sessionmaker[AsyncSession], run_id: uuid.UUID = _RUN) -> list[DetectionOnlyOutputRecord]:
    async with maker() as session:
        return list(await list_detection_only_outputs(session, run_id=run_id))


async def test_records_hook_and_projected_rule_outputs_with_reported_provenance(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session, session.begin():
        record_hook_output_for_run(
            session,
            run_id=_RUN,
            hook_name="pre-commit",
            output={"violations": 2},
            author="harness-runner",
            summary="Hook reported two findings.",
        )
        record_projected_rule_output_for_run(
            session,
            run_id=_RUN,
            rule_path="AGENTS.md",
            output={"bytes": 128},
            author="rule-projector",
        )

    rows = await _rows(maker)
    assert len(rows) == 2
    by_name = {row.source_name: row for row in rows}
    hook = by_name["pre-commit"]
    assert hook.source_kind == "in_harness_hook"
    assert hook.author == "harness-runner"
    assert hook.provenance_class == ProvenanceClass.REPORTED
    assert hook.detection_only is True
    assert hook.label == DETECTION_ONLY_LABEL
    assert hook.output == {"violations": 2}
    assert hook.summary == "Hook reported two findings."
    assert hook.recorded_at is not None
    rule = by_name["AGENTS.md"]
    assert rule.source_kind == "projected_rule_file"
    assert rule.author == "rule-projector"
    assert rule.provenance_class == ProvenanceClass.REPORTED
    assert rule.detection_only is True
    assert rule.label == DETECTION_ONLY_LABEL


async def test_list_returns_only_requested_runs_outputs(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        record_hook_output_for_run(session, run_id=_RUN, hook_name="hook-a", output={}, author="runner")
        record_hook_output_for_run(session, run_id=_OTHER_RUN, hook_name="hook-b", output={}, author="runner")

    rows = await _rows(maker, _RUN)
    assert [row.source_name for row in rows] == ["hook-a"]


async def test_prevention_claim_is_rejected_before_any_row_is_added(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session:
        with pytest.raises(PreventionClaimError):
            record_hook_output_for_run(
                session,
                run_id=_RUN,
                hook_name="secret-guard",
                output={"message": "hook prevents secret commits"},
                author="harness-runner",
            )
        assert not session.new
    assert not await _rows(maker)


@pytest.mark.parametrize(
    "overrides",
    [
        {"provenance_class": "observed"},
        {"label": "prevention"},
        {"detection_only": False},
        {"source_kind": "policy_hook"},
    ],
    ids=["observed-provenance", "non-canonical-label", "not-detection-only", "unknown-source-kind"],
)
async def test_database_checks_reject_a_row_outside_the_detection_only_contract(
    maker: async_sessionmaker[AsyncSession],
    overrides: dict[str, Any],
) -> None:
    payload: dict[str, Any] = {
        "run_id": _RUN,
        "source_kind": "in_harness_hook",
        "source_name": "pre-commit",
        "output": {"violations": 1},
        "summary": None,
        "author": "harness-runner",
        "provenance_class": ProvenanceClass.REPORTED,
        "detection_only": True,
        "label": DETECTION_ONLY_LABEL,
        "recorded_at": datetime.now(UTC),
    }
    payload.update(overrides)
    async with maker() as session:
        session.add(DetectionOnlyOutputRecord(**payload))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
    assert not await _rows(maker)


async def test_deleting_the_run_cascades_its_detection_only_outputs(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session, session.begin():
        record_hook_output_for_run(session, run_id=_RUN, hook_name="pre-commit", output={}, author="harness-runner")
    async with maker() as session, session.begin():
        await session.execute(text("DELETE FROM runs WHERE id = :id"), {"id": _RUN.hex})
    async with maker() as session:
        remaining = (await session.execute(select(DetectionOnlyOutputRecord))).scalars().all()
    assert not remaining


async def test_record_detection_only_output_accepts_explicit_source_kind(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session, session.begin():
        row = record_detection_only_output(
            session,
            run_id=_RUN,
            source_kind=DetectionSourceKind.PROJECTED_RULE_FILE,
            source_name="SYSTEM.md",
            output={"bytes": 32},
            author="rule-projector",
        )
        assert row.label == DETECTION_ONLY_LABEL
    rows = await _rows(maker)
    assert len(rows) == 1
    assert rows[0].source_kind == "projected_rule_file"
    assert rows[0].provenance_class == ProvenanceClass.REPORTED


async def test_core_record_can_be_persisted_without_rewriting_its_labels(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    record = record_hook_output(hook_name="post-tool", output={"allowed": True}, author="harness-runner")
    async with maker() as session, session.begin():
        persist_detection_only_output(session, run_id=_RUN, record=record)
    rows = await _rows(maker)
    assert len(rows) == 1
    assert rows[0].detection_only is True
    assert rows[0].label == DETECTION_ONLY_LABEL
    assert rows[0].provenance_class == ProvenanceClass.REPORTED
