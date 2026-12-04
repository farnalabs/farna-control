"""FAR-2939 — the dedupe store stops a second run re-opening a finding.

Proves:
* the fingerprint is stable across cosmetic changes and distinct across
  different findings;
* an open pull request / issue covering a finding makes the candidate a
  duplicate, as does a finding recorded on a recent run;
* running the engine's output recorder twice records the finding once and
  suppresses the second attempt.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from farna.core.continuous_improvement import runtime
from farna.core.continuous_improvement.dedupe import (
    ARTEFACT_KIND_ISSUE,
    ARTEFACT_KIND_PULL_REQUEST,
    DEDUPE_REASON_OPEN_ARTEFACT,
    DEDUPE_REASON_RECENT_FINDING,
    DEDUPE_REASON_UNIQUE,
    CandidateFinding,
    DedupePolicy,
    RecordedFinding,
    evaluate_dedupe,
    finding_fingerprint,
)
from farna.core.continuous_improvement.runtime import ROLE_IMPROVE_CODEBASE_OUTPUT
from farna.db.models.base import Base
from farna.db.models.continuous_improvement import ContinuousImprovementFinding

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")


def _candidate() -> CandidateFinding:
    return CandidateFinding(path="./src/app.py", title="Duplicate  handler", signature="Rule-A")


def test_fingerprint_is_stable_across_cosmetic_changes() -> None:
    one = finding_fingerprint("./src/app.py", "Duplicate  handler", "Rule-A")
    two = finding_fingerprint("src/app.py", " duplicate handler ", "rule a")
    assert one == two


def test_fingerprint_distinguishes_different_findings() -> None:
    assert finding_fingerprint("src/app.py", "one") != finding_fingerprint("src/app.py", "two")
    assert finding_fingerprint("src/app.py", "one") != finding_fingerprint("src/other.py", "one")


def test_open_artefact_makes_a_candidate_a_duplicate() -> None:
    recorded = [
        RecordedFinding(
            fingerprint=_candidate().fingerprint(),
            created_at=_NOW - timedelta(days=2),
            artefact_kind=ARTEFACT_KIND_PULL_REQUEST,
            artefact_ref="https://example.test/pr/7",
            is_open=True,
        )
    ]
    decision = evaluate_dedupe(_candidate(), recorded, now=_NOW)
    assert decision.duplicate
    assert decision.reason == DEDUPE_REASON_OPEN_ARTEFACT
    assert decision.matched_ref == "https://example.test/pr/7"


def test_recent_finding_makes_a_candidate_a_duplicate() -> None:
    recorded = [
        RecordedFinding(
            fingerprint=_candidate().fingerprint(),
            created_at=_NOW - timedelta(days=1),
            artefact_kind=ARTEFACT_KIND_ISSUE,
            artefact_ref="https://example.test/issues/9",
            is_open=False,
        )
    ]
    decision = evaluate_dedupe(_candidate(), recorded, now=_NOW)
    assert decision.duplicate
    assert decision.reason == DEDUPE_REASON_RECENT_FINDING


def test_stale_open_artefact_outside_the_window_does_not_block() -> None:
    recorded = [
        RecordedFinding(
            fingerprint=_candidate().fingerprint(),
            created_at=_NOW - timedelta(days=45),
            artefact_kind=ARTEFACT_KIND_PULL_REQUEST,
            artefact_ref="https://example.test/pr/1",
            is_open=True,
        )
    ]
    policy = DedupePolicy(recent_finding_days=14, open_artefact_days=30)
    decision = evaluate_dedupe(_candidate(), recorded, now=_NOW, policy=policy)
    assert not decision.duplicate
    assert decision.reason == DEDUPE_REASON_UNIQUE


def test_unrelated_finding_is_unique() -> None:
    recorded = [
        RecordedFinding(
            fingerprint=finding_fingerprint("src/app.py", "something else"),
            created_at=_NOW,
            artefact_kind=ARTEFACT_KIND_PULL_REQUEST,
            artefact_ref="https://example.test/pr/1",
            is_open=True,
        )
    ]
    decision = evaluate_dedupe(_candidate(), recorded, now=_NOW)
    assert not decision.duplicate
    assert decision.reason == DEDUPE_REASON_UNIQUE


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ci_dedupe.db'}")
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=[ContinuousImprovementFinding.__table__]))
    try:
        yield created
    finally:
        await created.dispose()


def _output() -> dict[str, object]:
    return {
        "findings": [{"path": "src/app.py", "title": "Duplicate handler", "signature": "rule-a"}],
        "title": "Remove the duplicate handler",
        "body": "The two handlers are identical; keep the tested one.",
        "test_result": "pytest tests/unit -q -> 12 passed",
    }


async def _run_once(maker: async_sessionmaker) -> runtime.OutputRecord:
    async with maker() as session, session.begin():
        return await runtime.record_output(
            session,
            pipeline_id=_PIPELINE_ID,
            run_id=_RUN_ID,
            role=ROLE_IMPROVE_CODEBASE_OUTPUT,
            output=_output(),
            now=_NOW,
        )


@pytest.mark.asyncio
async def test_a_second_run_does_not_reopen_a_recorded_finding(engine: AsyncEngine) -> None:
    """The proof: run once records, run twice suppresses; no second row exists."""
    maker = async_sessionmaker(engine, expire_on_commit=False)

    first = await _run_once(maker)
    second = await _run_once(maker)

    assert first.emitted == 1
    assert first.suppressed == 0
    assert second.emitted == 0
    assert second.suppressed == 1
    assert second.decisions[0].reason == DEDUPE_REASON_OPEN_ARTEFACT

    async with maker() as session:
        rows = (await session.execute(select(ContinuousImprovementFinding))).scalars().all()
    assert len(rows) == 1
