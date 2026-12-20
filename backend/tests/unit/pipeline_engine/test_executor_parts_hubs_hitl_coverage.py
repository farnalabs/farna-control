"""Coverage-focused tests for the executor's hubs and HITL mixins.

Complements ``test_executor.py`` (which drives the mixins end-to-end) by
exercising the specific failure / degenerate branches those flows do not reach:

``executor_parts.hubs``
* model-backend hub build when backends ARE configured (and its teardown-on-error);
* the degraded-marker partial branches (only-skipped / only-healthy);
* a connector-hub constructor failure (no partially built hub to tear down);
* the fail-closed hub-init helper on both its configured and confirmed-empty arms;
* ``CancelledError`` propagation from the connector-row read;
* guardrail-blocked compensation (run-not-found, error isolation, teardown);
* the terminal-verdict publisher (missing snapshot, no hub, cancellation,
  and the public delegate).

``executor_parts.hitl``
* the FAR-604 gate-coalescing "reuse" arm;
* the D8 capacity-neutral tombstone write before parking;
* the coalesced-run terminalisation;
* the missing-pipeline/org "cannot create" arm;
* ``CancelledError`` propagation from the HITL-awaiting dispatch.

Each test calls the mixin method directly on a ``PipelineExecutor`` so the code
under test runs for real; collaborators are patched at the seams the mixin
already resolves through ``_ref``.
"""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.support import _StreamContext, _StreamState


# --------------------------------------------------------------------------- #
# Shared fake session plumbing                                                #
# --------------------------------------------------------------------------- #
class _AsyncCM:
    def __init__(self, value: Any = None) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _ScalarResult:
    def __init__(self, *, all_rows: list[Any] | None = None, first_row: Any = None) -> None:
        self._all = all_rows or []
        self._first = first_row

    def scalars(self) -> "_ScalarResult":
        return self

    def all(self) -> list[Any]:
        return self._all

    def first(self) -> Any:
        return self._first


class _FakeSession:
    """Session whose ``execute`` yields ``scalars().all()`` / ``scalars().first()``."""

    def __init__(self, *, all_rows: list[Any] | None = None, first_row: Any = None) -> None:
        self._all = all_rows or []
        self._first = first_row

    def begin(self) -> _AsyncCM:
        return _AsyncCM(None)

    def begin_nested(self) -> _AsyncCM:
        return _AsyncCM(None)

    async def execute(self, *_args: object, **_kwargs: object) -> _ScalarResult:
        return _ScalarResult(all_rows=self._all, first_row=self._first)

    async def flush(self) -> None:
        return None


class _SessionFactory:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def __call__(self) -> _AsyncCM:
        return _AsyncCM(self._session)


def _executor(session: _FakeSession | None = None) -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock())
    if session is not None:
        executor._session_factory = _SessionFactory(session)  # type: ignore[assignment]
    return executor


# --------------------------------------------------------------------------- #
# hubs: model-backend hub build                                              #
# --------------------------------------------------------------------------- #
class TestInitModelBackendHub:
    async def test_builds_hub_when_backends_are_configured(self) -> None:
        executor = _executor(_FakeSession(all_rows=[SimpleNamespace(id=uuid.uuid4())]))
        hub = MagicMock()
        hub.__aenter__ = AsyncMock(return_value=hub)
        hub.initialise = AsyncMock()
        set_hub = MagicMock()

        with (
            patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="key")),
            patch("farna.core.secrets_backend.create_secrets_backend", return_value=MagicMock()),
            patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", return_value=hub),
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_model_backend_hub", set_hub),
        ):
            result = await executor._init_model_backend_hub(uuid.uuid4())

        assert result is hub
        hub.__aenter__.assert_awaited_once()
        hub.initialise.assert_awaited_once()
        set_hub.assert_called_once_with(hub)

    async def test_build_failure_tears_down_and_returns_none(self) -> None:
        executor = _executor(_FakeSession(all_rows=[SimpleNamespace(id=uuid.uuid4())]))
        hub = MagicMock()
        hub.__aenter__ = AsyncMock(return_value=hub)
        hub.initialise = AsyncMock(side_effect=RuntimeError("boom"))
        teardown = AsyncMock()

        with (
            patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="key")),
            patch("farna.core.secrets_backend.create_secrets_backend", return_value=MagicMock()),
            patch("farna.core.pipeline_engine.executor_parts.hubs.ModelBackendHub", return_value=hub),
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor._teardown_hub", teardown),
        ):
            result = await executor._init_model_backend_hub(uuid.uuid4())

        assert result is None
        teardown.assert_awaited_once_with(hub)

    async def test_failure_before_hub_built_skips_teardown(self) -> None:
        """An error before the hub exists returns None without a teardown call."""
        session = _FakeSession()
        session.execute = AsyncMock(side_effect=RuntimeError("read failed"))  # type: ignore[method-assign]
        executor = _executor(session)
        teardown = AsyncMock()

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor._teardown_hub", teardown),
        ):
            result = await executor._init_model_backend_hub(uuid.uuid4())

        assert result is None
        teardown.assert_not_awaited()

    async def test_cancellation_from_read_propagates(self) -> None:
        session = _FakeSession()
        session.execute = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]
        executor = _executor(session)

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._init_model_backend_hub(uuid.uuid4())


# --------------------------------------------------------------------------- #
# hubs: degraded markers (partial arms)                                      #
# --------------------------------------------------------------------------- #
class TestPersistConnectorDegradedMarkers:
    async def test_only_skipped_marks_without_clearing(self) -> None:
        executor = _executor()
        session = MagicMock()
        session.begin_nested = MagicMock(return_value=_AsyncCM(None))
        hub = SimpleNamespace(skipped={uuid.uuid4(): "down"}, healthy=set())
        mark = AsyncMock()

        with (
            patch("farna.db.crud.connector_instance.mark_instances_degraded", mark),
            patch("farna.db.crud.connector_instance.clear_degraded_markers", AsyncMock()) as clear,
        ):
            await executor._persist_connector_degraded_markers(session, hub)

        mark.assert_awaited_once()
        clear.assert_not_awaited()

    async def test_only_healthy_clears_without_marking(self) -> None:
        executor = _executor()
        session = MagicMock()
        session.begin_nested = MagicMock(return_value=_AsyncCM(None))
        hub = SimpleNamespace(skipped={}, healthy={uuid.uuid4()})
        clear = AsyncMock()

        with (
            patch("farna.db.crud.connector_instance.mark_instances_degraded", AsyncMock()) as mark,
            patch("farna.db.crud.connector_instance.clear_degraded_markers", clear),
        ):
            await executor._persist_connector_degraded_markers(session, hub)

        clear.assert_awaited_once()
        mark.assert_not_awaited()


# --------------------------------------------------------------------------- #
# hubs: hub-init failure helper                                              #
# --------------------------------------------------------------------------- #
class TestHubInitFailureHub:
    async def test_configured_failure_tears_down_and_reraises(self) -> None:
        executor = _executor()
        hub = MagicMock()
        teardown = AsyncMock()

        with patch("farna.core.pipeline_engine.executor._teardown_hub", teardown), pytest.raises(RuntimeError):
            await executor._hub_init_failure_hub(True, hub)

        teardown.assert_awaited_once_with(hub)

    async def test_confirmed_empty_failure_returns_none(self) -> None:
        executor = _executor()
        hub = MagicMock()
        teardown = AsyncMock()

        with patch("farna.core.pipeline_engine.executor._teardown_hub", teardown):
            result = await executor._hub_init_failure_hub(False, hub)

        assert result is None
        teardown.assert_awaited_once_with(hub)

    async def test_confirmed_empty_with_no_hub_returns_none(self) -> None:
        executor = _executor()
        teardown = AsyncMock()

        with patch("farna.core.pipeline_engine.executor._teardown_hub", teardown):
            result = await executor._hub_init_failure_hub(False, None)

        assert result is None
        teardown.assert_not_awaited()


# --------------------------------------------------------------------------- #
# hubs: connector hub build / read failure / cancellation                    #
# --------------------------------------------------------------------------- #
class TestInitConnectorHubBranches:
    async def test_constructor_failure_with_no_partial_hub_reraises(self) -> None:
        """A hub that never finished constructing has nothing to tear down."""
        executor = _executor(_FakeSession(all_rows=[MagicMock()]))
        teardown = AsyncMock()

        with (
            patch("farna.settings.get_settings", return_value=MagicMock(fernet_key="key")),
            patch("farna.core.secrets_backend.create_secrets_backend", return_value=MagicMock()),
            patch("farna.core.runtime_provider.create_default_hub", return_value=MagicMock()),
            patch(
                "farna.core.connector_hub.ConnectorHub",
                side_effect=RuntimeError("construct failed"),
            ),
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor._teardown_hub", teardown),
            pytest.raises(RuntimeError, match="construct failed"),
        ):
            await executor._init_connector_hub(uuid.uuid4())

        teardown.assert_not_awaited()

    async def test_cancellation_from_read_propagates(self) -> None:
        session = _FakeSession()
        session.execute = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]
        executor = _executor(session)

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._init_connector_hub(uuid.uuid4())


# --------------------------------------------------------------------------- #
# hubs: guardrail-block compensation                                         #
# --------------------------------------------------------------------------- #
class TestCompensateBlockedRun:
    async def test_run_not_found_logs_and_returns_then_tears_down(self) -> None:
        executor = _executor(_FakeSession())
        hub = MagicMock()
        teardown = AsyncMock()
        set_hub = MagicMock()

        with (
            patch.object(executor, "_init_connector_hub", new=AsyncMock(return_value=hub)),
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.get_run", new=AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.executor._teardown_hub", teardown),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", set_hub),
            patch("farna.core.pipeline_engine.executor._log") as log,
        ):
            await executor._compensate_blocked_run_best_effort(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                executed_nodes={},
            )

        log.warning.assert_called_once()
        teardown.assert_awaited_once_with(hub)
        set_hub.assert_called_once_with(None)

    async def test_compensation_error_is_isolated(self) -> None:
        executor = _executor(_FakeSession())

        with (
            patch.object(executor, "_init_connector_hub", new=AsyncMock(side_effect=RuntimeError("hub down"))),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", MagicMock()),
            patch("farna.core.pipeline_engine.executor._log") as log,
        ):
            # Never raises: guard-the-guard isolates every failure.
            await executor._compensate_blocked_run_best_effort(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                executed_nodes={},
            )

        log.exception.assert_called_once()

    async def test_compensation_cancellation_propagates(self) -> None:
        executor = _executor(_FakeSession())

        with (
            patch.object(executor, "_init_connector_hub", new=AsyncMock(side_effect=asyncio.CancelledError)),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", MagicMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._compensate_blocked_run_best_effort(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                executed_nodes={},
            )


# --------------------------------------------------------------------------- #
# hubs: terminal-verdict publisher                                           #
# --------------------------------------------------------------------------- #
def _final_run() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        input_payload={"x": 1},
        error_detail="boom",
    )


class TestPublishTerminalVerdict:
    async def test_missing_snapshot_logs_and_returns(self) -> None:
        executor = _executor(_FakeSession(first_row=None))
        set_hub = MagicMock()

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", set_hub),
            patch("farna.core.pipeline_engine.executor._log") as log,
        ):
            await executor._publish_terminal_verdict(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                final_run=_final_run(),
            )

        log.error.assert_called()
        set_hub.assert_called_once_with(None)

    async def test_no_connector_hub_logs_and_returns(self) -> None:
        snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": []}, run_context_defaults=None)
        executor = _executor(_FakeSession(first_row=snapshot))
        target = SimpleNamespace(node_id="n1", instance_id=uuid.uuid4())

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch(
                "farna.core.pipeline_engine.executor_parts.hubs.resolve_terminal_verdict_target",
                return_value=target,
            ),
            patch(
                "farna.core.pipeline_engine.executor_parts.hubs.build_terminal_write_payload",
                return_value=SimpleNamespace(resource="pr"),
            ),
            patch.object(executor, "_init_connector_hub", new=AsyncMock(return_value=None)),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", MagicMock()),
            patch("farna.core.pipeline_engine.executor._log") as log,
        ):
            await executor._publish_terminal_verdict(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                final_run=_final_run(),
            )

        log.error.assert_called()

    async def test_cancellation_propagates(self) -> None:
        snapshot = SimpleNamespace(id=uuid.uuid4(), graph_json={"nodes": []}, run_context_defaults=None)
        executor = _executor(_FakeSession(first_row=snapshot))
        target = SimpleNamespace(node_id="n1", instance_id=uuid.uuid4())

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch(
                "farna.core.pipeline_engine.executor_parts.hubs.resolve_terminal_verdict_target",
                return_value=target,
            ),
            patch(
                "farna.core.pipeline_engine.executor_parts.hubs.build_terminal_write_payload",
                return_value=SimpleNamespace(resource="pr"),
            ),
            patch.object(executor, "_init_connector_hub", new=AsyncMock(side_effect=asyncio.CancelledError)),
            patch("farna.core.pipeline_engine.executor.set_connector_hub", MagicMock()),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._publish_terminal_verdict(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                final_run=_final_run(),
            )

    async def test_public_delegate_forwards_to_private(self) -> None:
        executor = _executor()
        private = AsyncMock()
        final_run = _final_run()
        run_id = uuid.uuid4()
        org_id = uuid.uuid4()

        with patch.object(executor, "_publish_terminal_verdict", new=private):
            await executor.publish_terminal_verdict(org_id=org_id, run_id=run_id, final_run=final_run)

        private.assert_awaited_once_with(org_id=org_id, run_id=run_id, final_run=final_run)


# --------------------------------------------------------------------------- #
# hitl: gate coalescing reuse                                                #
# --------------------------------------------------------------------------- #
class TestCreateInterruptGateReuse:
    async def test_reuse_arm_does_not_create_a_second_gate(self) -> None:
        executor = _executor(_FakeSession())
        hitl_manager = MagicMock()
        hitl_manager.create_gate = AsyncMock()

        with (
            patch("farna.core.pipeline_engine.executor.set_rls_org", new=AsyncMock()),
            patch("farna.core.pipeline_engine.executor.set_rls_execution_context", new=AsyncMock()),
            patch(
                "farna.core.pipeline_engine.executor.evaluate_gate_coalescing",
                new=AsyncMock(return_value="reuse"),
            ),
            patch("farna.core.pipeline_engine.executor.HITLManager", return_value=hitl_manager),
        ):
            pipeline_name, coalesce_reused = await executor._create_interrupt_gate(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                review_id="gate-1",
                pipeline_id=uuid.uuid4(),
                required_team_id=None,
            )

        assert coalesce_reused is True
        assert pipeline_name is None
        hitl_manager.create_gate.assert_not_awaited()


# --------------------------------------------------------------------------- #
# hitl: interrupt handler arms                                               #
# --------------------------------------------------------------------------- #
def _stream_ctx(*, pipeline_id: uuid.UUID | None, org_id: uuid.UUID | None, broker: Any) -> _StreamContext:
    return _StreamContext(
        node_ids=set(),
        guard=None,
        completed_node_outputs=None,
        run_trace_id=None,
        broker=broker,
        run_id=uuid.uuid4(),
        pipeline_id=pipeline_id,
        org_id=org_id,
        node_token_budgets=None,
        check_definitions_by_node=None,
        node_type_map=None,
    )


def _patch_interrupt_payload() -> Any:
    """Patch the interrupt-payload extractors to a single known gate payload."""
    gate_payload = {"review_id": "gate-1"}
    return (
        patch(
            "farna.core.pipeline_engine.executor._interrupt_gate_payload",
            return_value=gate_payload,
        ),
        patch("farna.core.pipeline_engine.executor._interrupt_required_team_id", return_value=None),
        patch("farna.core.pipeline_engine.executor._interrupt_condition_result", return_value=None),
        patch("farna.core.pipeline_engine.executor._interrupt_subject", return_value=None),
        patch("farna.core.pipeline_engine.executor._interrupt_subject_parent", return_value=None),
        patch("farna.core.pipeline_engine.executor._interrupt_subject_leaf_key", return_value=None),
    )


class TestHandleGraphInterrupt:
    async def test_missing_pipeline_or_org_fails_without_gate(self) -> None:
        executor = _executor()
        broker = MagicMock()
        state = _StreamState(node_token_usage={"n": {"tokens": 1}})
        ctx = _stream_ctx(pipeline_id=None, org_id=uuid.uuid4(), broker=broker)
        patches = _patch_interrupt_payload()

        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            result = await executor._handle_graph_interrupt(object(), state, ctx)

        assert result[0] == "failed"
        assert result[1] == "configuration_error"
        broker.publish.assert_called_once()
        assert broker.publish.call_args.args[0] == "run_failed"

    async def test_coalesced_run_terminalises_superseded(self) -> None:
        executor = _executor()
        broker = MagicMock()
        state = _StreamState(node_token_usage={"n": {"tokens": 1}})
        ctx = _stream_ctx(pipeline_id=uuid.uuid4(), org_id=uuid.uuid4(), broker=broker)
        patches = _patch_interrupt_payload()
        terminal = ("failed", "executor_superseded", "detail", {"n": {"tokens": 1}})

        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patch.object(executor, "_frozen_gated_check_modes", return_value=[]),
            patch.object(executor, "_create_interrupt_gate", new=AsyncMock(return_value=("P", True))),
            patch("farna.core.pipeline_engine.executor._terminal_failure", return_value=terminal),
        ):
            result = await executor._handle_graph_interrupt(object(), state, ctx)

        assert result == terminal
        broker.publish.assert_not_called()

    async def test_claim_token_clears_dispatch_before_parking(self) -> None:
        executor = _executor()
        executor._claim_token = "claim-token"
        broker = MagicMock()
        state = _StreamState(node_token_usage={})
        org_id = uuid.uuid4()
        ctx = _stream_ctx(pipeline_id=uuid.uuid4(), org_id=org_id, broker=broker)
        patches = _patch_interrupt_payload()
        clear_marker = AsyncMock()

        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patch("farna.core.runner_capacity.mark_runner_dispatch_cleared_at_hitl", clear_marker),
            patch.object(executor, "_frozen_gated_check_modes", return_value=[]),
            patch.object(executor, "_create_interrupt_gate", new=AsyncMock(return_value=("P", False))),
            patch.object(executor, "_dispatch_hitl_awaiting", new=AsyncMock()),
        ):
            result = await executor._handle_graph_interrupt(object(), state, ctx)

        assert result[0] == "awaiting_human"
        clear_marker.assert_awaited_once()
        assert clear_marker.await_args.kwargs["claim_token"] == "claim-token"


# --------------------------------------------------------------------------- #
# hitl: dispatch cancellation                                                #
# --------------------------------------------------------------------------- #
class TestDispatchHitlAwaitingCancellation:
    async def test_cancellation_propagates(self) -> None:
        notifier = MagicMock()
        notifier.dispatch_event = AsyncMock(side_effect=asyncio.CancelledError)
        executor = _executor()
        executor._notifier = notifier

        with pytest.raises(asyncio.CancelledError):
            await executor._dispatch_hitl_awaiting(
                org_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                review_id="gate-1",
                pipeline_name="P",
                team_id=None,
            )
