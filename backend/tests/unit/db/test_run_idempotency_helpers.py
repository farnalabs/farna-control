"""Unit tests for manual-run onboarding idempotency helpers (FAR-3568)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.db.crud import run as run_crud

_ORG = uuid.UUID("00000000-0000-0000-0000-00000000a001")
_ACCOUNT = uuid.UUID("00000000-0000-0000-0000-00000000a002")


def _session(dialect: str) -> AsyncMock:
    session = AsyncMock()
    bind = MagicMock()
    bind.dialect.name = dialect
    session.get_bind = MagicMock(return_value=bind)
    session.flush = AsyncMock()
    return session


def _result(*, scalar_one_or_none: object = None, rows: list[object] | None = None) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar_one_or_none
    scalars = MagicMock()
    scalars.all.return_value = rows or []
    result.scalars = MagicMock(return_value=scalars)
    result.all.return_value = rows or []
    return result


async def test_acquire_idempotency_lock_is_a_noop_on_sqlite() -> None:
    session = _session("sqlite")

    await run_crud.acquire_onboarding_idempotency_lock(session, org_id=_ORG, account_id=_ACCOUNT, idempotency_key="key-1")

    session.execute.assert_not_awaited()


async def test_acquire_idempotency_lock_takes_postgres_advisory_lock() -> None:
    session = _session("postgresql")
    session.execute = AsyncMock(return_value=MagicMock())

    await run_crud.acquire_onboarding_idempotency_lock(session, org_id=_ORG, account_id=_ACCOUNT, idempotency_key="key-1")

    session.execute.assert_awaited_once()
    args = session.execute.await_args
    assert "pg_advisory_xact_lock" in str(args.args[0])
    assert args.args[1]["lock_name"] == f"onboarding_run:{_ORG}:{_ACCOUNT}:key-1"


async def test_find_run_uses_postgres_jsonb_lookup() -> None:
    session = _session("postgresql")
    expected = SimpleNamespace(id=uuid.uuid4())
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=expected))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, account_id=_ACCOUNT, idempotency_key="key-1")

    assert found is expected
    session.execute.assert_awaited_once()
    statement = str(session.execute.await_args.args[0])
    assert "runs.account_id" in statement
    assert "runs.organisation_id" in statement
    assert "runs.trigger_type" in statement
    assert "pipeline_snapshots.config_json" in statement


async def test_find_run_scans_snapshot_configs_on_sqlite_in_creation_order() -> None:
    session = _session("sqlite")
    older = SimpleNamespace(input_payload={"spec": "older"})
    newer = SimpleNamespace(input_payload={"spec": "newer"})
    malformed = SimpleNamespace(input_payload={"spec": "bad"})
    rows = [
        (newer, {run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "other"}),
        (malformed, "not-a-mapping"),
        (older, {run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-1"}),
    ]
    session.execute = AsyncMock(return_value=_result(rows=rows))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, account_id=_ACCOUNT, idempotency_key="key-1")

    assert found is older
    session.execute.assert_awaited_once()
    sqlite_statement = str(session.execute.await_args.args[0])
    assert "runs.account_id" in sqlite_statement
    assert "runs.organisation_id" in sqlite_statement
    assert "runs.trigger_type" in sqlite_statement


async def test_find_run_scans_candidates_on_sqlite_returns_none_when_absent() -> None:
    session = _session("sqlite")
    session.execute = AsyncMock(return_value=_result(rows=[(SimpleNamespace(), {"spec": "other"})]))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, account_id=_ACCOUNT, idempotency_key="key-1")

    assert found is None


async def test_stamp_onboarding_idempotency_key_writes_snapshot_config() -> None:
    session = _session("sqlite")
    snapshot = SimpleNamespace(id=uuid.uuid4(), config_json={"pipeline": "value"})
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=snapshot))
    run = SimpleNamespace(snapshot_id=snapshot.id)

    await run_crud.stamp_onboarding_idempotency_key(session, run, "key-1", "fingerprint-1")

    assert snapshot.config_json == {
        "pipeline": "value",
        run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-1",
        run_crud.ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD: "fingerprint-1",
    }
    session.flush.assert_awaited_once()


async def test_stamp_onboarding_idempotency_key_handles_non_mapping_config() -> None:
    session = _session("sqlite")
    snapshot = SimpleNamespace(id=uuid.uuid4(), config_json="not-a-mapping")
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=snapshot))
    run = SimpleNamespace(snapshot_id=snapshot.id)

    await run_crud.stamp_onboarding_idempotency_key(session, run, "key-2", "fingerprint-2")

    assert snapshot.config_json == {
        run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-2",
        run_crud.ONBOARDING_IDEMPOTENCY_FINGERPRINT_FIELD: "fingerprint-2",
    }


async def test_stamp_onboarding_idempotency_key_refuses_missing_snapshot() -> None:
    session = _session("sqlite")
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=None))
    run = SimpleNamespace(snapshot_id=uuid.uuid4())

    with pytest.raises(RuntimeError, match="run snapshot"):
        await run_crud.stamp_onboarding_idempotency_key(session, run, "key-3", "fingerprint-3")


async def test_snapshot_version_reads_integer_version_and_rejects_other_shapes() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one_or_none=4), _result(scalar_one_or_none="bad")])

    assert await run_crud._snapshot_version(session, uuid.uuid4()) == 4
    assert await run_crud._snapshot_version(session, uuid.uuid4()) is None
