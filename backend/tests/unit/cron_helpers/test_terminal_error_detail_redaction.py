"""Regression tests: terminal error_detail writes scrub credentials (FAR-3421)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from farna.core import cron_helpers as ch
from farna.credential_redaction import SENSITIVE_VALUE_MASK

_SEEDED_CREDENTIAL = "ghp_" + ("a" * 40)


class _NodelessSession:
    def __init__(self, run: Any) -> None:
        self._run = run

    async def get(self, model: Any, pk: Any) -> Any:
        return self._run


@pytest.mark.asyncio
async def test_fail_nodeless_run_scrubs_credential_from_error_detail() -> None:
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        pipeline_id=uuid.uuid4(),
        trigger_id=uuid.uuid4(),
        claim_count=1,
        dispatch_phase=_SEEDED_CREDENTIAL,
        dispatch_phase_entered_at=None,
        dispatched_at=now - timedelta(minutes=5),
        started_at=now - timedelta(minutes=10),
        error_code=None,
        error_detail=None,
        completed_at=None,
    )
    session = _NodelessSession(run)
    summary: dict[str, Any] = {"node_started_terminalized": 0, "claimed_but_never_dispatched": 0}

    with patch.object(ch, "_ingest_zombie_error", new_callable=AsyncMock):
        await ch._fail_nodeless_run(session, run.id, uuid.uuid4(), summary)  # type: ignore[arg-type]

    assert run.status == "failed"
    assert run.error_detail is not None
    assert _SEEDED_CREDENTIAL not in run.error_detail
    assert SENSITIVE_VALUE_MASK in run.error_detail
    assert summary["claimed_but_never_dispatched"] == 1


@pytest.mark.asyncio
async def test_terminalize_node_deadline_run_scrubs_credential_from_error_detail() -> None:
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=_SEEDED_CREDENTIAL,
        trigger_id=_SEEDED_CREDENTIAL,
        claim_count=1,
        status="running",
        error_code=None,
        error_detail=None,
        completed_at=None,
        node_deadline_watchdog_fired_count=0,
    )
    session = AsyncMock()
    summary: dict[str, Any] = {"node_deadline_reaped": 0}

    with patch.object(ch, "persist_terminal_triage_marker", new_callable=AsyncMock):
        await ch._terminalize_node_deadline_run(
            session,
            run,
            uuid.uuid4(),
            summary,
            now,
            3300,
            now + timedelta(seconds=3300),
            "10.0s",
        )

    assert run.status == "failed"
    assert run.error_detail is not None
    assert _SEEDED_CREDENTIAL not in run.error_detail
    assert SENSITIVE_VALUE_MASK in run.error_detail
    assert summary["node_deadline_reaped"] == 1
