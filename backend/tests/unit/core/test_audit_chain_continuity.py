"""Tests for audit-chain continuity evaluation and alerting (FAR-1465).

These run against a real (in-memory SQLite) async session with seeded
organisations, hash-chained audit events and runs, because the evaluator's job
is to read real rows and recompute the real chain - a mocked session would only
prove the mock.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from farna.core.audit_logger import continuity as continuity_module
from farna.core.audit_logger.continuity import (
    DEFAULT_GAP_THRESHOLD_MINUTES,
    STATUS_BROKEN_CHAIN,
    STATUS_LAPSE_DETECTED,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    audit_chain_state_key,
    build_lapse_payload,
    evaluate_audit_chain_continuity_alerts,
    evaluate_chain_continuity,
    resolve_gap_threshold_minutes,
)
from farna.core.audit_logger.hashing import compute_event_hash
from farna.core.notifier import EVENT_AUDIT_CHAIN_LAPSE
from farna.db.models.account import Account
from farna.db.models.audit_event import AuditChainHead, AuditEvent
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline
from farna.db.models.pipeline_snapshot import PipelineSnapshot
from farna.db.models.run import Run

_NEEDED_TABLES = {
    "accounts",
    "organisations",
    "pipelines",
    "pipeline_snapshots",
    "runs",
    "audit_events",
    "audit_chain_heads",
}

_NOW = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)


def _tables() -> list[Any]:
    return [table for table in Base.metadata.sorted_tables if table.name in _NEEDED_TABLES]


@pytest.fixture(autouse=True)
def _clear_gap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES", raising=False)
    continuity_module._state_write_cooldowns.clear()


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_tables()))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db_session:
        yield db_session
    await engine.dispose()


@pytest.fixture
async def factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite://", echo=False, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_tables()))
        await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as seed_session, seed_session.begin():
        await _make_org(seed_session, f"seed-{uuid.uuid4().hex[:8]}")
    yield maker
    await engine.dispose()


async def _make_org(session: AsyncSession, slug: str) -> uuid.UUID:
    org_id = uuid.uuid4()
    session.add(Organisation(id=org_id, name=f"Org {slug}", slug=slug))
    await session.flush()
    return org_id


async def _make_account(session: AsyncSession, email: str) -> uuid.UUID:
    account_id = uuid.uuid4()
    session.add(Account(id=account_id, email=email, display_name="Owner"))
    await session.flush()
    return account_id


async def _make_run(session: AsyncSession, org_id: uuid.UUID, *, status: str, run_number: int = 1) -> uuid.UUID:
    account_id = await _make_account(session, f"owner-{uuid.uuid4().hex[:8]}@example.com")
    pipeline_id = uuid.uuid4()
    session.add(Pipeline(id=pipeline_id, organisation_id=org_id, name="Pipeline", account_id=account_id, workspace_id=uuid.uuid4()))
    await session.flush()
    snapshot_id = uuid.uuid4()
    session.add(
        PipelineSnapshot(
            id=snapshot_id,
            organisation_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_version=1,
            created_at=_NOW - timedelta(days=1),
            graph_json={"nodes": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            config_json={},
            run_context_defaults={},
        )
    )
    await session.flush()
    run_id = uuid.uuid4()
    session.add(
        Run(
            id=run_id,
            organisation_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_id=snapshot_id,
            trigger_type="manual",
            status=status,
            run_number=run_number,
            input_hash="a" * 64,
            langgraph_thread_id=f"thread-{uuid.uuid4().hex}",
            created_at=_NOW - timedelta(hours=1),
        )
    )
    await session.flush()
    return run_id


async def _append_chained_event(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    event_type: str,
    created_at: datetime,
    previous_hash: str | None,
) -> tuple[AuditEvent, str]:
    event_id = uuid.uuid4()
    payload: dict[str, Any] = {}
    stored_created_at = created_at.replace(tzinfo=None)
    event = AuditEvent(
        id=event_id,
        organisation_id=org_id,
        event_type=event_type,
        payload_json=payload,
        previous_hash=previous_hash,
        created_at=stored_created_at,
    )
    event_hash = compute_event_hash(
        event_type=event_type,
        actor_user_id=None,
        resource_type=None,
        resource_id=None,
        payload_json=payload,
        request_id=None,
        previous_hash=previous_hash,
        event_id=event_id,
        organisation_id=org_id,
        created_at=stored_created_at.isoformat(),
    )
    session.add(event)
    await session.flush()
    return event, event_hash


async def _seed_valid_chain(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    timestamps: tuple[datetime, ...],
) -> list[AuditEvent]:
    prev: str | None = None
    events: list[AuditEvent] = []
    last_hash = ""
    for index, ts in enumerate(timestamps):
        event, last_hash = await _append_chained_event(
            session,
            org_id,
            event_type=f"run.event_{index}",
            created_at=ts,
            previous_hash=prev,
        )
        events.append(event)
        prev = last_hash
    session.add(
        AuditChainHead(
            id=uuid.uuid4(),
            organisation_id=org_id,
            last_event_hash=last_hash,
            last_event_id=events[-1].id,
            event_count=len(events),
        )
    )
    await session.flush()
    return events


async def _seed_broken_chain(session: AsyncSession, org_id: uuid.UUID, *, created_at: datetime) -> None:
    first, first_hash = await _append_chained_event(
        session,
        org_id,
        event_type="run.completed",
        created_at=created_at - timedelta(minutes=5),
        previous_hash=None,
    )
    second = AuditEvent(
        id=uuid.uuid4(),
        organisation_id=org_id,
        event_type="run.started",
        payload_json={},
        previous_hash="tampered-previous-hash",
        created_at=created_at.replace(tzinfo=None),
    )
    session.add(second)
    await session.flush()
    session.add(
        AuditChainHead(
            id=uuid.uuid4(),
            organisation_id=org_id,
            last_event_hash=first_hash,
            last_event_id=first.id,
            event_count=2,
        )
    )
    await session.flush()


class TestEvaluateChainContinuity:
    async def test_chain_continuity_reports_verified_for_intact_recent_chain(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "verified")
        first = _NOW - timedelta(hours=3)
        last = _NOW - timedelta(minutes=10)
        await _seed_valid_chain(session, org_id, timestamps=(first, last))
        await _make_run(session, org_id, status="running")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_VERIFIED
        assert continuity["last_verified_at"] == _NOW.isoformat()
        assert continuity["last_event_at"] == last.isoformat()
        assert continuity["continuous_since"] == first.isoformat()
        assert continuity["gap"] is None
        assert continuity["reason"] is None
        assert continuity["expected_activity"]["active_runs"] == 1
        assert continuity["expected_activity"]["gap_threshold_minutes"] == DEFAULT_GAP_THRESHOLD_MINUTES

    async def test_chain_continuity_flags_lapse_when_active_runs_have_no_recent_events(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "lapse")
        last = _NOW - timedelta(hours=2)
        await _seed_valid_chain(session, org_id, timestamps=(last - timedelta(hours=1), last))
        await _make_run(session, org_id, status="running")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_LAPSE_DETECTED
        assert continuity["continuous_since"] is None
        gap = continuity["gap"]
        assert gap is not None
        assert gap["started_at"] == last.isoformat()
        assert gap["ended_at"] == _NOW.isoformat()
        assert "no new audit events" in gap["reason"]
        assert continuity["reason"] == gap["reason"]

    async def test_chain_continuity_does_not_flag_stale_events_without_active_runs(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "idle")
        last = _NOW - timedelta(hours=2)
        await _seed_valid_chain(session, org_id, timestamps=(last,))
        await _make_run(session, org_id, status="complete")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_VERIFIED
        assert continuity["gap"] is None
        assert continuity["expected_activity"]["active_runs"] == 0

    async def test_chain_continuity_flags_broken_chain_on_hash_mismatch(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "broken")
        await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_BROKEN_CHAIN
        assert continuity["continuous_since"] is None
        gap = continuity["gap"]
        assert gap is not None
        assert "tampered-previous-hash" in gap["reason"]
        assert continuity["reason"] == gap["reason"]

    async def test_chain_continuity_flags_a_persistent_head_count_mismatch_as_broken(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "persistent-count-mismatch")
        await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))
        head = (await session.execute(select(AuditChainHead).where(AuditChainHead.organisation_id == org_id))).scalar_one()
        head.event_count = 99
        await session.flush()

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_BROKEN_CHAIN
        assert continuity["last_verified_at"] == _NOW.isoformat()
        assert continuity["gap"] is not None

    async def test_chain_continuity_flags_a_tampered_newest_event_as_broken(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "tampered-newest")
        events = await _seed_valid_chain(
            session,
            org_id,
            timestamps=(_NOW - timedelta(minutes=15), _NOW - timedelta(minutes=10)),
        )
        await session.execute(update(AuditEvent).where(AuditEvent.id == events[-1].id).values(payload_json={"tampered": True}))
        await session.flush()

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_BROKEN_CHAIN
        assert continuity["gap"] is not None

    async def test_chain_continuity_reports_unverified_for_an_empty_chain(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "empty")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_UNVERIFIED
        assert continuity["last_verified_at"] is None
        assert continuity["last_event_at"] is None
        assert continuity["continuous_since"] is None
        assert continuity["gap"] is None
        assert "no audit events" in str(continuity["reason"])

    async def test_chain_continuity_reports_unverified_when_verification_is_truncated(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "truncated")
        await _seed_valid_chain(
            session,
            org_id,
            timestamps=(_NOW - timedelta(minutes=30), _NOW - timedelta(minutes=10)),
        )

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW, max_events=1)

        assert continuity["status"] == STATUS_UNVERIFIED
        assert continuity["last_verified_at"] is None
        assert continuity["continuous_since"] is None
        assert continuity["gap"] is None
        assert "truncated" in str(continuity["reason"])

    async def test_chain_continuity_still_flags_a_lapse_when_verification_is_truncated(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "truncated-lapse")
        await _seed_valid_chain(
            session,
            org_id,
            timestamps=(_NOW - timedelta(hours=2), _NOW - timedelta(hours=2) + timedelta(minutes=1)),
        )
        await _make_run(session, org_id, status="running")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW, max_events=1)

        assert continuity["status"] == STATUS_LAPSE_DETECTED
        assert continuity["gap"] is not None
        assert "no new audit events" in str(continuity["reason"])

    async def test_chain_continuity_treats_a_truncated_count_mismatch_as_unverified(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "truncated-count-mismatch")
        await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        continuity = await evaluate_chain_continuity(
            session,
            org_id,
            now=_NOW,
            verify_result={
                "valid": False,
                "total_events": 5,
                "truncated": True,
                "first_gap_index": None,
                "chain_head_match": False,
                "chain_count_mismatch": True,
                "detail": None,
            },
        )

        assert continuity["status"] == STATUS_UNVERIFIED

    async def test_chain_continuity_treats_an_inconclusive_verification_as_unverified(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "inconclusive")
        await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        continuity = await evaluate_chain_continuity(
            session,
            org_id,
            now=_NOW,
            verify_result={
                "valid": False,
                "total_events": 2,
                "truncated": False,
                "first_gap_index": None,
                "chain_head_match": False,
                "chain_count_mismatch": True,
                "detail": None,
                "inconclusive": True,
            },
        )

        assert continuity["status"] == STATUS_UNVERIFIED
        assert continuity["last_verified_at"] is None
        assert continuity["gap"] is None
        assert "inconclusive" in str(continuity["reason"])

    async def test_chain_continuity_uses_env_gap_threshold(
        self,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES", "15")
        org_id = await _make_org(session, "env-threshold")
        await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=20),))
        await _make_run(session, org_id, status="running")

        continuity = await evaluate_chain_continuity(session, org_id, now=_NOW)

        assert continuity["status"] == STATUS_LAPSE_DETECTED
        assert continuity["expected_activity"]["gap_threshold_minutes"] == 15

    def test_resolve_gap_threshold_minutes_ignores_invalid_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES", "not-a-number")

        assert resolve_gap_threshold_minutes() == DEFAULT_GAP_THRESHOLD_MINUTES

    def test_resolve_gap_threshold_minutes_rejects_a_non_positive_explicit_value(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            resolve_gap_threshold_minutes(0)


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


class _RecordingNotifier:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[uuid.UUID, str, dict[str, Any]]] = []
        self.fail = fail

    async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
        if self.fail:
            raise RuntimeError("notify exploded")
        self.calls.append((org_id, event_type, payload))
        return []


class TestContinuityAlertSweep:
    async def test_alert_sweep_dispatches_once_and_dedups_with_redis(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Alert Org", slug="alert-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        redis = _FakeRedis()
        notifier = _RecordingNotifier()

        first = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
            org_ids=[org_id],
        )
        second = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW + timedelta(minutes=1),
            org_ids=[org_id],
        )

        assert first["alerts"] == 1
        assert first["dispatched"] == 1
        assert second["alerts"] == 0
        assert len(notifier.calls) == 1
        dispatched_org, event_type, payload = notifier.calls[0]
        assert dispatched_org == org_id
        assert event_type == EVENT_AUDIT_CHAIN_LAPSE
        assert payload["status"] == STATUS_BROKEN_CHAIN
        assert "tampered-previous-hash" in payload["reason"]
        assert audit_chain_state_key(org_id) in redis.store

    async def test_alert_sweep_retries_when_notifier_fails(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Retry Org", slug="retry-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        redis = _FakeRedis()
        failing = _RecordingNotifier(fail=True)
        first = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=failing,
            now=_NOW,
            org_ids=[org_id],
        )
        assert first["notify_failed"] == 1
        assert audit_chain_state_key(org_id) not in redis.store

        recovering = _RecordingNotifier()
        second = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=recovering,
            now=_NOW + timedelta(minutes=1),
            org_ids=[org_id],
        )
        assert second["dispatched"] == 1
        assert len(recovering.calls) == 1

    async def test_alert_sweep_clears_state_when_chain_verified(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Clear Org", slug="clear-org"))
            await session.flush()
            await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        redis = _FakeRedis()
        key = audit_chain_state_key(org_id)
        redis.store[key] = '{"status":"broken_chain"}'
        notifier = _RecordingNotifier()

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["cleared"] == 1
        assert not notifier.calls
        assert key not in redis.store

    async def test_alert_sweep_discovers_an_org_with_events_but_no_chain_head(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="No Head Org", slug="no-head-org"))
            await session.flush()
            await _append_chained_event(
                session,
                org_id,
                event_type="run.started",
                created_at=_NOW - timedelta(minutes=10),
                previous_hash=None,
            )

        redis = _FakeRedis()
        notifier = _RecordingNotifier()
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
            org_ids=None,
        )

        assert result["orgs_evaluated"] == 1
        assert result["alerts"] == 1
        assert len(notifier.calls) == 1
        assert notifier.calls[0][2]["status"] == STATUS_BROKEN_CHAIN

    async def test_alert_sweep_skips_without_redis(self, factory: async_sessionmaker[AsyncSession]) -> None:
        notifier = _RecordingNotifier()

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=None,
            notifier=notifier,
            now=_NOW,
            org_ids=[],
        )

        assert result["state_unavailable"] == 1
        assert not notifier.calls

    async def test_alert_sweep_discovers_orgs_with_chain_heads(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Discovery Org", slug="discovery-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        redis = _FakeRedis()
        notifier = _RecordingNotifier()
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
        )

        assert result["orgs_evaluated"] >= 1
        assert result["alerts"] == 1


def test_build_lapse_payload_fills_every_template_key() -> None:
    continuity = {
        "status": STATUS_LAPSE_DETECTED,
        "reason": "no new audit events",
        "last_verified_at": _NOW.isoformat(),
        "last_event_at": (_NOW - timedelta(hours=2)).isoformat(),
        "continuous_since": None,
        "gap": {"started_at": (_NOW - timedelta(hours=2)).isoformat(), "ended_at": _NOW.isoformat(), "reason": "gap"},
        "expected_activity": {"active_runs": 2, "gap_threshold_minutes": 60},
    }

    payload = build_lapse_payload(continuity)

    assert payload["status"] == STATUS_LAPSE_DETECTED
    assert payload["active_runs"] == 2
    assert payload["gap_threshold_minutes"] == 60
    assert payload["gap_started_at"] != "unknown"


def test_build_lapse_payload_defaults_missing_fields() -> None:
    payload = build_lapse_payload({})

    assert payload["status"] == STATUS_BROKEN_CHAIN
    assert payload["last_event_at"] == "never"
    assert payload["gap_started_at"] == "unknown"
    assert payload["active_runs"] == 0
    assert payload["gap_threshold_minutes"] == DEFAULT_GAP_THRESHOLD_MINUTES


class _ReadFailingRedis(_FakeRedis):
    async def get(self, key: str) -> str | None:
        raise RuntimeError("redis read down")


class _SetFailingRedis(_FakeRedis):
    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        raise RuntimeError("redis write down")


class _DeleteFailingRedis(_FakeRedis):
    async def delete(self, key: str) -> int:
        raise RuntimeError("redis delete down")


class _RaisingContext:
    async def __aenter__(self) -> Any:
        raise RuntimeError("db down")

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _RaisingFactory:
    def __call__(self) -> _RaisingContext:
        return _RaisingContext()


class TestContinuityFailClosedAndFailureArms:
    async def test_chain_continuity_flags_a_non_truncated_head_or_count_mismatch_as_broken(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "head-mismatch")
        await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        continuity = await evaluate_chain_continuity(
            session,
            org_id,
            now=_NOW,
            verify_result={
                "valid": False,
                "total_events": 1,
                "truncated": False,
                "first_gap_index": None,
                "chain_head_match": False,
                "chain_count_mismatch": False,
                "detail": None,
                "inconclusive": False,
            },
        )

        assert continuity["status"] == STATUS_BROKEN_CHAIN
        assert "integrity failure" in str(continuity["reason"])

    async def test_chain_continuity_fails_closed_on_an_unclassified_verify_failure(self, session: AsyncSession) -> None:
        org_id = await _make_org(session, "unclassified")

        continuity = await evaluate_chain_continuity(
            session,
            org_id,
            now=_NOW,
            verify_result={
                "valid": False,
                "total_events": 2,
                "truncated": False,
                "first_gap_index": None,
                "chain_head_match": None,
                "chain_count_mismatch": None,
                "detail": None,
            },
        )

        assert continuity["status"] == STATUS_BROKEN_CHAIN
        assert "without a classified break" in str(continuity["reason"])

    async def test_alert_sweep_reports_a_discovery_failure(self) -> None:
        notifier = _RecordingNotifier()
        redis = _FakeRedis()
        result = await evaluate_audit_chain_continuity_alerts(
            factory=_RaisingFactory(),  # type: ignore[arg-type]
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
        )

        assert result["read_failed"] == 1
        assert not notifier.calls

    async def test_alert_sweep_counts_an_org_evaluation_failure(self) -> None:
        notifier = _RecordingNotifier()
        redis = _FakeRedis()
        result = await evaluate_audit_chain_continuity_alerts(
            factory=_RaisingFactory(),  # type: ignore[arg-type]
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
            org_ids=[uuid.uuid4()],
        )

        assert result["org_errors"] == 1
        assert result["orgs_evaluated"] == 0

    async def test_alert_sweep_marks_budget_exhausted(
        self,
        factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING", logger="farna.core.audit_logger.continuity"):
            result = await evaluate_audit_chain_continuity_alerts(
                factory=factory,
                redis_client=_FakeRedis(),  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
                org_ids=[uuid.uuid4()],
                budget_seconds=0.0,
            )

        assert result["budget_exhausted"] is True
        assert any("audit_chain_continuity_alerts.budget_exhausted" in message for message in caplog.messages)

    async def test_alert_sweep_handles_a_redis_read_failure(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Read Fail Org", slug="read-fail-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=_ReadFailingRedis(),  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["state_unavailable"] == 1
        assert result["alerts"] == 0

    async def test_alert_sweep_handles_a_redis_write_failure(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Write Fail Org", slug="write-fail-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=_SetFailingRedis(),  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["dispatched"] == 1
        assert result["state_unavailable"] == 1

    async def test_alert_sweep_cooldown_prevents_repeat_notify_after_state_write_failure(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Cooldown Org", slug="cooldown-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        redis = _SetFailingRedis()
        notifier = _RecordingNotifier()
        first = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW,
            org_ids=[org_id],
        )
        second = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=notifier,
            now=_NOW + timedelta(minutes=1),
            org_ids=[org_id],
        )

        assert first["dispatched"] == 1
        assert second["dispatched"] == 0
        assert second["cooldown_suppressed"] == 1
        assert len(notifier.calls) == 1

    async def test_alert_sweep_handles_a_redis_delete_failure(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Delete Fail Org", slug="delete-fail-org"))
            await session.flush()
            await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        redis = _DeleteFailingRedis()
        redis.store[audit_chain_state_key(org_id)] = '{"status":"broken_chain"}'
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["cleared"] == 0
        assert result["state_unavailable"] == 1


def test_cooldown_helpers_expire_and_bound_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    org_first = uuid.uuid4()
    org_second = uuid.uuid4()
    assert continuity_module._cooldown_active(uuid.uuid4(), 0.0) is False

    stale_org = uuid.uuid4()
    continuity_module._state_write_cooldowns[stale_org] = 50.0
    continuity_module._record_state_write_failure(org_first, 100.0)
    assert stale_org not in continuity_module._state_write_cooldowns
    assert continuity_module._cooldown_active(org_first, 150.0) is True
    assert continuity_module._cooldown_active(org_first, 500.0) is False
    assert org_first not in continuity_module._state_write_cooldowns

    continuity_module._record_state_write_failure(org_first, 100.0)
    continuity_module._record_state_write_failure(org_second, 101.0)
    assert continuity_module._cooldown_active(org_first, 150.0) is True
    assert continuity_module._cooldown_active(org_second, 150.0) is True

    monkeypatch.setattr(continuity_module, "_STATE_WRITE_COOLDOWN_MAX_ORGS", 1)
    org_third = uuid.uuid4()
    continuity_module._record_state_write_failure(org_third, 102.0)
    assert continuity_module._state_write_cooldowns == {org_third: 402.0}


def test_resolve_gap_threshold_minutes_returns_an_explicit_positive_value() -> None:
    assert resolve_gap_threshold_minutes(15) == 15


def test_resolve_gap_threshold_minutes_ignores_a_non_positive_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES", "0")

    assert resolve_gap_threshold_minutes() == DEFAULT_GAP_THRESHOLD_MINUTES


def test_resolve_gap_threshold_minutes_defaults_when_env_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_AUDIT_CHAIN_GAP_MINUTES", raising=False)

    assert resolve_gap_threshold_minutes() == DEFAULT_GAP_THRESHOLD_MINUTES


class _TimeoutNotifier:
    async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
        raise TimeoutError("notify timeout")


class _CancellingNotifier:
    async def dispatch_event(self, org_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> list[Any]:
        raise asyncio.CancelledError


class _CancelReadRedis(_FakeRedis):
    async def get(self, key: str) -> str | None:
        raise asyncio.CancelledError


class _CancelSetRedis(_FakeRedis):
    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        raise asyncio.CancelledError


class _CancelDeleteRedis(_FakeRedis):
    async def delete(self, key: str) -> int:
        raise asyncio.CancelledError


class _CancellingContext:
    async def __aenter__(self) -> Any:
        raise asyncio.CancelledError

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _CancellingFactory:
    def __call__(self) -> _CancellingContext:
        return _CancellingContext()


class _SlowContext:
    async def __aenter__(self) -> Any:
        await asyncio.sleep(1)
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _SlowFactory:
    def __call__(self) -> _SlowContext:
        return _SlowContext()


class TestContinuityAlertSweepEdgeArms:
    async def test_alert_sweep_handles_a_notifier_timeout(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Timeout Org", slug="timeout-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        redis = _FakeRedis()
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=_TimeoutNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["notify_failed"] == 1
        assert audit_chain_state_key(org_id) not in redis.store

    async def test_alert_sweep_propagates_cancellation_from_the_notifier(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Cancel Notify Org", slug="cancel-notify-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=factory,
                redis_client=_FakeRedis(),  # type: ignore[arg-type]
                notifier=_CancellingNotifier(),
                now=_NOW,
                org_ids=[org_id],
            )

    async def test_alert_sweep_propagates_cancellation_from_a_redis_read(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Cancel Read Org", slug="cancel-read-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=factory,
                redis_client=_CancelReadRedis(),  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
                org_ids=[org_id],
            )

    async def test_alert_sweep_propagates_cancellation_from_a_redis_write(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Cancel Write Org", slug="cancel-write-org"))
            await session.flush()
            await _seed_broken_chain(session, org_id, created_at=_NOW - timedelta(minutes=5))

        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=factory,
                redis_client=_CancelSetRedis(),  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
                org_ids=[org_id],
            )

    async def test_alert_sweep_propagates_cancellation_from_a_redis_delete(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Cancel Delete Org", slug="cancel-delete-org"))
            await session.flush()
            await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        redis = _CancelDeleteRedis()
        redis.store[audit_chain_state_key(org_id)] = '{"status":"broken_chain"}'
        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=factory,
                redis_client=redis,  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
                org_ids=[org_id],
            )

    async def test_alert_sweep_propagates_cancellation_from_discovery(self) -> None:
        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=_CancellingFactory(),  # type: ignore[arg-type]
                redis_client=_FakeRedis(),  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
            )

    async def test_alert_sweep_propagates_cancellation_from_org_evaluation(self) -> None:
        with pytest.raises(asyncio.CancelledError):
            await evaluate_audit_chain_continuity_alerts(
                factory=_CancellingFactory(),  # type: ignore[arg-type]
                redis_client=_FakeRedis(),  # type: ignore[arg-type]
                notifier=_RecordingNotifier(),
                now=_NOW,
                org_ids=[uuid.uuid4()],
            )

    async def test_alert_sweep_enforces_a_hard_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(continuity_module, "_HARD_TIMEOUT_SLACK_SECONDS", 0.01)
        result = await evaluate_audit_chain_continuity_alerts(
            factory=_SlowFactory(),  # type: ignore[arg-type]
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[uuid.uuid4()],
            budget_seconds=0.05,
        )

        assert result["budget_exhausted"] is True

    async def test_alert_sweep_holds_for_an_unverified_org(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Head Only Org", slug="head-only-org"))
            await session.flush()
            session.add(
                AuditChainHead(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    last_event_hash="",
                    last_event_id=None,
                    event_count=0,
                )
            )
            await session.flush()

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["orgs_evaluated"] == 1
        assert result["alerts"] == 0
        assert result["cleared"] == 0

    async def test_alert_sweep_keeps_state_when_an_unverified_chain_has_no_gap(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Kept Head Org", slug="kept-head-org"))
            await session.flush()
            session.add(
                AuditChainHead(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    last_event_hash="",
                    last_event_id=None,
                    event_count=0,
                )
            )
            await session.flush()

        redis = _FakeRedis()
        key = audit_chain_state_key(org_id)
        redis.store[key] = '{"status":"lapse_detected"}'
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["cleared"] == 0
        assert key in redis.store

    async def test_alert_sweep_keeps_a_broken_chain_alert_open_while_unverified(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Broken Kept Org", slug="broken-kept-org"))
            await session.flush()
            session.add(
                AuditChainHead(
                    id=uuid.uuid4(),
                    organisation_id=org_id,
                    last_event_hash="",
                    last_event_id=None,
                    event_count=0,
                )
            )
            await session.flush()

        redis = _FakeRedis()
        key = audit_chain_state_key(org_id)
        redis.store[key] = '{"status":"broken_chain"}'
        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=redis,  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["cleared"] == 0
        assert key in redis.store

    async def test_alert_sweep_holds_for_a_verified_org_without_open_state(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        org_id = uuid.uuid4()
        async with factory() as session, session.begin():
            session.add(Organisation(id=org_id, name="Healthy No State Org", slug="healthy-no-state-org"))
            await session.flush()
            await _seed_valid_chain(session, org_id, timestamps=(_NOW - timedelta(minutes=10),))

        result = await evaluate_audit_chain_continuity_alerts(
            factory=factory,
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
            notifier=_RecordingNotifier(),
            now=_NOW,
            org_ids=[org_id],
        )

        assert result["orgs_evaluated"] == 1
        assert result["alerts"] == 0
        assert result["cleared"] == 0
