"""Unit tests for manual-run onboarding idempotency helpers (FAR-3568)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from farna.db.crud import run as run_crud

_ORG = uuid.UUID("00000000-0000-0000-0000-00000000a001")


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
    result.scalar_one_or_none = MagicMock(return_value=scalar_one_or_none)
    scalars = MagicMock()
    scalars.all.return_value = rows or []
    result.scalars = MagicMock(return_value=scalars)
    return result


def test_read_onboarding_source_cleans_valid_manual_fields() -> None:
    cleaned = run_crud._read_onboarding_source(
        {
            "_onboarding_source": {
                "provider": " github ",
                "repository": "org/repo",
                "ref": "main",
                "commit_sha": "abc123",
                "unexpected": "dropped",
                "too_long": "x" * 600,
            }
        },
        trigger_type="manual",
    )

    assert cleaned == {
        "provider": "github",
        "repository": "org/repo",
        "ref": "main",
        "commit_sha": "abc123",
    }


def test_read_onboarding_source_rejects_non_manual_and_bad_shapes() -> None:
    payload = {"_onboarding_source": {"ref": "main", "commit_sha": "abc"}}

    assert run_crud._read_onboarding_source(payload, trigger_type="webhook") is None
    assert run_crud._read_onboarding_source({"_onboarding_source": "bad"}, trigger_type="manual") is None
    assert run_crud._read_onboarding_source({"_onboarding_source": {"ref": "x" * 513}}, trigger_type="manual") is None


async def test_acquire_idempotency_lock_is_a_noop_on_sqlite() -> None:
    session = _session("sqlite")

    await run_crud.acquire_onboarding_idempotency_lock(session, org_id=_ORG, idempotency_key="key-1")

    session.execute.assert_not_awaited()


async def test_acquire_idempotency_lock_takes_postgres_advisory_lock() -> None:
    session = _session("postgresql")
    session.execute = AsyncMock(return_value=MagicMock())

    await run_crud.acquire_onboarding_idempotency_lock(session, org_id=_ORG, idempotency_key="key-1")

    session.execute.assert_awaited_once()
    args = session.execute.await_args
    assert "pg_advisory_xact_lock" in str(args.args[0])
    assert args.args[1]["lock_name"] == f"onboarding_run:{_ORG}:key-1"


async def test_find_run_uses_postgres_jsonb_lookup() -> None:
    session = _session("postgresql")
    expected = SimpleNamespace(id=uuid.uuid4())
    session.execute = AsyncMock(return_value=_result(scalar_one_or_none=expected))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, idempotency_key="key-1")

    assert found is expected
    session.execute.assert_awaited_once()


async def test_find_run_scans_candidates_on_sqlite_in_creation_order() -> None:
    session = _session("sqlite")
    older = SimpleNamespace(input_payload={run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-1"})
    newer = SimpleNamespace(input_payload={"spec": "no key"})
    malformed = SimpleNamespace(input_payload="not-a-mapping")
    session.execute = AsyncMock(return_value=_result(rows=[newer, malformed, older]))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, idempotency_key="key-1")

    assert found is older
    session.execute.assert_awaited_once()


async def test_find_run_scans_candidates_on_sqlite_returns_none_when_absent() -> None:
    session = _session("sqlite")
    session.execute = AsyncMock(return_value=_result(rows=[SimpleNamespace(input_payload={"spec": "other"})]))

    found = await run_crud.find_run_by_onboarding_idempotency_key(session, org_id=_ORG, idempotency_key="key-1")

    assert found is None


async def test_stamp_onboarding_idempotency_key_updates_payload_and_hash() -> None:
    session = _session("sqlite")
    run = SimpleNamespace(input_payload={"spec": "do it"}, input_hash="old")

    await run_crud.stamp_onboarding_idempotency_key(session, run, "key-1")

    assert run.input_payload == {"spec": "do it", run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-1"}
    assert run.input_hash == run_crud._input_hash(run.input_payload)
    assert run.input_hash != "old"
    session.flush.assert_awaited_once()


async def test_stamp_onboarding_idempotency_key_handles_non_mapping_payload() -> None:
    session = _session("sqlite")
    run = SimpleNamespace(input_payload=None, input_hash="old")

    await run_crud.stamp_onboarding_idempotency_key(session, run, "key-2")

    assert run.input_payload == {run_crud.ONBOARDING_IDEMPOTENCY_KEY_FIELD: "key-2"}


async def test_snapshot_version_reads_integer_version_and_rejects_other_shapes() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_result(scalar_one_or_none=4), _result(scalar_one_or_none="bad")])

    assert await run_crud._snapshot_version(session, uuid.uuid4()) == 4
    assert await run_crud._snapshot_version(session, uuid.uuid4()) is None
