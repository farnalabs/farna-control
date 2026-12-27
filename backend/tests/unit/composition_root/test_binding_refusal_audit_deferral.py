"""Unit proofs for deferred capability-refusal audit emission semantics.

The mint-refusal audit is queued on the caller session and emitted only after
the caller's outermost transaction ends, so a caller-held audit-chain row lock
(``guardrail.skipped``) or rollback can never drop it. These tests pin the
queue/flush branches without needing a full run-creation fixture.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import farna.composition_root.binding_validation as binding_validation
from farna.composition_root.binding_validation import (
    _PENDING_AUDITS_KEY,
    _DeferredRefusalAudit,
    defer_capability_binding_refusal_audit,
    drain_pending_capability_refusal_audits,
)
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, BindingDecision, BindingRefusedError

_ORG = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_PIPELINE = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
_SNAPSHOT = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
_LOG_KEY_PREFIX = "run.binding_capability_refused"


def _refusal_error() -> BindingRefusedError:
    decision = BindingDecision(
        port="tracker",
        eligible=False,
        refusal_code=REFUSAL_MISSING_REQUIRED_CAPABILITY,
        missing_required=("ticket.read",),
        capability_deltas=(),
        available_capabilities=frozenset(),
    )
    return BindingRefusedError(decision, adapter_identity="linear")


def _defer(session: Any) -> None:
    defer_capability_binding_refusal_audit(
        session,
        org_id=_ORG,
        pipeline_id=_PIPELINE,
        snapshot_id=_SNAPSHOT,
        trigger_type="manual",
        error=_refusal_error(),
    )


def _audit_item() -> _DeferredRefusalAudit:
    return _DeferredRefusalAudit(org_id=_ORG, pipeline_id=_PIPELINE, payload_json={"trigger_type": "manual"})


async def test_defer_without_open_transaction_emits_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    append = AsyncMock(return_value=True)
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    try:
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        async with maker() as session:
            assert not session.in_transaction()
            _defer(session)
            await drain_pending_capability_refusal_audits()
        append.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_defer_waits_for_root_transaction_and_flushes_on_rollback(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    append = AsyncMock(return_value=True)
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'defer.db'}", echo=False)
    try:
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            await session.begin()
            async with session.begin_nested():
                _defer(session)
            # The nested savepoint ended while the root transaction is open:
            # the pending audit stays queued and nothing is emitted yet.
            assert session.in_transaction()
            assert session.sync_session.info[_PENDING_AUDITS_KEY]
            append.assert_not_awaited()
            _defer(session)
            await session.rollback()
            await drain_pending_capability_refusal_audits()
            # A later transaction end with no pending audit is a no-op flush.
            await session.begin()
            await session.commit()
        assert append.await_count == 2
    finally:
        await engine.dispose()


def test_flush_without_running_loop_logs_error(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="farna.composition_root.binding_validation")
    fake_session = SimpleNamespace(info={_PENDING_AUDITS_KEY: [_audit_item()]})
    binding_validation._flush_deferred_refusal_audits(fake_session)  # type: ignore[arg-type]
    assert f"{_LOG_KEY_PREFIX}.audit_no_running_loop" in caplog.text


async def test_emit_retries_after_false_and_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binding_validation, "CAPABILITY_BINDING_REFUSAL_AUDIT_RETRY_DELAY_SECONDS", 0.0)
    append = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    assert await binding_validation._emit_deferred_refusal_audit(_audit_item()) is True
    assert append.await_count == 2


async def test_emit_exhaustion_logs_error_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(binding_validation, "CAPABILITY_BINDING_REFUSAL_AUDIT_RETRY_DELAY_SECONDS", 0.0)
    append = AsyncMock(return_value=False)
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    caplog.set_level(logging.ERROR, logger="farna.composition_root.binding_validation")
    assert await binding_validation._emit_deferred_refusal_audit(_audit_item()) is False
    assert append.await_count == binding_validation.CAPABILITY_BINDING_REFUSAL_AUDIT_MAX_ATTEMPTS
    assert f"{_LOG_KEY_PREFIX}.audit_lost" in caplog.text


async def test_emit_unexpected_exception_logs_error_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    append = AsyncMock(side_effect=RuntimeError("audit writer exploded"))
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    caplog.set_level(logging.ERROR, logger="farna.composition_root.binding_validation")
    assert await binding_validation._emit_deferred_refusal_audit(_audit_item()) is False
    assert f"{_LOG_KEY_PREFIX}.audit_emit_failed" in caplog.text
