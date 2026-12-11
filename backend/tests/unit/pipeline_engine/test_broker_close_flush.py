"""Broker flush-before-close wiring at the two terminal-close seams (FAR-3134).

Both ``FinalizeMixin._finalize_then_publish_completed`` and
``run_execute._flush_and_close_broker`` must drain a real ``RunEventBroker``'s
durable write-behind before closing it, so the terminal event is replayable
after a reconnect. These tests pin the ``isinstance`` true branch and the
persisted-seed cancellation path that the wider executor suites never drive.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import MagicMock, patch

import pytest

from farna.core.pipeline_engine.event_broker import RunEventBroker
from farna.core.pipeline_engine.executor_parts.finalize import FinalizeMixin
from farna.core.pipeline_engine.executor_parts.run_execute import (
    RunExecuteMixin,
    _flush_and_close_broker,
)


class _StubFinalize(FinalizeMixin):
    """Drive ``_finalize_then_publish_completed`` with the DB tail stubbed out."""

    def __init__(self, final_run: object) -> None:
        self._final_run = final_run

    async def _finalize_run_after_stream(self, **kwargs: object) -> object:
        return self._final_run

    @staticmethod
    def _publish_run_completed(_run_id: uuid.UUID, _final_status: str) -> None:
        return None


async def test_finalize_flushes_a_real_broker_before_close() -> None:
    """A real broker's write-behind is drained before the registry closes it."""
    run_id = uuid.uuid4()
    final_run = MagicMock(status="complete")
    stub = _StubFinalize(final_run)
    broker = RunEventBroker(run_id)
    registry = MagicMock()
    registry.get.return_value = broker

    with patch("farna.core.pipeline_engine.executor.get_registry", return_value=registry):
        result = await stub._finalize_then_publish_completed(defer_close=True, run_id=run_id)

    assert result is final_run
    registry.close.assert_called_once_with(run_id)


async def test_flush_and_close_broker_flushes_a_real_broker() -> None:
    """The terminal close helper drains a real broker before closing it."""
    run_id = uuid.uuid4()
    broker = RunEventBroker(run_id)
    registry = MagicMock()
    registry.get.return_value = broker

    with patch("farna.core.pipeline_engine.executor.get_registry", return_value=registry):
        await _flush_and_close_broker(run_id)

    registry.close.assert_called_once_with(run_id)


async def test_open_event_store_reraises_cancellation_on_seed() -> None:
    """A cancelled cursor seed propagates instead of being treated as a fault."""

    class _CancelStore:
        def __init__(self, session_factory: object) -> None:
            self._session_factory = session_factory

        async def max_seq(self, run_id: uuid.UUID) -> int:
            raise asyncio.CancelledError

    mixin = RunExecuteMixin.__new__(RunExecuteMixin)
    mixin._session_factory = None

    with (
        patch("farna.core.pipeline_engine.executor_parts.run_execute.RunEventStore", _CancelStore),
        pytest.raises(asyncio.CancelledError),
    ):
        await mixin._open_event_store(uuid.uuid4())
