"""Unit tests for the FAR-305 standalone post-node check path.

Node-scoped checks must fire after EVERY completed node in ``_stream_graph``,
independent of HITL gates — so a user can attach a pure output-validation check
to a plain node. This exercises ``PipelineExecutor._stream_graph`` directly
with a mock compiled graph, mirroring the executor's real event stream.

Covered:
  - json_schema check passes -> run completes, result persisted passed=True.
  - json_schema check fails with failure_behaviour="block" -> CheckBlockedError
    propagates, run transitions to check_failed / error_code check_blocked.
  - node with NO check definitions -> no check runs, no error.
  - warn check fails -> warning logged, run continues normally.
  - persistence writes to check_results with correct org/run/node/check ids.
"""

import uuid
from contextlib import asynccontextmanager
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.check_engine import CheckDefinition, CheckType
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.support import _CheckStreamInputs


def _node_event(inner: dict[str, Any], name: str = "node-a") -> dict[str, Any]:
    """An ``on_chain_end`` event carrying the node envelope ``{"output": ...}``."""
    return {
        "event": "on_chain_end",
        "name": name,
        "data": {"output": {"output": inner}},
    }


def _mock_compiled(events: list[dict[str, Any]]) -> MagicMock:
    async def _astream(state: Any, config: Any, *, version: str = "v1") -> Any:
        for e in events:
            yield e

    c = MagicMock()
    c.astream_events = _astream
    return c


class _RecordingSession:
    """Fake async session that records ``CheckResultModel`` rows added."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def begin(self) -> Self:
        return self

    def add(self, obj: Any) -> None:
        self.added.append(obj)


ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
CHECK_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
NODE_UUID = uuid.UUID("00000000-0000-0000-0000-0000000000d4")

PASSING_SCHEMA = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}


def _make_executor(session: _RecordingSession | None = None, monkeypatch: pytest.MonkeyPatch | None = None) -> tuple[PipelineExecutor, _RecordingSession | None]:
    executor = PipelineExecutor(MagicMock())
    if session is not None and monkeypatch is not None:

        @asynccontextmanager
        async def _fake_factory():
            yield session

        executor._session_factory = _fake_factory
        monkeypatch.setattr("farna.core.pipeline_engine.executor.set_rls_org", AsyncMock())
        monkeypatch.setattr("farna.core.pipeline_engine.executor.set_rls_execution_context", AsyncMock())
        # The post-node check path delegates persistence to check_persist_order,
        # which imports the RLS helpers into its own module namespace.
        monkeypatch.setattr("farna.core.pipeline_engine.check_persist_order.set_rls_org", AsyncMock())
        monkeypatch.setattr("farna.core.pipeline_engine.check_persist_order.set_rls_execution_context", AsyncMock())
    return executor, session


async def _run_stream_graph(
    events: list[dict[str, Any]],
    check_definitions_by_node: dict[str, list[CheckDefinition]] | None,
    executor: PipelineExecutor,
) -> tuple[tuple[Any, ...], MagicMock]:
    broker = MagicMock()
    completed_node_outputs: dict[str, Any] = {}
    result = await executor._stream_graph(
        _mock_compiled(events),
        None,
        {"configurable": {"thread_id": str(uuid.uuid4())}},
        {"node-a"},
        broker,
        RUN_ID,
        pipeline_id=uuid.uuid4(),
        org_id=ORG_ID,
        completed_node_outputs=completed_node_outputs,
        check_inputs=_CheckStreamInputs(definitions_by_node=check_definitions_by_node),
    )
    return result, broker


def _json_schema_check_def(*, failure_behaviour: str = "warn", node_id: str | None = str(NODE_UUID)) -> CheckDefinition:
    return CheckDefinition(
        id=CHECK_ID,
        org_id=ORG_ID,
        node_id=node_id,
        name="schema-check",
        check_type=CheckType.JSON_SCHEMA,
        config={"schema": PASSING_SCHEMA},
        failure_behaviour=failure_behaviour,
    )


async def test_passing_json_schema_check_completes_and_persists(monkeypatch: pytest.MonkeyPatch):
    """A passing json_schema check -> run completes; result persisted passed=True."""
    from farna.db.models.check_result import CheckResult as CheckResultModel

    session = _RecordingSession()
    executor, _ = _make_executor(session, monkeypatch)
    check_def = _json_schema_check_def()
    event = _node_event({"summary": "all good"})

    result, broker = await _run_stream_graph(
        [event],
        {"node-a": [check_def]},
        executor,
    )

    final_status, error_code, _error_detail, _node_token_usage = result
    assert final_status == "complete"
    assert error_code is None
    # FAR-1534: run_completed is published post-finalize, not by _stream_graph.
    assert "run_completed" not in [c.args[0] for c in broker.publish.call_args_list]

    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, CheckResultModel)
    assert row.organisation_id == ORG_ID
    assert row.run_id == RUN_ID
    assert row.node_id == NODE_UUID
    assert row.check_id == CHECK_ID
    assert row.passed is True
    assert row.score == 1.0


async def test_blocking_json_schema_check_failure_transitions_to_check_failed(monkeypatch: pytest.MonkeyPatch):
    """A failing json_schema check with failure_behaviour=block -> CheckBlockedError
    propagates and the run transitions to check_failed / check.blocked."""
    executor, _ = _make_executor(monkeypatch=monkeypatch)
    check_def = _json_schema_check_def(failure_behaviour="block")
    # "summary" is missing -> schema validation fails.
    event = _node_event({"other": "nope"})

    result, broker = await _run_stream_graph(
        [event],
        {"node-a": [check_def]},
        executor,
    )

    final_status, error_code, error_detail, _node_token_usage = result
    assert final_status == "check_failed"
    assert error_code == "check.blocked"
    assert error_detail is not None
    assert ("run_failed", {"error": "check.blocked", "detail": error_detail}) in [c.args for c in broker.publish.call_args_list]


async def test_no_check_definitions_runs_no_checks_and_completes(monkeypatch: pytest.MonkeyPatch):
    """A node with NO check definitions -> no check runs, no error, run completes."""
    executor, _ = _make_executor(monkeypatch=monkeypatch)
    event = _node_event({"summary": "all good"})

    result, broker = await _run_stream_graph([event], None, executor)

    final_status, error_code, _error_detail, _node_token_usage = result
    assert final_status == "complete"
    assert error_code is None
    # FAR-1534: run_completed is published post-finalize, not by _stream_graph.
    assert "run_completed" not in [c.args[0] for c in broker.publish.call_args_list]


async def test_no_check_definitions_for_this_node_skips_checks(monkeypatch: pytest.MonkeyPatch):
    """A node NOT present in the check map -> no check runs, no error."""
    executor, _ = _make_executor(monkeypatch=monkeypatch)
    event = _node_event({"summary": "all good"})

    # node-a completes, but checks are only defined for node-zz (not executed).
    result, _broker = await _run_stream_graph(
        [event],
        {"node-zz": [_json_schema_check_def()]},
        executor,
    )

    assert result[0] == "complete"
    assert result[1] is None


async def test_warn_check_failure_logs_warning_and_run_continues(monkeypatch: pytest.MonkeyPatch, caplog):
    """A failing warn check -> warning logged, run continues normally (complete)."""
    executor, _ = _make_executor(monkeypatch=monkeypatch)
    check_def = _json_schema_check_def(failure_behaviour="warn")
    event = _node_event({"other": "nope"})

    with caplog.at_level("WARNING", logger="farna.core.pipeline_engine.executor"):
        result, broker = await _run_stream_graph(
            [event],
            {"node-a": [check_def]},
            executor,
        )

    final_status, error_code, _error_detail, _node_token_usage = result
    assert final_status == "complete"
    assert error_code is None
    # FAR-1534: run_completed is published post-finalize, not by _stream_graph.
    assert "run_completed" not in [c.args[0] for c in broker.publish.call_args_list]
    # The check engine logs the warn-level failure; the post-node path persists a
    # failed row but does NOT block the run.
    assert any("JSON Schema validation failed" in r.message for r in caplog.records)


async def test_persistence_writes_correct_org_run_node_check_ids(monkeypatch: pytest.MonkeyPatch):
    """Check results are written to check_results with correct org/run/node/check ids."""
    from farna.db.models.check_result import CheckResult as CheckResultModel

    session = _RecordingSession()
    executor, _ = _make_executor(session, monkeypatch)
    check_def = _json_schema_check_def()
    event = _node_event({"summary": "ok"})

    await _run_stream_graph([event], {"node-a": [check_def]}, executor)

    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, CheckResultModel)
    assert row.organisation_id == ORG_ID
    assert row.run_id == RUN_ID
    assert row.node_id == NODE_UUID
    assert row.check_id == CHECK_ID
