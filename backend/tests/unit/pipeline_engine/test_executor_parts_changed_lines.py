"""Changed-lines coverage for the executor helper extraction.

The extraction moved pre-existing helpers out of ``executor.py`` into
``executor_parts/`` and reshaped a handful of executor methods.  Every moved
line counts as a changed line for the changed-lines coverage gate, so the
defensive/error branches those helpers carry must be exercised explicitly.

Each test drives the REAL function/method with its collaborators mocked at the
module boundary and asserts the observable result, so a deleted or altered
branch fails the test rather than silently lowering coverage.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from farna.core.pipeline_engine import executor as executor_mod
from farna.core.pipeline_engine.event_broker import RunEventBroker
from farna.core.pipeline_engine.executor import (
    PipelineExecutor,
    RouterNoMatchError,
    RunNotFoundError,
    _accumulate_chat_model_tokens,
    _accumulate_llm_tokens,
    _checkpointer_scope,
    _connector_failure_views,
    _reclassify_after_work_intact,
    _resolve_post_node_check_target,
    _safe_pipeline_name,
    _script_lease_probe_ok,
    _teardown_hub,
    org_sandbox_capacity_free,
)
from farna.core.pipeline_engine.executor_parts import run_shape as run_shape_mod

# ---------------------------------------------------------------------------
# Shared async-context-manager fakes
# ---------------------------------------------------------------------------


class _AsyncCM:
    """Minimal async context manager returning a fixed value."""

    def __init__(self, value: Any = None) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *_exc: object) -> bool:
        return False


def _session_factory(session: Any) -> MagicMock:
    @asynccontextmanager
    async def _ctx() -> Any:
        yield session

    return MagicMock(side_effect=lambda: _ctx())


def _fake_session() -> MagicMock:
    session = MagicMock()
    session.begin = MagicMock(return_value=_AsyncCM())
    return session


# ---------------------------------------------------------------------------
# executor._teardown_resume_runtime
# ---------------------------------------------------------------------------


async def test_teardown_resume_runtime_tears_down_a_present_hub_and_keeps_registry_on_complete():
    executor = PipelineExecutor.__new__(PipelineExecutor)
    hub = object()
    with (
        patch.object(executor_mod, "_teardown_hub", new=AsyncMock()) as teardown,
        patch.object(executor_mod, "set_cancellation_check"),
        patch.object(executor_mod, "set_audit_hook"),
        patch.object(executor_mod, "set_model_backend_hub"),
        patch.object(executor_mod, "get_registry") as registry,
    ):
        await executor._teardown_resume_runtime(
            model_backend_hub=hub,
            final_status="complete",
            run_id=uuid.uuid4(),
        )

    teardown.assert_awaited_once_with(hub)
    registry.return_value.close.assert_not_called()


# ---------------------------------------------------------------------------
# executor._finalize_run_after_stream — missing final row
# ---------------------------------------------------------------------------


async def test_finalize_run_after_stream_raises_when_final_run_is_missing():
    executor = PipelineExecutor.__new__(PipelineExecutor)
    session = _fake_session()
    executor._session_factory = _session_factory(session)
    executor._downgrade_final_status_after_stream = AsyncMock(return_value=("complete", None, None))
    executor._compute_run_work_intact = MagicMock(return_value=True)
    executor._run_finalize_cost_transaction = AsyncMock()

    with (
        patch.object(executor_mod, "get_run", new=AsyncMock(return_value=None)),
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        pytest.raises(RunNotFoundError),
    ):
        await executor._finalize_run_after_stream(
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            node_type_map={},
            final_status="complete",
            error_code=None,
            error_detail=None,
            node_token_usage={},
            completed_node_outputs={},
            node_ids=set(),
        )


# ---------------------------------------------------------------------------
# executor._execute_stream_phase — router no-match translation
# ---------------------------------------------------------------------------


async def test_execute_stream_phase_translates_router_no_match():
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._prepare_and_stream = AsyncMock(side_effect=RouterNoMatchError("no matching route"))
    scope = SimpleNamespace(run_id=uuid.uuid4(), org_id=uuid.uuid4())
    stream_config = SimpleNamespace(graph_json={}, broker=MagicMock(), completed_node_outputs={})

    result = await executor._execute_stream_phase(
        scope=scope,
        stream_config=stream_config,
        graph_idempotent=True,
        model_backend_hub=None,
        connector_hub=None,
    )

    final_status, error_code, error_detail, _node_token_usage, _retry_eligible, _failure_class_code, _transient_retry = result
    assert final_status == "router_no_match"
    assert error_code == "router.no_match"
    assert "no matching route" in (error_detail or "")

    # FAR-2895: the code that actually lands in ``runs.error_code`` must
    # present as its own registered cause, never the ``harness.unknown``
    # "Unknown error" fallback (the reported symptom this ticket fixes).
    from farna.core.pipeline_engine.error_codes import present_error

    presented, _ = present_error(error_code, error_detail, limit=200)
    assert presented == "router.no_match"
    assert presented != "harness.unknown"


# ---------------------------------------------------------------------------
# executor._prepare_and_stream — checkpointer phases
# ---------------------------------------------------------------------------


def _preparable_executor(*, tracker: Any, checkpointer_conn_string: str | None) -> tuple[PipelineExecutor, Any]:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    compiled = MagicMock()
    executor._dispatch_phase_tracker = tracker
    executor._checkpointer_conn_string = checkpointer_conn_string
    executor._compile_scoped_graph = MagicMock(return_value=compiled)
    executor._build_initial_stream_state = AsyncMock(return_value={})
    executor._prepare_stream_runtime = MagicMock(return_value=({}, {}))
    executor._seed_run_scoped_context = AsyncMock()
    executor._stream_with_config = AsyncMock(return_value=("complete", None, None, {}))
    return executor, compiled


def _scope_and_config() -> tuple[SimpleNamespace, SimpleNamespace]:
    scope = SimpleNamespace(run_id=uuid.uuid4(), org_id=uuid.uuid4(), thread_id="thread-1", pipeline_id=uuid.uuid4())
    config = SimpleNamespace(graph_json={})
    return scope, config


async def test_prepare_and_stream_attaches_checkpointer_when_interactive():
    tracker = MagicMock()
    executor, compiled = _preparable_executor(tracker=tracker, checkpointer_conn_string="postgresql://db")
    scope, config = _scope_and_config()
    saver = object()

    @asynccontextmanager
    async def _fake_scope(*_args: Any, **_kwargs: Any):
        yield saver

    with (
        patch.object(executor_mod, "_graph_is_interactive", return_value=True),
        patch.object(executor_mod, "_checkpointer_scope", new=_fake_scope),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key="k")),
    ):
        result = await executor._prepare_and_stream(scope=scope, config=config)

    assert result == ("complete", None, None, {})
    assert compiled.checkpointer is saver
    tracker.enter_phase.assert_any_call("graph_compile")
    tracker.enter_phase.assert_any_call("streaming")


async def test_prepare_and_stream_clears_checkpointer_and_enters_streaming_when_not_interactive():
    tracker = MagicMock()
    executor, compiled = _preparable_executor(tracker=tracker, checkpointer_conn_string=None)
    scope, config = _scope_and_config()

    result = await executor._prepare_and_stream(scope=scope, config=config)

    assert result == ("complete", None, None, {})
    assert compiled.checkpointer is None
    tracker.enter_phase.assert_any_call("streaming")


# ---------------------------------------------------------------------------
# executor_parts.outcomes._connector_failure_views
# ---------------------------------------------------------------------------


def test_connector_failure_views_includes_a_stored_dict_view():
    stored = {"node": "n1", "connector_failure": True}
    with patch("farna.core.pipeline_engine.executor_parts.outcomes.node_telemetry", return_value=stored):
        views = _connector_failure_views("n1", {}, {}, {})

    assert views == [stored]


# ---------------------------------------------------------------------------
# executor_parts.support._safe_pipeline_name
# ---------------------------------------------------------------------------


async def test_safe_pipeline_name_reraises_cancelled_lookup():
    async def _cancelled(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    with patch("farna.core.pipeline_engine.executor_parts.support._ref") as ref:
        ref.return_value = _cancelled
        with pytest.raises(asyncio.CancelledError):
            await _safe_pipeline_name(MagicMock(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())


# ---------------------------------------------------------------------------
# executor_parts.run_shape._teardown_hub
# ---------------------------------------------------------------------------


class _CancelsOnceThenCompletes:
    """Awaitable that raises CancelledError on the first await, then returns."""

    def __init__(self) -> None:
        self.awaits = 0

    def __await__(self) -> Any:
        self.awaits += 1

        async def _first() -> bool:
            raise asyncio.CancelledError

        async def _second() -> bool:
            return False

        return (_first() if self.awaits == 1 else _second()).__await__()


async def test_teardown_hub_completes_shielded_cleanup_then_reraises_cancellation():
    shielded = _CancelsOnceThenCompletes()

    class _Hub:
        async def __aexit__(self, *_exc: object) -> bool:
            return False

    def _fake_shield(awaitable: Any) -> Any:
        close = getattr(awaitable, "close", None)
        if close is not None:
            close()
        return shielded

    with (
        patch.object(run_shape_mod, "asyncio", SimpleNamespace(shield=_fake_shield, CancelledError=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await _teardown_hub(_Hub())

    assert shielded.awaits == 2


async def test_teardown_hub_reraises_cancellation_from_runtime_hub_aclose():
    class _RuntimeHub:
        async def aclose(self) -> None:
            raise asyncio.CancelledError

    class _Hub:
        _runtime_provider = _RuntimeHub()

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    with pytest.raises(asyncio.CancelledError):
        await _teardown_hub(_Hub())


async def test_checkpointer_scope_yields_the_saver_from_the_saver_context():
    ap = _AsyncCM("saver")

    class _Saver:
        @staticmethod
        def from_conn_string(*_args: Any, **_kwargs: Any) -> Any:
            return ap

    with patch.object(run_shape_mod, "ModuloPostgresSaver", _Saver):
        async with _checkpointer_scope("postgresql://db", uuid.uuid4(), None) as saver:
            assert saver == "saver"


# ---------------------------------------------------------------------------
# executor_parts.run_shape._script_lease_probe_ok
# ---------------------------------------------------------------------------


class _LeaseSession:
    def __init__(self, *, row: Any = None, exc: BaseException | None = None) -> None:
        self._row = row
        self._exc = exc

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def begin(self) -> _AsyncCM:
        return _AsyncCM()

    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        if self._exc is not None:
            raise self._exc
        return MagicMock(fetchone=MagicMock(return_value=self._row))


class _LeaseFactory:
    def __init__(self, *, row: Any = None, exc: BaseException | None = None) -> None:
        self._session = _LeaseSession(row=row, exc=exc)

    def __call__(self) -> _LeaseSession:
        return self._session


_LEASE_CLAIM = "claim-1"
_LEASE_RUN = "run-1"
_LEASE_ORG = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))


def _patch_rls() -> Any:
    return (
        patch("farna.db.rls.set_rls_org", new=AsyncMock()),
        patch("farna.db.rls.set_rls_execution_context", new=AsyncMock()),
    )


async def test_lease_probe_invalid_org_id_fails_open():
    ok = await _script_lease_probe_ok(_LeaseFactory(row=("x",)), _LEASE_RUN, "not-a-uuid", _LEASE_CLAIM)
    assert ok is True


async def test_lease_probe_missing_row_fails_open():
    rls_org, rls_ctx = _patch_rls()
    with rls_org, rls_ctx:
        ok = await _script_lease_probe_ok(_LeaseFactory(row=None), _LEASE_RUN, _LEASE_ORG, _LEASE_CLAIM)
    assert ok is True


async def test_lease_probe_empty_dispatch_state_fails_open():
    rls_org, rls_ctx = _patch_rls()
    with rls_org, rls_ctx:
        ok = await _script_lease_probe_ok(_LeaseFactory(row=(None,)), _LEASE_RUN, _LEASE_ORG, _LEASE_CLAIM)
    assert ok is True


async def test_lease_probe_unparseable_dispatch_state_fails_open():
    rls_org, rls_ctx = _patch_rls()
    with rls_org, rls_ctx:
        ok = await _script_lease_probe_ok(_LeaseFactory(row=("-not-json",)), _LEASE_RUN, _LEASE_ORG, _LEASE_CLAIM)
    assert ok is True


async def test_lease_probe_generic_error_fails_closed():
    rls_org, rls_ctx = _patch_rls()
    with rls_org, rls_ctx:
        ok = await _script_lease_probe_ok(_LeaseFactory(exc=RuntimeError("db down")), _LEASE_RUN, _LEASE_ORG, _LEASE_CLAIM)
    assert ok is False


async def test_lease_probe_reraises_cancellation():
    rls_org, rls_ctx = _patch_rls()
    with rls_org, rls_ctx, pytest.raises(asyncio.CancelledError):
        await _script_lease_probe_ok(_LeaseFactory(exc=asyncio.CancelledError()), _LEASE_RUN, _LEASE_ORG, _LEASE_CLAIM)


# ---------------------------------------------------------------------------
# executor_parts.run_shape._resolve_post_node_check_target
# ---------------------------------------------------------------------------


def test_resolve_post_node_check_target_returns_envelope_for_non_splittable_non_dict_output():
    envelope = {"output": "just-a-string"}
    with patch.object(executor_mod, "resolve_node_contract_output", return_value=(False, {})):
        result = _resolve_post_node_check_target("n1", envelope, {"n1": "condition"})
    assert result is envelope


# ---------------------------------------------------------------------------
# executor_parts.run_shape._reclassify_after_work_intact
# ---------------------------------------------------------------------------


async def test_reclassify_after_work_intact_reraises_cancellation_from_the_reread():
    session = MagicMock()
    session.get = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await _reclassify_after_work_intact(session, uuid.uuid4())


# ---------------------------------------------------------------------------
# executor_parts.run_shape.org_sandbox_capacity_free
# ---------------------------------------------------------------------------


def _capacity_refs(*, run: Any, graph_contains_sandbox_agent: bool, cap: Any = None, active: int = 0) -> Any:
    async def _get_run(_session: Any, _run_id: Any) -> Any:
        return run

    async def _get_cap(_session: Any, _org_id: Any) -> Any:
        return cap

    async def _count(_session: Any, _org_id: Any, exclude_run_id: Any = None) -> int:
        return active

    mapping = {
        "get_run": _get_run,
        "get_sandbox_concurrency_limit": _get_cap,
        "count_active_sandbox_runs_for_org": _count,
        "_graph_contains_sandbox_agent": lambda _graph_json: graph_contains_sandbox_agent,
    }
    return lambda name: mapping[name]


def _capacity_session(graph_json: Any = None) -> MagicMock:
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=graph_json)))
    return session


async def test_org_sandbox_capacity_free_when_run_missing():
    session = _capacity_session()
    with patch.object(run_shape_mod, "_ref", _capacity_refs(run=None, graph_contains_sandbox_agent=False)):
        assert await org_sandbox_capacity_free(session, uuid.uuid4(), uuid.uuid4()) is True


async def test_org_sandbox_capacity_free_flag_on_uses_shared_capacity_reader():
    run = SimpleNamespace(snapshot_id=uuid.uuid4())
    session = _capacity_session({"nodes": [{"node_type": "sandbox_agent"}]})
    decision = SimpleNamespace(cap=5, active=2)
    with (
        patch.object(run_shape_mod, "_ref", _capacity_refs(run=run, graph_contains_sandbox_agent=True)),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(runner_capacity_gate_enabled=True)),
        patch("farna.core.runner_capacity.resolve_runner_capacity_decision", new=AsyncMock(return_value=decision)) as resolve,
    ):
        assert await org_sandbox_capacity_free(session, uuid.uuid4(), uuid.uuid4()) is True

    resolve.assert_awaited_once()


async def test_org_sandbox_capacity_free_flag_off_without_a_cap_admits():
    run = SimpleNamespace(snapshot_id=uuid.uuid4())
    session = _capacity_session({"nodes": [{"node_type": "sandbox_agent"}]})
    with (
        patch.object(run_shape_mod, "_ref", _capacity_refs(run=run, graph_contains_sandbox_agent=True, cap=SimpleNamespace(enforced_cap=None))),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(runner_capacity_gate_enabled=False)),
    ):
        assert await org_sandbox_capacity_free(session, uuid.uuid4(), uuid.uuid4()) is True


async def test_org_sandbox_capacity_free_reraises_cancellation():
    session = _capacity_session()

    async def _cancelled(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    with (
        patch.object(run_shape_mod, "_ref", lambda _name: _cancelled),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(runner_capacity_gate_enabled=False)),
        pytest.raises(asyncio.CancelledError),
    ):
        await org_sandbox_capacity_free(session, uuid.uuid4(), uuid.uuid4())


async def test_org_sandbox_capacity_free_flag_off_counts_active_against_cap():
    run = SimpleNamespace(snapshot_id=uuid.uuid4())
    session = _capacity_session({"nodes": [{"node_type": "sandbox_agent"}]})
    with (
        patch.object(
            run_shape_mod,
            "_ref",
            _capacity_refs(run=run, graph_contains_sandbox_agent=True, cap=SimpleNamespace(enforced_cap=4), active=2),
        ),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(runner_capacity_gate_enabled=False)),
    ):
        assert await org_sandbox_capacity_free(session, uuid.uuid4(), uuid.uuid4()) is True


# ---------------------------------------------------------------------------
# executor_parts.run_shape token accumulators — non-dict usage fall-through
# ---------------------------------------------------------------------------


def test_accumulate_chat_model_tokens_ignores_non_dict_usage():
    event = {"metadata": {"langgraph_node": "n1"}, "data": {"output": {"llm_output": {"token_usage": "nope"}}}}
    node_token_usage: dict[str, dict[str, int]] = {}
    _accumulate_chat_model_tokens(event, node_token_usage, None, None)
    assert node_token_usage == {}


def test_accumulate_llm_tokens_ignores_non_dict_usage():
    event = {"metadata": {"langgraph_node": "n1"}, "data": {"output": {"llm_output": {"token_usage": "nope"}}}}
    node_token_usage: dict[str, dict[str, int]] = {}
    _accumulate_llm_tokens(event, node_token_usage, None, None)
    assert node_token_usage == {}


# ---------------------------------------------------------------------------
# executor_parts.finalize._sandbox_failure_scan_views — every artifact shape
# ---------------------------------------------------------------------------


def test_sandbox_failure_scan_views_covers_every_artifact_shape() -> None:
    scan = PipelineExecutor._sandbox_failure_scan_views

    # A non-dict body contributes no views at all.
    assert not scan("not-a-dict")

    # New telemetry channel, legacy outer ``output`` and the first artifact's
    # inner ``output`` are each a view when they are dicts.
    rich = {
        "telemetry": {"t": 1},
        "output": {"o": 1},
        "artifacts": [{"output": {"inner": 1}}],
    }
    rich_views = scan(rich)
    assert {"t": 1} in rich_views
    assert {"o": 1} in rich_views
    assert {"inner": 1} in rich_views
    assert len(rich_views) == 4

    # ``artifacts`` present but not a list -> short-circuits before indexing.
    assert scan({"artifacts": {"output": {"x": 1}}}) == [{"artifacts": {"output": {"x": 1}}}]
    # Empty ``artifacts`` list -> the truthiness guard short-circuits.
    assert scan({"artifacts": []}) == [{"artifacts": []}]
    # First artifact not a dict -> the isinstance guard short-circuits.
    assert scan({"artifacts": ["x"]}) == [{"artifacts": ["x"]}]
    # First artifact is a dict but its ``output`` is not -> inner view skipped.
    assert scan({"artifacts": [{"output": "str"}]}) == [{"artifacts": [{"output": "str"}]}]


# ---------------------------------------------------------------------------
# executor_parts.finalize._load_stored_node_columns — guard and row branches
# ---------------------------------------------------------------------------


async def test_load_stored_node_columns_returns_empty_without_a_session_factory() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = None

    assert await executor._load_stored_node_columns(run_id=uuid.uuid4(), org_id=uuid.uuid4()) == ({}, {})


async def test_load_stored_node_columns_returns_empty_when_the_run_is_missing() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = _session_factory(_fake_session())

    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "get_run", new=AsyncMock(return_value=None)),
    ):
        assert await executor._load_stored_node_columns(run_id=uuid.uuid4(), org_id=uuid.uuid4()) == ({}, {})


async def test_load_stored_node_columns_returns_the_blob_dicts_when_the_run_exists() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = _session_factory(_fake_session())
    blobs = SimpleNamespace(outputs={"a": 1}, telemetry={"b": 2})

    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "get_run", new=AsyncMock(return_value=object())),
        patch.object(executor_mod, "read_run_blobs", new=AsyncMock(return_value=blobs)),
    ):
        outputs, telemetry = await executor._load_stored_node_columns(run_id=uuid.uuid4(), org_id=uuid.uuid4())

    assert outputs == {"a": 1}
    assert telemetry == {"b": 2}


# ---------------------------------------------------------------------------
# executor_parts.finalize._seal_run_teardown — no-session guard
# ---------------------------------------------------------------------------


async def test_seal_run_teardown_is_a_noop_without_a_session_factory() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = None

    with patch("farna.core.run_teardown.seal_run_teardown", new=AsyncMock()) as seal:
        await executor._seal_run_teardown(run_id=uuid.uuid4(), org_id=uuid.uuid4())

    seal.assert_not_awaited()


# ---------------------------------------------------------------------------
# executor_parts.telemetry._compute_token_costs — None usage guard
# ---------------------------------------------------------------------------


def test_compute_token_costs_returns_nones_for_missing_usage() -> None:
    assert PipelineExecutor._compute_token_costs(None, Decimal("0.1"), Decimal("0.2")) == (None, None, None)


# ---------------------------------------------------------------------------
# executor_parts.telemetry._get_evidence_provider — injected vs default
# ---------------------------------------------------------------------------


def test_get_evidence_provider_returns_the_injected_provider() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    provider = object()
    executor._evidence_provider = provider

    assert executor._get_evidence_provider(uuid.uuid4()) is provider


def test_get_evidence_provider_builds_the_default_when_none_is_injected() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._evidence_provider = None
    executor._session_factory = MagicMock(name="session_factory")
    built = object()

    with patch.object(executor_mod, "build_default_evidence_provider", new=MagicMock(return_value=built)) as build:
        assert executor._get_evidence_provider(uuid.uuid4()) is built

    build.assert_called_once()


# ---------------------------------------------------------------------------
# executor_parts.telemetry._run_post_terminal_evidence_probes — failed probe
# ---------------------------------------------------------------------------


async def test_post_terminal_evidence_probes_survives_a_failed_probe() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._evidence_provider = object()

    async def _boom(**_kwargs: Any) -> None:
        raise RuntimeError("probe failed")

    with (
        patch.object(executor_mod, "evidence_enabled", return_value=True),
        patch.object(executor_mod, "node_declared_success", return_value=True),
        patch.object(executor_mod, "run_evidence_probe", new=_boom),
        patch.object(executor_mod, "_log", new=MagicMock()) as log,
    ):
        await executor._run_post_terminal_evidence_probes(
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            final_status="complete",
            completed_node_outputs={"n1": {"output": {"x": 1}}},
        )

    log.warning.assert_called_with(
        "heuristic.probe_task_failed",
        extra={"run_id": ANY, "node_id": "n1"},
        exc_info=ANY,
    )


# ---------------------------------------------------------------------------
# executor._compensate_blocked_run_best_effort — hub-present/hub-missing arms
# ---------------------------------------------------------------------------


async def _run_compensation(executor: PipelineExecutor, *, hub: Any = None, init_error: BaseException | None = None) -> AsyncMock:
    executor._session_factory = _session_factory(_fake_session())
    if init_error is not None:
        executor._init_connector_hub = AsyncMock(side_effect=init_error)
    else:
        executor._init_connector_hub = AsyncMock(return_value=hub)

    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "get_run", new=AsyncMock(return_value=SimpleNamespace(error_detail="blocked"))),
        patch("farna.core.guardrails.compensation.compensate_blocked_run", new=AsyncMock()),
        patch.object(executor_mod, "_teardown_hub", new=AsyncMock()) as teardown,
        patch.object(executor_mod, "set_connector_hub") as set_connector,
        patch.object(executor_mod, "_log", new=MagicMock()),
    ):
        await executor._compensate_blocked_run_best_effort(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            executed_nodes={},
        )

    set_connector.assert_called_once_with(None)
    return teardown


async def test_compensate_blocked_run_tears_down_a_present_hub() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    hub = object()

    teardown = await _run_compensation(executor, hub=hub)

    teardown.assert_awaited_once_with(hub)


async def test_compensate_blocked_run_skips_teardown_when_hub_init_fails() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)

    teardown = await _run_compensation(executor, init_error=RuntimeError("hub down"))

    teardown.assert_not_awaited()


# ---------------------------------------------------------------------------
# executor._prepare_and_stream — interactive branch with no phase tracker
# ---------------------------------------------------------------------------


async def test_prepare_and_stream_interactive_without_a_tracker_skips_phase_marks() -> None:
    executor, compiled = _preparable_executor(tracker=None, checkpointer_conn_string="postgresql://db")
    scope, config = _scope_and_config()
    saver = object()

    @asynccontextmanager
    async def _fake_scope(*_args: Any, **_kwargs: Any):
        yield saver

    with (
        patch.object(executor_mod, "_graph_is_interactive", return_value=True),
        patch.object(executor_mod, "_checkpointer_scope", new=_fake_scope),
        patch("farna.settings.get_settings", return_value=SimpleNamespace(fernet_key="k")),
    ):
        result = await executor._prepare_and_stream(scope=scope, config=config)

    assert result == ("complete", None, None, {})
    assert compiled.checkpointer is saver


# ---------------------------------------------------------------------------
# executor._publish_terminal_verdict — snapshot-missing / hub-missing arms
# ---------------------------------------------------------------------------


def _verdict_snapshot(*, configured: bool = True) -> MagicMock:
    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    snapshot.graph_json = {
        "nodes": [
            {
                "id": "publish-verdict",
                "node_type": "connector",
                "connector_binding": {
                    "instance_id": str(uuid.uuid4()),
                    "operation": "write",
                    "resource": "commit_status",
                    "data": {"repo": "", "sha": "", "state": "success"},
                },
            }
        ]
    }
    snapshot.run_context_defaults = {"terminal_verdict": {"node_id": "publish-verdict"}} if configured else {}
    return snapshot


def _run_row() -> SimpleNamespace:
    return SimpleNamespace(
        snapshot_id=uuid.uuid4(),
        input_payload={"sha": "abc"},
        error_detail="blocked",
        status="check_failed",
        error_code="check_blocked",
    )


async def _drive_publisher(
    executor: PipelineExecutor,
    *,
    snapshot: Any,
    hub: Any,
) -> tuple[AsyncMock, MagicMock]:
    session = _fake_session()
    session.execute = AsyncMock(return_value=_snapshot_result(snapshot))
    executor._session_factory = _session_factory(session)
    executor._init_connector_hub = AsyncMock(return_value=hub)
    teardown = AsyncMock()
    log = MagicMock()

    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "_teardown_hub", new=teardown),
        patch.object(executor_mod, "set_connector_hub", new=MagicMock()),
        patch.object(executor_mod, "_log", new=log),
    ):
        await executor._publish_terminal_verdict(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            final_run=_run_row(),
        )

    return teardown, log


def _snapshot_result(snapshot: Any) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.first.return_value = snapshot
    return result


async def test_publish_terminal_verdict_logs_a_missing_snapshot() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)

    teardown, log = await _drive_publisher(executor, snapshot=None, hub=MagicMock())

    teardown.assert_not_awaited()
    executor._init_connector_hub.assert_not_awaited()  # type: ignore[attr-defined]
    assert log.error.call_args.args[0] == "pipeline.terminal_verdict_snapshot_missing"


async def test_publish_terminal_verdict_logs_a_missing_connector_hub() -> None:
    executor = PipelineExecutor.__new__(PipelineExecutor)

    teardown, log = await _drive_publisher(executor, snapshot=_verdict_snapshot(), hub=None)

    teardown.assert_not_awaited()
    assert log.error.call_args.args[0] == "pipeline.terminal_verdict_no_connector_hub"


async def test_publish_terminal_verdict_propagates_cancellation() -> None:
    """Cancellation is never swallowed by the best-effort publish."""
    executor = PipelineExecutor.__new__(PipelineExecutor)
    session = _fake_session()
    session.execute = AsyncMock(side_effect=asyncio.CancelledError())
    executor._session_factory = _session_factory(session)
    executor._init_connector_hub = AsyncMock(return_value=MagicMock())

    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "set_connector_hub", new=MagicMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await executor._publish_terminal_verdict(
            org_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            final_run=_run_row(),
        )


# ---------------------------------------------------------------------------
# FAR-2888: the policy-gate pin halt must be gated on the COMMITTED terminal
# pair. ``_check_policy_gate_pin`` ignored the fenced ``update_run_status``
# return, so a stale claim token or a pending-cancellation run (both of which
# make the WHERE clause reject the write) still came back as a "halted" row and
# the callers published a failure verdict for a run that was not blocked.
#
# These drive the REAL ``_check_policy_gate_pin`` (never a stubbed pin method)
# and the REAL fenced ``update_run_status`` against a real SQLite engine. The
# production fenced SQL uses ``now()`` and ``GREATEST`` (SQLite has neither) and
# binds ``str(uuid)`` — while SQLAlchemy's SQLite ``Uuid`` stores the hyphenless
# hex form — so the test registers the two scalar functions and passes a UUID
# subclass whose ``str()`` is the hex form (the same SQLite accommodation noted
# in ``test_run_classification``). Every predicate in the fence — the claim
# token and ``cancellation_requested = false`` — is still evaluated by SQLite.
# ---------------------------------------------------------------------------


class _HexUUID(uuid.UUID):
    """A UUID whose ``str()`` is hyphenless, matching SQLite's Uuid storage."""

    def __str__(self) -> str:
        return self.hex


@asynccontextmanager
async def _fenced_sqlite_engine() -> Any:
    from datetime import UTC, datetime

    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import StaticPool

    from farna.db.models.base import Base
    from farna.db.models.run import Run

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, echo=False)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_functions(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.create_function("now", 0, lambda: datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"))
        dbapi_connection.create_function("GREATEST", -1, lambda *values: max(values))

    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=[Run.__table__]))
    try:
        yield engine
    finally:
        await engine.dispose()


async def _seed_fenced_run(
    maker: Any,
    run_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
    claim_token: str,
    cancellation_requested: bool,
) -> None:
    from farna.db.models.run import Run

    async with maker() as session, session.begin():
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=uuid.uuid4(),
                snapshot_id=uuid.uuid4(),
                trigger_type="manual",
                status="running",
                run_number=1,
                input_hash="a" * 64,
                langgraph_thread_id=f"thread-{run_id}",
                claim_token=claim_token,
                # Explicit: the column's server default is the TEXT 'false',
                # which SQLite compares as text, never as the boolean 0 the
                # production fence requires.
                cancellation_requested=cancellation_requested,
            )
        )
        await session.flush()


def _pin_snapshot() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        snapshot_version=3,
        policy_gate_pins_fingerprint="f" * 64,
        policy_gate_pins_json=[],
    )


def _pin_executor(maker: Any) -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock())
    executor._session_factory = maker  # type: ignore[assignment]
    executor._execute_load_and_validate = AsyncMock(return_value=(MagicMock(), MagicMock(), _pin_snapshot(), {"nodes": []}, {}))  # type: ignore[method-assign]
    executor._publish_terminal_verdict = AsyncMock()  # type: ignore[method-assign]
    return executor


@contextmanager
def _pin_boundary() -> Any:
    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "set_mutation_row_lock_timeout", new=AsyncMock()),
        patch.object(
            executor_mod,
            "_verify_policy_gate_pin_fingerprint",
            return_value=(True, "policy gate 'fast-lane' changed since snapshot"),
        ),
        patch("farna.db.crud.run._classify_terminal_run", new=AsyncMock()),
    ):
        yield


@pytest.mark.asyncio
async def test_pin_gate_refuses_a_stale_claim_token_and_does_not_publish() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.core.pipeline_engine.executor import RetryBudgetGateRefusedError

    async with _fenced_sqlite_engine() as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        org_id = uuid.uuid4()
        run_id = _HexUUID(str(uuid.uuid4()))
        await _seed_fenced_run(maker, run_id, org_id=org_id, claim_token="tok-owner", cancellation_requested=False)
        executor = _pin_executor(maker)

        with _pin_boundary(), pytest.raises(RetryBudgetGateRefusedError) as raised:
            await executor.execute(run_id=run_id, org_id=org_id, input_payload={}, claim_token="tok-stale")

        assert raised.value.reason == "superseded claim token"
        executor._publish_terminal_verdict.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_pin_gate_refuses_a_cancellation_pending_run_and_does_not_publish() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.core.pipeline_engine.executor import RetryBudgetGateRefusedError

    async with _fenced_sqlite_engine() as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        org_id = uuid.uuid4()
        run_id = _HexUUID(str(uuid.uuid4()))
        await _seed_fenced_run(maker, run_id, org_id=org_id, claim_token="tok-owner", cancellation_requested=True)
        executor = _pin_executor(maker)

        with _pin_boundary(), pytest.raises(RetryBudgetGateRefusedError) as raised:
            await executor.execute(run_id=run_id, org_id=org_id, input_payload={}, claim_token="tok-owner")

        assert raised.value.reason == "cancellation pending"
        executor._publish_terminal_verdict.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_pin_gate_publishes_exactly_once_for_a_landed_mismatch() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with _fenced_sqlite_engine() as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
        org_id = uuid.uuid4()
        run_id = _HexUUID(str(uuid.uuid4()))
        await _seed_fenced_run(maker, run_id, org_id=org_id, claim_token="tok-owner", cancellation_requested=False)
        executor = _pin_executor(maker)

        with _pin_boundary():
            halted = await executor.execute(run_id=run_id, org_id=org_id, input_payload={}, claim_token="tok-owner")

        assert halted.status == "check_failed"
        assert halted.error_code == "check.blocked"
        executor._publish_terminal_verdict.assert_awaited_once()  # type: ignore[attr-defined]
        published = executor._publish_terminal_verdict.await_args.kwargs["final_run"]  # type: ignore[attr-defined]
        assert published is halted


# ---------------------------------------------------------------------------
# FAR-3134: every terminal close path flushes a REAL broker's write-behind
# ---------------------------------------------------------------------------


class _FlushRecordingBroker(RunEventBroker):
    """A real broker (so ``isinstance`` holds) that just records ``flush``."""

    def __init__(self, run_id: uuid.UUID) -> None:
        super().__init__(run_id)
        self.flush_calls = 0

    async def flush(self) -> None:
        self.flush_calls += 1


async def test_flush_and_close_broker_flushes_a_real_broker_then_closes() -> None:
    from farna.core.pipeline_engine.executor_parts.run_execute import _flush_and_close_broker

    run_id = uuid.uuid4()
    broker = _FlushRecordingBroker(run_id)
    registry = MagicMock()
    registry.get.return_value = broker

    with patch.object(executor_mod, "get_registry", return_value=registry):
        await _flush_and_close_broker(run_id)

    assert broker.flush_calls == 1
    registry.close.assert_called_once_with(run_id)


async def test_flush_and_close_broker_skips_flush_for_a_non_broker_double() -> None:
    from farna.core.pipeline_engine.executor_parts.run_execute import _flush_and_close_broker

    run_id = uuid.uuid4()
    registry = MagicMock()
    registry.get.return_value = None

    with patch.object(executor_mod, "get_registry", return_value=registry):
        await _flush_and_close_broker(run_id)

    registry.close.assert_called_once_with(run_id)


# ---------------------------------------------------------------------------
# terminal-verdict credential lifecycle + _graph_node_def helper
# ---------------------------------------------------------------------------


class _VerdictConnector:
    def __init__(
        self,
        *,
        credential_class: str = "static",
        credential: Any = None,
    ) -> None:
        self.credential_class = credential_class
        self._credential = credential
        self.identities: list[Any] = []
        self.requests: list[Any] = []
        self.revoked: list[Any] = []
        self.issued: Any = None
        self.writes: list[Any] = []

    def with_agent_identity(self, identity: Any) -> _VerdictConnector:
        self.identities.append(identity)
        return self

    async def issue_connector_credential(self, request: Any) -> Any:
        self.requests.append(request)
        return self._credential

    def with_issued_credential(self, credential: Any) -> _VerdictConnector:
        self.issued = credential
        return self

    async def revoke_connector_credential(self, credential: Any) -> bool:
        self.revoked.append(credential)
        return True

    async def write(self, payload: Any) -> dict[str, Any]:
        self.writes.append(payload)
        return {}


class _VerdictHub:
    def __init__(self, connector: Any) -> None:
        self._connector = connector

    def get(self, _instance_id: Any) -> Any:
        return self._connector


def _terminal_verdict_snapshot_with_ids() -> MagicMock:
    snapshot = _verdict_snapshot()
    snapshot.organisation_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    snapshot.pipeline_id = uuid.UUID("22222222-2222-4222-8222-222222222222")
    return snapshot


def test_graph_node_def_handles_missing_shapes_and_matches() -> None:
    from farna.core.pipeline_engine.executor_parts import hubs as hubs_mod

    assert hubs_mod._graph_node_def(None, "n") == {}
    assert hubs_mod._graph_node_def({"nodes": "nope"}, "n") == {}
    assert hubs_mod._graph_node_def({"nodes": ["bad", {"id": "other"}]}, "n") == {}
    node = {"id": "n", "node_type": "connector"}
    assert hubs_mod._graph_node_def({"nodes": [node]}, "n") == node


async def test_publish_terminal_verdict_stamps_identity_on_static_connector() -> None:
    connector = _VerdictConnector()
    executor = PipelineExecutor.__new__(PipelineExecutor)

    _teardown, _log = await _drive_publisher(
        executor,
        snapshot=_terminal_verdict_snapshot_with_ids(),
        hub=_VerdictHub(connector),
    )

    assert connector.identities
    assert connector.identities[0].node_id == "publish-verdict"
    assert connector.requests
    assert connector.requests[0].operation == "write"
    assert connector.requests[0].resources == ("commit_status",)
    assert len(connector.writes) == 1
    assert connector.writes[0].resource == "commit_status"


async def test_publish_terminal_verdict_mints_and_revokes_short_lived_credential() -> None:
    from farna.connectors.credential_issuance import IssuedConnectorCredential

    credential = IssuedConnectorCredential(
        issuer="github_app",
        credential_class="short_lived",
        secret="ghs_test",
        scopes={"repositories": [], "permissions": {"statuses": "write"}},
    )
    connector = _VerdictConnector(credential_class="short_lived", credential=credential)
    executor = PipelineExecutor.__new__(PipelineExecutor)

    await _drive_publisher(
        executor,
        snapshot=_terminal_verdict_snapshot_with_ids(),
        hub=_VerdictHub(connector),
    )

    assert connector.issued is credential
    assert connector.revoked == [credential]
    assert len(connector.writes) == 1


async def test_publish_terminal_verdict_logs_credential_failure_and_skips_write() -> None:
    connector = _VerdictConnector(credential_class="short_lived", credential=None)
    snapshot = _verdict_snapshot()
    snapshot.organisation_id = None
    snapshot.pipeline_id = None
    executor = PipelineExecutor.__new__(PipelineExecutor)

    _teardown, log = await _drive_publisher(executor, snapshot=snapshot, hub=_VerdictHub(connector))

    assert log.error.call_args.args[0] == "pipeline.terminal_verdict_credential_failed"
    assert connector.writes == []
