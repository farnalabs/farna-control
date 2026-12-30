"""FAR-3057 — write-time error-code canonicalisation regressions.

Each test drives the real boundary/helper that writes or resolves a run error
code and asserts the canonical dotted value lands where consumers read it (and
the raw exception class survives only in detail).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from farna.core import pipeline_execution as pe
from farna.core.pipeline_engine.classify import matches_benign_signature
from farna.core.pipeline_engine.error_codes import exception_error_code
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.support import _ResumeStreamRequest, _StreamContext, _StreamState
from farna.core.pipeline_engine.sandbox_agent.dispatch import SandboxBindingResolutionError
from farna.core.pipeline_engine.sandbox_agent.entrypoint import SandboxRateLimitedError
from farna.core.pipeline_engine.sandbox_agent.provisioning import SandboxQueueTimeoutError
from farna.core.pipeline_engine.sandbox_errors import (
    SandboxCapacityExceededError,
    SandboxNodeFailedError,
    SandboxTierRefusedError,
)
from farna.core.runtime_provider import StreamingUnsupportedError
from farna.db.models.base import Base
from farna.db.models.run import Run


def _run_row(run_id: uuid.UUID, org_id: uuid.UUID, *, status: str = "pending") -> Run:
    return Run(
        id=run_id,
        organisation_id=org_id,
        pipeline_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        trigger_type="manual",
        status=status,
        run_number=1,
        input_hash="a" * 64,
        langgraph_thread_id=f"thread-{run_id}",
    )


@pytest.fixture
async def sqlite_runs_engine():
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Run.__table__]))
    yield eng
    await eng.dispose()


def test_exception_error_code_uses_the_concrete_sandbox_subclass_code() -> None:
    cases: list[tuple[BaseException, str]] = [
        (SandboxNodeFailedError("no output"), "sandbox.no_output_json"),
        (SandboxBindingResolutionError("binding failed"), "sandbox.binding_resolution"),
        (SandboxCapacityExceededError("org busy"), "capacity.org"),
        (SandboxTierRefusedError("refused"), "sandbox.tier_refused"),
        (SandboxQueueTimeoutError("queue timed out"), "sandbox.queue_timeout"),
        (SandboxRateLimitedError("rate limited"), "sandbox.rate_limited"),
    ]
    for exc, expected in cases:
        assert exception_error_code(exc) == expected


def test_exception_error_code_uses_an_instance_error_code_first() -> None:
    class _PlainError(Exception):
        pass

    exc = _PlainError("boom")
    exc.error_code = "executor_stalled"
    assert exception_error_code(exc) == "agent.stall"

    exc.error_code = "some_unregistered_code"
    assert exception_error_code(exc) == "harness.executor_failed"


def test_exception_error_code_walks_mro_for_unaliased_runtime_provider_subclass() -> None:
    from farna.core.runtime_provider import RuntimeProviderError

    class _UnregisteredProviderError(RuntimeProviderError):
        pass

    assert exception_error_code(_UnregisteredProviderError("provider operation failed")) == "sandbox.spawn"


async def test_update_run_status_persists_canonical_codes(
    sqlite_runs_engine,
) -> None:
    from farna.db.crud.run import update_run_status

    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    factory = async_sessionmaker(sqlite_runs_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(_run_row(run_id, org_id))
        await session.flush()

    async with factory() as session, session.begin():
        updated = await update_run_status(session, run_id, "check_failed", error_code="check_blocked", error_detail="blocked")
    assert updated is not None
    assert updated.error_code == "check.blocked"
    assert updated.error_detail == "blocked"

    async with factory() as session, session.begin():
        updated = await update_run_status(session, run_id, "failed", error_code="DockerError", error_detail="container failed")
    assert updated is not None
    assert updated.error_code == "sandbox.spawn"
    assert updated.error_detail == "DockerError: container failed"

    async with factory() as session, session.begin():
        updated = await update_run_status(session, run_id, "pending", error_code="org_capacity_limited")
    assert updated is not None
    assert updated.error_code == "org_capacity_limited"


async def test_transition_run_canonicalises_the_bound_code() -> None:
    from farna.db.crud.run import transition_run

    captured: list[dict[str, Any]] = []

    class _Result:
        def fetchone(self) -> None:
            return None

    class _Session:
        async def execute(self, _stmt: object, params: dict[str, Any] | None = None) -> _Result:
            captured.append(dict(params or {}))
            return _Result()

    ok = await transition_run(
        _Session(),  # type: ignore[arg-type]
        uuid.uuid4(),
        uuid.uuid4(),
        target_status="failed",
        error_code="executor_stalled",
        error_detail="went silent",
    )
    assert ok is False
    assert captured[0]["error_code"] == "agent.stall"
    assert captured[0]["error_detail"] == "went silent"

    ok = await transition_run(
        _Session(),  # type: ignore[arg-type]
        uuid.uuid4(),
        uuid.uuid4(),
        target_status="failed",
        error_code=None,
        error_detail="no code",
    )
    assert ok is False
    assert captured[1]["error_code"] is None
    assert captured[1]["error_detail"] == "no code"


async def test_cancel_run_canonicalises_its_error_code() -> None:
    from farna.db.crud.run import cancel_run

    captured: list[dict[str, Any]] = []

    class _Result:
        def fetchone(self) -> None:
            return None

    class _Session:
        async def execute(self, _stmt: object, params: dict[str, Any] | None = None) -> _Result:
            captured.append(dict(params or {}))
            return _Result()

    result = await cancel_run(
        _Session(),  # type: ignore[arg-type]
        uuid.uuid4(),
        error_code="check_blocked",
    )
    assert result is None
    assert captured[0]["error_code"] == "check.blocked"

    result = await cancel_run(
        _Session(),  # type: ignore[arg-type]
        uuid.uuid4(),
        error_code="org_capacity_limited",
    )
    assert result is None
    assert captured[1]["error_code"] == "org_capacity_limited"


async def test_fail_run_terminal_writes_canonical_code_and_keeps_raw_class_in_detail() -> None:
    captured: list[dict[str, Any]] = []

    class _Result:
        def fetchone(self) -> None:
            return None

    class _Conn:
        dialect = SimpleNamespace(name="sqlite")

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        def begin(self) -> _Conn:
            return self

        async def execute(self, _stmt: object, params: dict[str, Any] | None = None) -> _Result:
            captured.append(dict(params or {}))
            return _Result()

    class _Engine:
        def connect(self) -> _Conn:
            return _Conn()

    with (
        patch.object(pe, "_bound_hot_runs_row_lock", new=AsyncMock()),
        patch.object(pe, "set_rls_org", new=AsyncMock()),
    ):
        ok = await pe.fail_run_terminal(
            _Engine(),  # type: ignore[arg-type]
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            error_code="DockerError",
            error_detail="container failed",
        )
    assert ok is False
    assert captured[0]["code"] == "sandbox.spawn"
    assert captured[0]["detail"] == "DockerError: container failed"

    with (
        patch.object(pe, "_bound_hot_runs_row_lock", new=AsyncMock()),
        patch.object(pe, "set_rls_org", new=AsyncMock()),
    ):
        ok = await pe.fail_run_terminal(
            _Engine(),  # type: ignore[arg-type]
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            error_code="org_capacity_limited",
            error_detail="capacity marker",
        )
    assert ok is False
    assert captured[1]["code"] == "org_capacity_limited"


async def test_stream_exception_outcome_uses_exception_error_code_for_unaliased_mro_subclass() -> None:
    executor = PipelineExecutor(MagicMock())
    broker = MagicMock()
    state = _StreamState()
    ctx = _StreamContext(
        node_ids=set(),
        guard=None,
        completed_node_outputs=None,
        run_trace_id=None,
        broker=broker,
        run_id=uuid.uuid4(),
        pipeline_id=None,
        org_id=None,
        node_token_budgets=None,
        check_definitions_by_node=None,
        node_type_map=None,
    )
    exc = StreamingUnsupportedError("streaming not supported")
    outcome = await executor._stream_exception_outcome(exc, state=state, ctx=ctx)
    assert outcome[0] == "failed"
    assert outcome[1] == "sandbox.spawn"
    assert outcome[1] == exception_error_code(exc)

    from farna.core.runtime_provider import RuntimeProviderError

    class _UnregisteredProviderError(RuntimeProviderError):
        pass

    unregistered = _UnregisteredProviderError("provider operation failed")
    mro_outcome = await executor._stream_exception_outcome(unregistered, state=state, ctx=ctx)
    assert mro_outcome[0] == "failed"
    assert mro_outcome[1] == "sandbox.spawn"
    assert mro_outcome[1] == exception_error_code(unregistered)


async def test_resume_stream_handle_errors_uses_binding_resolution_code() -> None:
    executor = PipelineExecutor(MagicMock())
    executor._checkpointer_conn_string = "postgresql://fake"
    executor._claim_token = None
    compiled = MagicMock()
    compiled.aupdate_state = AsyncMock(side_effect=SandboxBindingResolutionError("binding failed"))

    @asynccontextmanager
    async def _scope(*_args: object, **_kwargs: object):
        yield MagicMock()

    with (
        patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="k")),
        patch("farna.core.pipeline_engine.executor._checkpointer_scope", new=_scope),
    ):
        result = await executor._resume_stream_and_handle_errors(
            _ResumeStreamRequest(
                compiled=compiled,
                config={},
                node_ids=set(),
                broker=MagicMock(),
                run_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                resume_data={},
                completed_node_outputs={},
                guard=None,
                node_token_budgets={},
                check_defs_by_node={},
                node_type_map={},
                model_backend_hub=None,
            )
        )
    assert result[0] == "failed"
    assert result[1] == "sandbox.binding_resolution"


def test_matches_benign_signature_falls_back_for_unaliased_raw_exception_class() -> None:
    signatures = [{"error_code": "harness.executor_failed", "error_detail_contains": ""}]
    assert matches_benign_signature(signatures, error_code="SomeMysteryError", error_detail="boom")


def test_status_named_markers_without_a_dotted_entry_pass_through() -> None:
    from farna.core.pipeline_engine.error_codes import canonicalize_error_code_for_write

    for marker in ("budget_exceeded", "run_cost_ceiling_exceeded", "org_spend_ceiling_exceeded", "dual_write_failed"):
        assert canonicalize_error_code_for_write(marker) == marker
