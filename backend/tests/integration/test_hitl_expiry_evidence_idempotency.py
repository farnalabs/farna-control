"""FAR-3162: the two HITL expiry records are at-most-once and INDEPENDENT, on Postgres.

The unit suite proves the recorder's orchestration and payload against a mocked
session. This module proves the mechanism the unit tests cannot, against the
migrated testcontainers schema:

* each event has its OWN atomic claim on its OWN marker
  (``expiry_evidence_recorded_at`` for the run-scoped ``hitl.gate_decided``,
  ``expiry_gate_event_recorded_at`` for the gate-level ``hitl.review_expired``),
  written in its OWN transaction;
* a failure of one event leaves the other written and its own marker NULL, and a
  re-invocation writes only the missing event, exactly once;
* a flushed-but-not-committed event is discarded when its transaction fails, and
  its marker stays NULL;
* cross-org and missing claim ids claim nothing on EITHER marker;
* concurrent invocations record each event exactly once.

The row lock each claim takes is bounded (``set_mutation_row_lock_timeout``), so a
contended row fails fast rather than hanging a tick.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.audit_logger import append_audit_event as _real_append
from farna.core.hitl_manager import review_expiry
from farna.core.hitl_manager.evidence import RUN_EVIDENCE_EVENT_TYPE
from farna.core.hitl_manager.review_expiry import (
    EXPIRY_EVENT_TYPE,
    _record_gate_level_evidence,
    _record_run_scoped_evidence,
    record_review_expiry_outcomes,
)
from farna.db.models.run import CANCEL_REASON_HITL_REVIEW_EXPIRED
from tests.integration.test_org_sandbox_capacity import (
    _SANDBOX_GRAPH,
    _seed_org_account,
    _seed_pipeline,
    _seed_run,
    _seed_snapshot,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.xdist_group(name="hitl_expiry_idempotency"),
]


async def _seed_expired_run(db_engine: AsyncEngine, label: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed org + account + pipeline + snapshot + a run cancelled for expiry."""
    org_id, user_id = await _seed_org_account(db_engine, label, cap=None)
    pipeline_id = await _seed_pipeline(db_engine, org_id, f"Pipe{label}", user_id)
    snapshot_id = await _seed_snapshot(db_engine, org_id, pipeline_id, _SANDBOX_GRAPH)
    run_id = await _seed_run(
        db_engine,
        org_id,
        pipeline_id,
        snapshot_id,
        status="cancelled",
        error_code=CANCEL_REASON_HITL_REVIEW_EXPIRED,
    )
    return org_id, pipeline_id, run_id


async def _seed_undecided_claim(
    db_engine: AsyncEngine,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    review_id: str,
) -> uuid.UUID:
    """Insert an undecided (``decision IS NULL``) claim row for the expired run."""
    from farna.db.models.hitl_claim import HitlClaim

    claim_id = uuid.uuid4()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(
            insert(HitlClaim).values(
                id=claim_id,
                organisation_id=org_id,
                run_id=run_id,
                pipeline_id=pipeline_id,
                review_id=review_id,
                expires_at=datetime.now(UTC) - timedelta(minutes=5),
                decision=None,
            )
        )
    return claim_id


async def _count_run_scoped(db_engine: AsyncEngine, run_id: uuid.UUID, review_id: str | None = None) -> int:
    """Count the run-scoped ``hitl.gate_decided`` expiry events for a run/gate."""
    sql = "SELECT count(*) FROM audit_events WHERE event_type = :et AND resource_type = 'run' AND resource_id = CAST(:rid AS uuid)"
    params: dict[str, object] = {"et": RUN_EVIDENCE_EVENT_TYPE, "rid": str(run_id)}
    if review_id is not None:
        sql += " AND payload_json->>'review_id' = :rev"
        params["rev"] = review_id
    async with db_engine.connect() as conn:
        return int((await conn.execute(text(sql), params)).scalar_one())


async def _count_gate_level(db_engine: AsyncEngine, claim_id: uuid.UUID) -> int:
    """Count the gate-level ``hitl.review_expired`` events for a claim."""
    async with db_engine.connect() as conn:
        return int(
            (
                await conn.execute(
                    text("SELECT count(*) FROM audit_events WHERE event_type = :et AND resource_type = 'hitl_claim' AND resource_id = CAST(:rid AS uuid)"),
                    {"et": EXPIRY_EVENT_TYPE, "rid": str(claim_id)},
                )
            ).scalar_one()
        )


async def _markers(db_engine: AsyncEngine, claim_id: uuid.UUID) -> tuple[datetime | None, datetime | None]:
    """The claim row's (run-scoped marker, gate-level marker), each NULL when unset."""
    async with db_engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT expiry_evidence_recorded_at, expiry_gate_event_recorded_at FROM hitl_claims WHERE id = CAST(:rid AS uuid)"),
                {"rid": str(claim_id)},
            )
        ).one()
    return row[0], row[1]


def _factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


class TestIdempotentRecording:
    async def test_running_twice_yields_exactly_one_of_each_event(self, db_engine: AsyncEngine) -> None:
        """A re-driven tick records the gate once: one run-scoped, one gate-level."""
        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162Twice")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        first = await record_review_expiry_outcomes(factory, [(run_id, org_id)])
        second = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert first == 1
        assert second == 0
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 1
        run_marker, gate_marker = await _markers(db_engine, claim_id)
        assert run_marker is not None
        assert gate_marker is not None

    async def test_a_genuine_second_gate_still_records(self, db_engine: AsyncEngine) -> None:
        """Idempotency is per gate: two undecided gates on one run both record."""
        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162TwoGates")
        claim_a = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-a")
        claim_b = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-b")
        factory = _factory(db_engine)

        recorded = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert recorded == 2
        assert await _count_run_scoped(db_engine, run_id, "review-a") == 1
        assert await _count_run_scoped(db_engine, run_id, "review-b") == 1
        assert await _count_gate_level(db_engine, claim_a) == 1
        assert await _count_gate_level(db_engine, claim_b) == 1

    async def test_concurrent_invocations_record_each_event_exactly_once(self, db_engine: AsyncEngine) -> None:
        """Two concurrent invocations race each marker; each event is written once.

        Both invocations select the gate, but each conditional claim UPDATE
        serialises on the row lock: the loser re-evaluates its predicate after the
        winner commits, matches zero rows, and writes nothing. Each event ends with
        exactly one row, and the total counted (run-scoped) across both is one.
        """
        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162Concurrent")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        first, second = await asyncio.gather(
            record_review_expiry_outcomes(factory, [(run_id, org_id)]),
            record_review_expiry_outcomes(factory, [(run_id, org_id)]),
        )

        assert first + second == 1
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 1
        run_marker, gate_marker = await _markers(db_engine, claim_id)
        assert run_marker is not None
        assert gate_marker is not None

    async def test_gate_level_failure_leaves_run_scoped_and_reinvocation_writes_gate_level(
        self,
        db_engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A gate-level failure loses ONLY the gate-level event; a re-invocation fills it.

        The gate-level append raises, so the gate marker rolls back to NULL and no
        gate-level event is written. The run-scoped record is independent, so it is
        written and its marker set. A re-invocation then writes the gate-level event
        once and nothing else (the run-scoped event is already recorded).
        """

        async def _fail_gate_level(session: object, **kwargs: object) -> object:
            if kwargs["event_type"] == EXPIRY_EVENT_TYPE:
                raise RuntimeError("gate-level down")
            return await _real_append(session, **kwargs)  # type: ignore[arg-type]

        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162GateFail")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(review_expiry, "append_audit_event", _fail_gate_level)
            first = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert first == 1
        run_marker, gate_marker = await _markers(db_engine, claim_id)
        assert run_marker is not None
        assert gate_marker is None
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 0

        # Re-invocation (unpatched): only the missing gate-level event is written.
        second = await record_review_expiry_outcomes(factory, [(run_id, org_id)])
        assert second == 0
        _run_marker, gate_marker_after = await _markers(db_engine, claim_id)
        assert gate_marker_after is not None
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 1

    async def test_run_scoped_failure_leaves_gate_level_and_reinvocation_writes_run_scoped(
        self,
        db_engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A run-scoped failure loses ONLY the run-scoped event; a re-invocation fills it."""

        async def _fail_run_scoped(session: object, **kwargs: object) -> object:
            if kwargs["event_type"] == RUN_EVIDENCE_EVENT_TYPE:
                raise RuntimeError("run-scoped down")
            return await _real_append(session, **kwargs)  # type: ignore[arg-type]

        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162RunFail")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(review_expiry, "append_audit_event", _fail_run_scoped)
            first = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert first == 0
        run_marker, gate_marker = await _markers(db_engine, claim_id)
        assert run_marker is None
        assert gate_marker is not None
        assert await _count_run_scoped(db_engine, run_id) == 0
        assert await _count_gate_level(db_engine, claim_id) == 1

        # Re-invocation (unpatched): only the missing run-scoped event is written.
        second = await record_review_expiry_outcomes(factory, [(run_id, org_id)])
        assert second == 1
        run_marker_after, _gate_marker = await _markers(db_engine, claim_id)
        assert run_marker_after is not None
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 1

    async def test_flushed_event_is_discarded_when_its_transaction_fails(
        self,
        db_engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A flushed-but-not-committed event is discarded, and its marker stays NULL.

        The append writes the event (flushes it) and THEN raises, so the failure is
        not a "never wrote" shortcut: the row is in the transaction and must be
        discarded by the rollback. Both markers stay NULL and neither event survives.
        """

        async def _flush_then_raise(session: object, **kwargs: object) -> object:
            await _real_append(session, **kwargs)  # type: ignore[arg-type]
            raise RuntimeError("boom after flush")

        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162FlushDiscard")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(review_expiry, "append_audit_event", _flush_then_raise)
            recorded = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert recorded == 0
        run_marker, gate_marker = await _markers(db_engine, claim_id)
        assert run_marker is None
        assert gate_marker is None
        assert await _count_run_scoped(db_engine, run_id) == 0
        assert await _count_gate_level(db_engine, claim_id) == 0


class TestTenancy:
    async def test_cross_org_or_missing_claim_claims_nothing_and_writes_nothing(
        self,
        db_engine: AsyncEngine,
        app_engine: AsyncEngine,
    ) -> None:
        """FAR-3162: each atomic claim is org-scoped and the id must really exist.

        A claim id from ANOTHER organisation, and a non-existent claim id, match no
        row on EITHER marker, so nothing is claimed, no event is written, and BOTH
        marker columns stay NULL. The production-like non-superuser engine (RLS
        enforced) is used, and a positive control proves the same path records a
        real, in-org claim on both markers.
        """
        org_a, pipeline_a, run_a = await _seed_expired_run(db_engine, "F3162TenancyA")
        claim_a = await _seed_undecided_claim(db_engine, org_a, run_a, pipeline_a, "review-1")
        org_b, pipeline_b, run_b = await _seed_expired_run(db_engine, "F3162TenancyB")
        claim_b = await _seed_undecided_claim(db_engine, org_b, run_b, pipeline_b, "review-b")

        factory = _factory(app_engine)

        async def _attempt(claim_id: uuid.UUID) -> tuple[bool, bool]:
            run_written = await _record_run_scoped_evidence(
                factory,
                org_id=org_a,
                claim_id=claim_id,
                run_id=run_a,
                review_id="review-1",
                gate_config=None,
                context_json=None,
                revision=None,
            )
            gate_written = await _record_gate_level_evidence(
                factory,
                org_id=org_a,
                claim_id=claim_id,
                run_id=run_a,
                review_id="review-1",
                cancel_reason=CANCEL_REASON_HITL_REVIEW_EXPIRED,
            )
            return run_written, gate_written

        # A claim id from ANOTHER organisation: no row matches either marker.
        assert await _attempt(claim_b) == (False, False)
        # A non-existent claim id: no row matches either marker.
        assert await _attempt(uuid.uuid4()) == (False, False)
        assert await _markers(db_engine, claim_a) == (None, None)
        assert await _markers(db_engine, claim_b) == (None, None)
        assert await _count_run_scoped(db_engine, run_a) == 0
        assert await _count_gate_level(db_engine, claim_a) == 0
        assert await _count_gate_level(db_engine, claim_b) == 0

        # Positive control: the SAME engine path records a real, in-org claim.
        assert await _attempt(claim_a) == (True, True)
        run_marker, gate_marker = await _markers(db_engine, claim_a)
        assert run_marker is not None
        assert gate_marker is not None
        assert await _count_run_scoped(db_engine, run_a) == 1
        assert await _count_gate_level(db_engine, claim_a) == 1
