"""FAR-2938: a triage run records its confidence and threshold at terminalization.

Proves the real write path — ``classify_and_persist_run`` over an in-memory
SQLite database — attaches the namespaced ``triage`` record to
``runs.run_classification`` without disturbing the run-outcome keys, and is a
no-op for a non-triage run.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest
from sqlalchemy import StaticPool, Table, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.pipeline_engine.classify import classify_and_persist_run
from farna.core.triage import TRIAGE_RECORD_KEY
from farna.db.models.base import Base
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run
from farna.db.models.run_node_outputs import RunNodeOutput
from tests.unit._store_seed import seed_run_blobs

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000dd")

_TABLES: list[Table] = cast(
    list[Table],
    [Run.__table__, RunNodeOutput.__table__, Pipeline.__table__, PipelineSnapshot.__table__],
)

_TRIAGE_REPORT: dict[str, Any] = {
    "category": "bug",
    "priority": "P2",
    "confidence": 0.9,
    "suggested_labels": ["bug"],
    "summary": "Login fails on Safari.",
}


@pytest.fixture
async def engine() -> AsyncGenerator[AsyncEngine, None]:
    eng = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with maker() as s:
        yield s


async def _seed_run(
    session: AsyncSession,
    *,
    outputs: dict[str, Any],
    input_payload: dict[str, Any] | None = None,
) -> Run:
    run_id = uuid.uuid4()
    run = Run(
        id=run_id,
        organisation_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        status="complete",
        run_number=int(run_id.int % 10**9) + 1,
        input_hash="ih",
        input_payload=input_payload or {},
        langgraph_thread_id=f"thread-{run_id}",
        claim_token="tok",
        cancellation_requested=False,
    )
    session.add(run)
    await session.flush()
    await seed_run_blobs(session, run_id, outputs=outputs, organisation_id=_ORG)
    return run


async def _classification(session: AsyncSession, run_id: uuid.UUID) -> dict[str, Any] | None:
    async with session.begin():
        result = await session.execute(select(Run.run_classification).where(Run.id == run_id))
        return result.scalar_one_or_none()


async def test_above_threshold_records_confidence_and_threshold(session: AsyncSession) -> None:
    async with session.begin():
        run = await _seed_run(session, outputs={"agent": _TRIAGE_REPORT})
        ok = await classify_and_persist_run(session, run)
    assert ok is True

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["confidence"] == pytest.approx(0.9)
    assert triage["threshold"] == pytest.approx(0.7)
    # No apply-node record: nothing was written, so never auto-applied.
    assert triage["auto_applied"] is False
    assert triage["requires_human"] is True


async def test_below_threshold_records_human_fallback(session: AsyncSession) -> None:
    async with session.begin():
        run = await _seed_run(
            session,
            outputs={"agent": {**_TRIAGE_REPORT, "confidence": 0.2}},
            input_payload={"confidence_threshold": 0.8},
        )
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["confidence"] == pytest.approx(0.2)
    assert triage["threshold"] == pytest.approx(0.8)
    assert triage["requires_human"] is True
    assert triage["auto_applied"] is False
    assert not triage["labels"]


async def test_invalid_configured_threshold_fails_safe_and_is_marked(session: AsyncSession) -> None:
    async with session.begin():
        run = await _seed_run(
            session,
            outputs={"agent": _TRIAGE_REPORT},
            input_payload={"confidence_threshold": "not-a-number"},
        )
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["threshold"] == pytest.approx(0.7)
    assert triage["threshold_source"] == "default_invalid_config"


async def test_non_triage_run_gets_no_triage_record(session: AsyncSession) -> None:
    async with session.begin():
        run = await _seed_run(session, outputs={"agent": {"summary": "nothing to triage"}})
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    assert TRIAGE_RECORD_KEY not in classification
    # The run-outcome record keeps its documented keys.
    assert "value" in classification
    assert "reason" in classification


# ---------------------------------------------------------------------------
# the apply node's authoritative record wins over terminalization recomputation
# ---------------------------------------------------------------------------


class _FakeTriageConnector:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def write(self, payload: Any) -> dict[str, Any]:
        self.calls.append(payload)
        return {"ok": True}


async def test_terminalization_reuses_the_apply_node_record(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The apply node used a 0.95 node-config threshold; terminalization must
    record THAT, not recompute 0.7 from the (absent) run-input config."""
    from farna.core.pipeline_engine import node_runner
    from farna.core.pipeline_engine import triage_apply_node as tan

    connector = _FakeTriageConnector()
    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", lambda *a, **k: (connector, None))
    node_def = {
        "id": "apply",
        "node_type": "connector",
        "connector_binding": {
            "type": "github",
            "instance_id": "00000000-0000-0000-0000-000000000001",
            "operation": "write",
            "resource": "issue_label",
            "data": {"triage": {"confidence_threshold": 0.95, "target": {"repo": "o/r", "issue_number": 4}}},
        },
    }
    apply_output = await tan._run_triage_apply_node(
        {"run_context": {"input": {}}, "output": _TRIAGE_REPORT},
        node_id="apply",
        binding=node_def["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )

    async with session.begin():
        run = await _seed_run(session, outputs={"apply": apply_output})
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["threshold"] == pytest.approx(0.95)
    assert triage["threshold_source"] == "node_config"
    assert triage["requires_human"] is True


async def test_terminalization_prefers_the_apply_record_when_the_agent_node_sorts_first(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: in the shipped graph ``issue-triage-agent`` sorts before
    ``triage-apply``, so a first-match scan returned the raw agent report and
    discarded the apply node's authoritative 0.95/node_config record."""
    from farna.core.pipeline_engine import node_runner
    from farna.core.pipeline_engine import triage_apply_node as tan

    connector = _FakeTriageConnector()
    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", lambda *a, **k: (connector, None))
    node_def = {
        "id": "triage-apply",
        "node_type": "connector",
        "connector_binding": {
            "type": "github",
            "instance_id": "00000000-0000-0000-0000-000000000001",
            "operation": "write",
            "resource": "issue_label",
            "data": {"triage": {"confidence_threshold": 0.95, "target": {"repo": "o/r", "issue_number": 4}}},
        },
    }
    apply_output = await tan._run_triage_apply_node(
        {"run_context": {"input": {}}, "output": _TRIAGE_REPORT},
        node_id="triage-apply",
        binding=node_def["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert apply_output["triage_record"]["requires_human"] is True
    assert not connector.calls

    async with session.begin():
        run = await _seed_run(
            session,
            outputs={"issue-triage-agent": _TRIAGE_REPORT, "triage-apply": apply_output},
        )
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["threshold"] == pytest.approx(0.95)
    assert triage["threshold_source"] == "node_config"
    assert triage["auto_applied"] is False
    assert triage["requires_human"] is True
    assert not triage["labels"]


async def test_agent_only_output_records_fallback_not_auto_applied(session: AsyncSession) -> None:
    """No apply record means nothing was written: an above-threshold raw report
    must record a human fallback, never a phantom auto-application."""
    async with session.begin():
        run = await _seed_run(session, outputs={"issue-triage-agent": _TRIAGE_REPORT})
        await classify_and_persist_run(session, run)

    classification = await _classification(session, run.id)
    assert classification is not None
    triage = classification[TRIAGE_RECORD_KEY]
    assert triage["confidence"] == pytest.approx(0.9)
    assert triage["auto_applied"] is False
    assert triage["requires_human"] is True


def test_triage_extra_swallows_a_recording_failure(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The best-effort recording hook must not let a triage failure break the
    run-outcome classification write."""
    import logging

    import farna.core.triage as triage_module
    from farna.core.pipeline_engine import classify

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("record build failed")

    monkeypatch.setattr(triage_module, "build_run_triage_record", _boom)
    with caplog.at_level(logging.WARNING):
        assert classify._triage_extra({"agent": _TRIAGE_REPORT}, None) is None
    assert any("triage_record_failed" in record.getMessage() for record in caplog.records)
