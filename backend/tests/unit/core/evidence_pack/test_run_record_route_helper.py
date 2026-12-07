"""Unit tests for the evidence-pack run-record loader (FAR-2814).

Hermetic: the route's session factory and RLS setter are stubbed, so the helper
that reads the run row and turns it into a signed ``extra_files`` entry is
exercised without a database (the end-to-end proof lives in
``tests/integration/test_evidence_pack_run_record_e2e.py``).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from farna.api.routes import audit as audit_route
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")


class _FakeBegin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, run: Any) -> None:
        self._run = run

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _FakeBegin:
        return _FakeBegin()

    async def get(self, _model: object, _run_id: object) -> Any:
        return self._run


class _FakeFactory:
    def __init__(self, run: Any) -> None:
        self._run = run

    def __call__(self) -> _FakeSession:
        return _FakeSession(self._run)


def _run(*, organisation_id: uuid.UUID = ORG) -> SimpleNamespace:
    return SimpleNamespace(
        id=RUN_ID,
        organisation_id=organisation_id,
        run_number=1,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        execution_origin=None,
        status="complete",
        created_at=None,
        started_at=None,
        completed_at=None,
        error_code=None,
        error_detail=None,
        work_intact=True,
        total_cost_usd=None,
        total_tokens=None,
        owner_team_id=None,
        run_classification={"value": "delivered"},
    )


async def _call(run: Any) -> dict[str, bytes]:
    with (
        patch.object(audit_route, "_audit_session_factory", return_value=_FakeFactory(run)),
        patch.object(audit_route, "apply_background_grant", new=AsyncMock()),
    ):
        return await audit_route._build_run_record_extra_files(MagicMock(), ORG, RUN_ID)


class TestBuildRunRecordExtraFiles:
    async def test_returns_the_run_record_as_the_signed_extra_file(self) -> None:
        extra = await _call(_run())

        assert list(extra) == [RUN_RECORD_FILE]
        record = json.loads(extra[RUN_RECORD_FILE])
        assert record["run_id"] == str(RUN_ID)
        assert record["status"] == "complete"
        assert record["run_classification"]["value"] == "delivered"

    async def test_missing_run_is_a_404_not_a_silent_empty_record(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await _call(None)

        assert exc_info.value.status_code == 404
        assert str(RUN_ID) in str(exc_info.value.detail)

    async def test_cross_org_run_is_a_404(self) -> None:
        other_org = uuid.UUID("00000000-0000-0000-0000-0000000000ff")

        with pytest.raises(HTTPException) as exc_info:
            await _call(_run(organisation_id=other_org))

        assert exc_info.value.status_code == 404
