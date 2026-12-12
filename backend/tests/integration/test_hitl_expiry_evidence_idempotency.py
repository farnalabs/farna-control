"""FAR-3162: HITL expiry evidence is recorded AT MOST ONCE per gate, on Postgres.

The unit suite proves the recorder's orchestration and payload against a mocked
session. This module proves the mechanism the unit tests cannot: the atomic
``UPDATE ... WHERE decision IS NULL AND expiry_evidence_recorded_at IS NULL
RETURNING id`` claim, its transactional coupling to BOTH the gate-level and
run-scoped evidence appends, and its behaviour under a genuine second invocation,
two distinct gates, real concurrency, a failed append (rollback), and cross-org /
missing claim ids — all against the migrated testcontainers schema.

Seeding reuses the shared helpers from ``test_org_sandbox_capacity``; the
recorder is driven directly with a session factory over the shared engine.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from farna.core.hitl_manager import review_expiry
from farna.core.hitl_manager.evidence import RUN_EVIDENCE_EVENT_TYPE
from farna.core.hitl_manager.review_expiry import (
    EXPIRY_EVENT_TYPE,
    _record_expiry_evidence,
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


async def _marker_value(db_engine: AsyncEngine, claim_id: uuid.UUID) -> datetime | None:
    """The claim row's ``expiry_evidence_recorded_at`` marker (NULL when unset)."""
    async with db_engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT expiry_evidence_recorded_at FROM hitl_claims WHERE id = CAST(:rid AS uuid)"),
                {"rid": str(claim_id)},
            )
        ).scalar_one()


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
        assert await _marker_value(db_engine, claim_id) is not None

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

    async def test_concurrent_invocations_record_the_gate_exactly_once(self, db_engine: AsyncEngine) -> None:
        """Two concurrent invocations race the atomic claim; only one wins.

        Both select the gate (``decision IS NULL``), but the conditional UPDATE
        serialises them on the row lock: the loser re-evaluates the predicate
        after the winner commits, matches zero rows, and writes nothing. The gate
        ends with exactly one run-scoped and one gate-level event, and the total
        counted across both invocations is one.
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

    async def test_failed_evidence_append_rolls_back_the_marker_and_both_events(
        self,
        db_engine: AsyncEngine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed append leaves NOTHING behind, so a later tick records both events.

        The claim marker and BOTH appends share one transaction; when an append
        raises, that transaction rolls back and the marker is cleared along with
        every event. A subsequent (healthy) invocation then claims and records the
        gate, writing both events exactly once.
        """
        org_id, pipeline_id, run_id = await _seed_expired_run(db_engine, "F3162Rollback")
        claim_id = await _seed_undecided_claim(db_engine, org_id, run_id, pipeline_id, "review-1")
        factory = _factory(db_engine)

        async def _boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("evidence db down")

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(review_expiry, "append_audit_event", _boom)
            failed = await record_review_expiry_outcomes(factory, [(run_id, org_id)])

        assert failed == 0
        # The claim marker and both events rolled back with the failed append:
        # the gate is NOT left permanently marked as recorded, and neither event
        # was written.
        assert await _marker_value(db_engine, claim_id) is None
        assert await _count_run_scoped(db_engine, run_id) == 0
        assert await _count_gate_level(db_engine, claim_id) == 0

        # A later healthy tick records both events exactly once.
        recovered = await record_review_expiry_outcomes(factory, [(run_id, org_id)])
        assert recovered == 1
        assert await _marker_value(db_engine, claim_id) is not None
        assert await _count_run_scoped(db_engine, run_id) == 1
        assert await _count_gate_level(db_engine, claim_id) == 1


class TestTenancy:
    async def test_cross_org_or_missing_claim_claims_nothing_and_writes_nothing(
        self,
        db_engine: AsyncEngine,
        app_engine: AsyncEngine,
    ) -> None:
        """FAR-3162: the atomic claim is org-scoped and the id must really exist.

        A claim id from ANOTHER organisation, and a non-existent claim id, both
        match no row in the atomic UPDATE, so nothing is claimed and no event is
        written. The production-like non-superuser engine (RLS enforced) is used,
        and a positive control proves the same path records a real, in-org claim.
        """
        org_a, pipeline_a, run_a = await _seed_expired_run(db_engine, "F3162TenancyA")
        claim_a = await _seed_undecided_claim(db_engine, org_a, run_a, pipeline_a, "review-1")
        org_b, pipeline_b, run_b = await _seed_expired_run(db_engine, "F3162TenancyB")
        claim_b = await _seed_undecided_claim(db_engine, org_b, run_b, pipeline_b, "review-b")

        factory = _factory(app_engine)

        async def _attempt(claim_id: uuid.UUID) -> bool:
            return await _record_expiry_evidence(
                factory,
                org_id=org_a,
                claim_id=claim_id,
                run_id=run_a,
                review_id="review-1",
                cancel_reason=CANCEL_REASON_HITL_REVIEW_EXPIRED,
                gate_config=None,
                context_json=None,
                revision=None,
            )

        # A claim id from ANOTHER organisation: no row matches (org predicate + RLS).
        assert await _attempt(claim_b) is False
        # A non-existent claim id: no row matches.
        assert await _attempt(uuid.uuid4()) is False
        assert await _count_run_scoped(db_engine, run_a) == 0
        assert await _count_gate_level(db_engine, claim_a) == 0
        assert await _count_gate_level(db_engine, claim_b) == 0

        # Positive control: the SAME engine path records a real, in-org claim.
        assert await _attempt(claim_a) is True
        assert await _count_run_scoped(db_engine, run_a) == 1
        assert await _count_gate_level(db_engine, claim_a) == 1
