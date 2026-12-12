"""FAR-3190: unit tests for the bounded, best-effort expiry-evidence re-drive hook.

``cron_helpers._redrive_pending_expiry_evidence`` is the seam the dispatcher
reconcile tick calls at its very end. These tests pin its contract WITHOUT a
database:

* it drives ``record_pending_expiry_evidence`` ONCE PER ORG, with the injectable
  session factory the caller already holds (never a fresh real engine);
* an empty org list or a non-positive budget is a no-op;
* a per-org failure is logged and the loop CONTINUES to the next org (one bad
  org cannot starve the rest, and it never raises out of the tick);
* a hard budget timeout is logged and swallowed (a re-drive timeout can never
  turn a completed tick into a timed-out one);
* a ``CancelledError`` (the tick itself being torn down) always propagates.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core import cron_helpers as ch

_ORG_A = uuid.uuid4()
_ORG_B = uuid.uuid4()


async def test_empty_org_list_is_a_noop() -> None:
    record = AsyncMock()
    with patch.object(ch, "record_pending_expiry_evidence", record):
        await ch._redrive_pending_expiry_evidence(MagicMock(), [], budget_seconds=5.0)
    record.assert_not_awaited()


async def test_non_positive_budget_is_a_noop() -> None:
    record = AsyncMock()
    with patch.object(ch, "record_pending_expiry_evidence", record):
        await ch._redrive_pending_expiry_evidence(MagicMock(), [_ORG_A], budget_seconds=0)
    record.assert_not_awaited()


async def test_drives_one_call_per_org_with_the_injected_factory() -> None:
    """The re-drive uses the caller's factory and calls once per org, in order."""
    factory = MagicMock()
    record = AsyncMock(return_value=0)
    with patch.object(ch, "record_pending_expiry_evidence", record):
        await ch._redrive_pending_expiry_evidence(factory, [_ORG_A, _ORG_B], budget_seconds=5.0)

    assert record.await_count == 2
    assert record.await_args_list[0].args == (factory, _ORG_A)
    assert record.await_args_list[1].args == (factory, _ORG_B)


async def test_per_org_failure_is_logged_and_the_loop_continues(caplog: pytest.LogCaptureFixture) -> None:
    """One org raising is logged and swallowed; the next org is still driven."""
    record = AsyncMock(side_effect=[RuntimeError("boom"), 0])
    with (
        patch.object(ch, "record_pending_expiry_evidence", record),
        caplog.at_level(logging.WARNING),
    ):
        await ch._redrive_pending_expiry_evidence(MagicMock(), [_ORG_A, _ORG_B], budget_seconds=5.0)

    assert record.await_count == 2
    assert any("review_expiry_redrive_failed" in record_.message for record_ in caplog.records)


async def test_budget_timeout_is_logged_and_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    """A budget hit is logged and never escapes -- it cannot fail the tick."""

    async def _hang(_factory: object, _org_id: uuid.UUID) -> int:
        # Deliberate hang-simulation for the timeout arm: never completes, so the
        # hard budget fires and cancels it (the sanctioned timeout-test idiom).
        await asyncio.Event().wait()
        return 0

    with (
        patch.object(ch, "record_pending_expiry_evidence", _hang),
        caplog.at_level(logging.WARNING),
    ):
        # Must return normally, not raise.
        await ch._redrive_pending_expiry_evidence(MagicMock(), [_ORG_A], budget_seconds=0.01)

    assert any("review_expiry_redrive_budget_exhausted" in record.message for record in caplog.records)


async def test_cancelled_error_propagates() -> None:
    """A CancelledError (the tick torn down) is never swallowed."""
    record = AsyncMock(side_effect=asyncio.CancelledError)
    with patch.object(ch, "record_pending_expiry_evidence", record), pytest.raises(asyncio.CancelledError):
        await ch._redrive_pending_expiry_evidence(MagicMock(), [_ORG_A], budget_seconds=5.0)
