"""Terminal-status notifications wired by FAR-2138.

``run_stalled``, ``budget_exceeded`` and ``check_blocked`` were declared notifier
constants with full in-app render configs but NO ``dispatch_event`` call site, so
they could never fire — an operator could subscribe to ``run_stalled`` /
``budget_exceeded`` (both webhook-subscribable) and never hear anything.

These tests pin the wiring in the executor's ONE shared terminalization tail and
prove the emitted payload renders through the REAL mapper templates, not merely
that dispatch was called:

* stalled / budget_exceeded are resolved from the COMMITTED run row, so the
  per-agent token budget override applied inside ``finalize_cost`` is observed
  even when the pre-finalize status was something else;
* check_blocked is the status+error_code pair ``check_failed`` / ``check_blocked``;
* a failure-isolated dispatch never blocks or alters the terminal write.

FAR-2888 adds the hard-stop terminal verdict publish to the same tail. Those
tests drive the REAL ``_publish_terminal_verdict`` (only the session, the fresh
hub and the log are substituted), so removing the tail's wiring — or moving the
publish to the live pipeline instead of the run's frozen snapshot — fails them.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.notifier.event_mapper import (
    _ACTION_URL_TEMPLATES,
    _BODY_TEMPLATES,
    _TITLE_TEMPLATES,
    NotificationEventMapper,
)
from farna.core.pipeline_engine import executor as executor_mod
from farna.core.pipeline_engine.executor import PipelineExecutor

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


@asynccontextmanager
async def _begin_cm() -> Any:
    yield None


def _make_session_factory() -> MagicMock:
    session = AsyncMock(spec=AsyncSession)
    # A fresh CM per call: finalization enters more than one session on the
    # same factory, and an async-generator CM cannot be entered twice.
    session.begin = MagicMock(side_effect=lambda: _begin_cm())
    # The FAR-2888 snapshot read: a default run has no terminal_verdict config,
    # so the publisher returns without touching a connector.
    snapshot = MagicMock()
    snapshot.graph_json = {"nodes": []}
    snapshot.run_context_defaults = {}
    result = MagicMock()
    result.scalars.return_value.first.return_value = snapshot
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _ctx() -> Any:
        yield session

    return MagicMock(side_effect=lambda: _ctx())


def _run_row(
    *,
    status: str,
    error_code: str | None,
    snapshot_id: uuid.UUID | None = None,
    input_payload: dict[str, Any] | None = None,
    error_detail: str | None = None,
) -> MagicMock:
    run = MagicMock()
    run.status = status
    run.error_code = error_code
    run.snapshot_id = snapshot_id or uuid.uuid4()
    run.input_payload = input_payload
    run.error_detail = error_detail
    return run


def _finalize_args(
    run_id: uuid.UUID,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    *,
    final_status: str,
    error_code: str | None,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "org_id": org_id,
        "pipeline_id": pipeline_id,
        "node_type_map": {},
        "final_status": final_status,
        "error_code": error_code,
        "error_detail": None,
        "node_token_usage": {},
        "completed_node_outputs": {},
        "node_ids": set(),
    }


def _executor_with_notifier(notifier: Any) -> PipelineExecutor:
    executor = PipelineExecutor(MagicMock(), notifier=notifier)
    executor._session_factory = _make_session_factory()  # type: ignore[assignment]
    # Keep the helper's DB read out of every dispatch test.
    executor._notification_pipeline_name = AsyncMock(return_value="My Pipeline")  # type: ignore[method-assign]
    return executor


async def _drive_finalize(
    executor: PipelineExecutor,
    *,
    final_run: MagicMock,
    final_status: str,
    error_code: str | None,
    run_id: uuid.UUID | None = None,
    pipeline_id: uuid.UUID | None = None,
) -> MagicMock:
    """Drive ``_finalize_run_after_stream`` with its DB-facing tail patched out."""
    run_id = run_id or uuid.uuid4()
    pipeline_id = pipeline_id or uuid.uuid4()
    with (
        patch.object(executor, "_compute_run_work_intact", return_value=None),
        patch.object(executor, "_load_stored_node_columns", new=AsyncMock(return_value=({}, {}))),
        patch.object(executor, "_run_post_terminal_evidence_probes", new=AsyncMock()),
        patch.object(executor, "_seal_run_teardown", new=AsyncMock()),
        patch.object(executor, "_record_check_blocked_audit", new=AsyncMock()),
        patch.object(executor, "_compensate_blocked_run_best_effort", new=AsyncMock()),
        patch("farna.core.pipeline_engine.executor.finalize_cost", new=AsyncMock()),
        patch("farna.core.pipeline_engine.executor.get_run", new=AsyncMock(return_value=final_run)),
    ):
        returned = await executor._finalize_run_after_stream(**_finalize_args(run_id, _ORG_ID, pipeline_id, final_status=final_status, error_code=error_code))
    assert returned is final_run
    return final_run


def _render(event_type: str, payload: dict[str, Any]) -> tuple[str, str, str | None]:
    """Render through the REAL mapper templates — the same path a notification takes."""
    mapper = NotificationEventMapper()
    title = mapper._resolve_template(_TITLE_TEMPLATES[event_type], payload)
    body = mapper._resolve_template(_BODY_TEMPLATES[event_type], payload)
    action = _ACTION_URL_TEMPLATES[event_type]
    action_url = mapper._resolve_template(action, payload) if action is not None else None
    return title, body, action_url


@pytest.mark.asyncio
async def test_finalize_dispatches_run_stalled_with_a_renderable_payload() -> None:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    run_id = uuid.uuid4()
    final_run = _run_row(status="stalled", error_code="executor_stalled")

    await _drive_finalize(
        executor,
        final_run=final_run,
        final_status="stalled",
        error_code="executor_stalled",
        run_id=run_id,
    )

    assert notifier.dispatch_event.await_count == 1
    kwargs = notifier.dispatch_event.await_args.kwargs
    assert kwargs["org_id"] == _ORG_ID
    assert kwargs["event_type"] == "run_stalled"
    assert kwargs["run_id"] == run_id
    assert kwargs["payload"] == {
        "run_id": str(run_id),
        "error_code": "executor_stalled",
        "pipeline_name": "My Pipeline",
    }
    title, body, action_url = _render("run_stalled", kwargs["payload"])
    assert title == "Run stalled — My Pipeline"
    assert "My Pipeline" in body
    assert action_url == f"/runs/{run_id}"


@pytest.mark.asyncio
async def test_finalize_dispatches_budget_exceeded_read_from_the_committed_row() -> None:
    """The budget override lands INSIDE finalize_cost, so the pre-finalize
    ``final_status`` is not the signal — the committed row is."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    run_id = uuid.uuid4()
    # A failed run that also blew its per-agent token budget finalizes
    # ``budget_exceeded``: the committed row differs from the passing local.
    # ``sandbox.no_output_json`` is retryable, so it never arms the unrelated
    # ``run_failed`` dispatch.
    final_run = _run_row(status="budget_exceeded", error_code="budget_exceeded")

    await _drive_finalize(
        executor,
        final_run=final_run,
        final_status="failed",
        error_code="sandbox.no_output_json",
        run_id=run_id,
    )

    assert notifier.dispatch_event.await_count == 1
    kwargs = notifier.dispatch_event.await_args.kwargs
    assert kwargs["event_type"] == "budget_exceeded"
    assert kwargs["run_id"] == run_id
    assert kwargs["payload"] == {
        "run_id": str(run_id),
        "error_code": "budget_exceeded",
        "pipeline_name": "My Pipeline",
    }
    title, body, action_url = _render("budget_exceeded", kwargs["payload"])
    assert title == "Budget exceeded — My Pipeline"
    assert "My Pipeline" in body
    assert action_url == f"/runs/{run_id}"


@pytest.mark.asyncio
async def test_finalize_dispatches_check_blocked_for_a_guardrail_blocked_run() -> None:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    run_id = uuid.uuid4()
    final_run = _run_row(status="check_failed", error_code="check_blocked")

    await _drive_finalize(
        executor,
        final_run=final_run,
        final_status="check_failed",
        error_code="check_blocked",
        run_id=run_id,
    )

    assert notifier.dispatch_event.await_count == 1
    kwargs = notifier.dispatch_event.await_args.kwargs
    assert kwargs["event_type"] == "check_blocked"
    assert kwargs["run_id"] == run_id
    assert kwargs["payload"] == {
        "run_id": str(run_id),
        "error_code": "check_blocked",
        "pipeline_name": "My Pipeline",
    }
    title, body, action_url = _render("check_blocked", kwargs["payload"])
    assert title == "Check blocked — My Pipeline"
    assert "My Pipeline" in body
    assert action_url == f"/runs/{run_id}"


@pytest.mark.asyncio
async def test_finalize_dispatches_nothing_for_a_completed_run() -> None:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)

    await _drive_finalize(
        executor,
        final_run=_run_row(status="complete", error_code=None),
        final_status="complete",
        error_code=None,
    )

    notifier.dispatch_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_finalize_dispatches_nothing_for_a_non_block_check_failure() -> None:
    """Only the ``check_blocked`` pair carries the event — a plain check failure does not."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)

    await _drive_finalize(
        executor,
        final_run=_run_row(status="check_failed", error_code="check.failed"),
        final_status="check_failed",
        error_code="check.failed",
    )

    notifier.dispatch_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_skips_without_a_notifier() -> None:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = PipelineExecutor(MagicMock(), notifier=notifier)
    executor._notifier = None

    await executor._dispatch_terminal_status_notification(
        org_id=_ORG_ID,
        run_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        final_run=_run_row(status="stalled", error_code="executor_stalled"),
    )

    notifier.dispatch_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_failure_is_isolated_and_logged() -> None:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock(side_effect=RuntimeError("boom"))
    executor = _executor_with_notifier(notifier)

    with patch("farna.core.pipeline_engine.executor._log.exception") as mock_exc:
        await executor._dispatch_terminal_status_notification(
            org_id=_ORG_ID,
            run_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            final_run=_run_row(status="stalled", error_code="executor_stalled"),
        )

    assert notifier.dispatch_event.await_count == 1
    mock_exc.assert_called_once()
    assert mock_exc.call_args.args[0] == "pipeline.terminal_status_notification_failed"


@pytest.mark.asyncio
async def test_payload_omits_pipeline_name_when_the_lookup_fails() -> None:
    """A failed name lookup degrades the rendered title to the mapper's own
    ``[unknown]`` fallback rather than a ``KeyError`` or a lost notification."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    executor._notification_pipeline_name = AsyncMock(return_value=None)  # type: ignore[method-assign]
    run_id = uuid.uuid4()

    await executor._dispatch_terminal_status_notification(
        org_id=_ORG_ID,
        run_id=run_id,
        pipeline_id=uuid.uuid4(),
        final_run=_run_row(status="budget_exceeded", error_code="budget_exceeded"),
    )

    payload = notifier.dispatch_event.await_args.kwargs["payload"]
    assert payload == {"run_id": str(run_id), "error_code": "budget_exceeded"}
    title, _, _ = _render("budget_exceeded", payload)
    assert title == "Budget exceeded — [unknown]"


@pytest.mark.asyncio
async def test_dispatch_skips_when_the_committed_status_is_not_a_string() -> None:
    """A row whose status is missing/None carries no known terminal event."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    final_run = _run_row(status="stalled", error_code="executor_stalled")
    final_run.status = None

    await executor._dispatch_terminal_status_notification(
        org_id=_ORG_ID,
        run_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        final_run=final_run,
    )

    notifier.dispatch_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_payload_omits_error_code_when_the_run_has_none() -> None:
    """``error_code`` is optional in the payload — a status-only event still renders."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    run_id = uuid.uuid4()

    await executor._dispatch_terminal_status_notification(
        org_id=_ORG_ID,
        run_id=run_id,
        pipeline_id=uuid.uuid4(),
        final_run=_run_row(status="stalled", error_code=None),
    )

    payload = notifier.dispatch_event.await_args.kwargs["payload"]
    assert payload == {"run_id": str(run_id), "pipeline_name": "My Pipeline"}
    title, _, _ = _render("run_stalled", payload)
    assert title == "Run stalled — My Pipeline"


@pytest.mark.asyncio
async def test_dispatch_propagates_cancellation() -> None:
    """Cancellation is never swallowed — it must unwind the executor's task."""
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock(side_effect=asyncio.CancelledError())
    executor = _executor_with_notifier(notifier)

    with pytest.raises(asyncio.CancelledError):
        await executor._dispatch_terminal_status_notification(
            org_id=_ORG_ID,
            run_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            final_run=_run_row(status="stalled", error_code="executor_stalled"),
        )


# ---------------------------------------------------------------------------
# FAR-2888: the hard-stop terminal verdict publish (shared finalization tail)
# ---------------------------------------------------------------------------


def _verdict_graph(
    instance_id: uuid.UUID,
    *,
    operation: str = "write",
    resource: str = "commit_status",
) -> dict[str, Any]:
    """The recipe shape: a connector write node with data placeholders."""
    return {
        "nodes": [
            {
                "id": "publish-verdict",
                "node_type": "connector",
                "connector_binding": {
                    "instance_id": str(instance_id),
                    "operation": operation,
                    "resource": resource,
                    "data": {
                        "repo": "",
                        "sha": "",
                        "state": "success",
                        "context": "farna-control/verdict",
                    },
                },
            }
        ]
    }


def _verdict_snapshot(
    *,
    instance_id: uuid.UUID,
    operation: str = "write",
    resource: str = "commit_status",
    configured: bool = True,
) -> MagicMock:
    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    snapshot.graph_json = _verdict_graph(instance_id, operation=operation, resource=resource)
    snapshot.run_context_defaults = {"terminal_verdict": {"node_id": "publish-verdict"}} if configured else {}
    return snapshot


def _recording_hub() -> tuple[MagicMock, AsyncMock]:
    connector = MagicMock()
    connector.credential_class = "static"
    connector.with_agent_identity = MagicMock(return_value=connector)
    connector.with_issued_credential = MagicMock(return_value=connector)
    connector.issue_connector_credential = AsyncMock(return_value=None)
    connector.revoke_connector_credential = AsyncMock(return_value=True)
    connector.write = AsyncMock(return_value={"check": {"state": "failure"}})
    hub = MagicMock()
    hub.get = MagicMock(return_value=connector)
    return hub, connector.write


def _make_snapshot_session_factory(snapshot: Any) -> MagicMock:
    """A session factory whose one SELECT resolves the run's snapshot row."""
    session = AsyncMock(spec=AsyncSession)
    session.begin = MagicMock(side_effect=lambda: _begin_cm())
    result = MagicMock()
    result.scalars.return_value.first.return_value = snapshot
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _ctx() -> Any:
        yield session

    return MagicMock(side_effect=lambda: _ctx())


def _executor_with_verdict_publisher(snapshot: Any, hub: Any) -> PipelineExecutor:
    notifier = MagicMock()
    notifier.dispatch_event = AsyncMock()
    executor = _executor_with_notifier(notifier)
    executor._session_factory = _make_snapshot_session_factory(snapshot)  # type: ignore[assignment]
    executor._init_connector_hub = AsyncMock(return_value=hub)  # type: ignore[method-assign]
    return executor


@contextmanager
def _publisher_boundary(*, teardown: AsyncMock, log: MagicMock) -> Any:
    """Substitute the publisher's collaborators, keeping the real method.

    ``get_pipeline`` raises: the publisher must read the run's frozen SNAPSHOT,
    so any read of the live pipeline row is a test failure.
    """
    with (
        patch.object(executor_mod, "set_rls_org", new=AsyncMock()),
        patch.object(executor_mod, "set_rls_execution_context", new=AsyncMock()),
        patch.object(executor_mod, "_teardown_hub", new=teardown),
        patch.object(executor_mod, "set_connector_hub", new=MagicMock()),
        patch.object(executor_mod, "get_pipeline", new=MagicMock(side_effect=AssertionError("live pipeline read"))),
        patch.object(executor_mod, "_log", new=log),
    ):
        yield


@pytest.mark.asyncio
async def test_finalize_publishes_the_terminal_verdict_from_the_frozen_snapshot() -> None:
    """A hard-stop run publishes ``failure`` to the node's connector.

    The config and binding both come from the SNAPSHOT (``get_pipeline`` raises
    if touched), the run's committed input fills the data placeholders, and the
    forced verdict overrides the binding's ``state: success`` placeholder.
    """
    instance_id = uuid.uuid4()
    snapshot = _verdict_snapshot(instance_id=instance_id)
    hub, write = _recording_hub()
    executor = _executor_with_verdict_publisher(snapshot, hub)
    final_run = _run_row(
        status="check_failed",
        error_code="check_blocked",
        input_payload={"repo": "acme/thing", "sha": "deadbeef"},
        error_detail="check 'no-secrets' blocked the run",
    )
    teardown = AsyncMock()
    log = MagicMock()

    with _publisher_boundary(teardown=teardown, log=log):
        returned = await _drive_finalize(
            executor,
            final_run=final_run,
            final_status="check_failed",
            error_code="check_blocked",
        )

    assert returned is final_run
    write.assert_awaited_once()
    payload = write.await_args.args[0]
    assert payload.resource == "commit_status"
    assert payload.data["state"] == "failure"
    assert payload.data["repo"] == "acme/thing"
    assert payload.data["sha"] == "deadbeef"
    assert payload.data["context"] == "farna-control/verdict"
    assert "no-secrets" in payload.data["description"]
    hub.get.assert_called_once_with(instance_id)
    # FAR-2888 MAJOR 3: the fresh hub is built from the run's SNAPSHOT graph, so
    # it applies the same deny-by-default fetch scope the run-start path does
    # rather than decrypting every active connector in the organisation.
    executor._init_connector_hub.assert_awaited_once_with(  # type: ignore[attr-defined]
        _ORG_ID,
        graph_json=snapshot.graph_json,
    )
    teardown.assert_awaited_once_with(hub)
    log.exception.assert_not_called()
    log.error.assert_not_called()


@pytest.mark.asyncio
async def test_finalize_verdict_publish_failure_leaves_the_committed_status_alone() -> None:
    """A publish failure is logged, never raised, and never re-writes status."""
    hub, write = _recording_hub()
    write.side_effect = RuntimeError("connector down")
    executor = _executor_with_verdict_publisher(_verdict_snapshot(instance_id=uuid.uuid4()), hub)
    final_run = _run_row(status="check_failed", error_code="check_blocked", error_detail="blocked")
    teardown = AsyncMock()
    log = MagicMock()

    with _publisher_boundary(teardown=teardown, log=log):
        returned = await _drive_finalize(
            executor,
            final_run=final_run,
            final_status="check_failed",
            error_code="check_blocked",
        )

    assert returned is final_run
    assert final_run.status == "check_failed"
    assert final_run.error_code == "check_blocked"
    write.assert_awaited_once()
    teardown.assert_awaited_once_with(hub)
    assert log.exception.call_args.args[0] == "pipeline.terminal_verdict_publish_failed"


@pytest.mark.asyncio
async def test_finalize_verdict_publish_skipped_when_not_configured() -> None:
    hub, write = _recording_hub()
    executor = _executor_with_verdict_publisher(_verdict_snapshot(instance_id=uuid.uuid4(), configured=False), hub)
    teardown = AsyncMock()
    log = MagicMock()

    with _publisher_boundary(teardown=teardown, log=log):
        await _drive_finalize(
            executor,
            final_run=_run_row(status="check_failed", error_code="check_blocked"),
            final_status="check_failed",
            error_code="check_blocked",
        )

    write.assert_not_awaited()
    hub.get.assert_not_called()
    executor._init_connector_hub.assert_not_awaited()  # type: ignore[attr-defined]
    teardown.assert_not_awaited()
    log.error.assert_not_called()
    log.exception.assert_not_called()


@pytest.mark.asyncio
async def test_finalize_verdict_publish_logs_and_skips_an_invalid_config() -> None:
    """A non-write binding is refused at terminalization: no publish, no crash."""
    hub, write = _recording_hub()
    snapshot = _verdict_snapshot(instance_id=uuid.uuid4(), operation="query")
    executor = _executor_with_verdict_publisher(snapshot, hub)
    teardown = AsyncMock()
    log = MagicMock()

    with _publisher_boundary(teardown=teardown, log=log):
        returned = await _drive_finalize(
            executor,
            final_run=_run_row(status="check_failed", error_code="check_blocked"),
            final_status="check_failed",
            error_code="check_blocked",
        )

    assert returned.status == "check_failed"
    write.assert_not_awaited()
    teardown.assert_not_awaited()
    log.error.assert_called_once()
    assert log.error.call_args.args[0] == "pipeline.terminal_verdict_config_invalid"
    assert "write" in log.error.call_args.kwargs["extra"]["reason"]


@pytest.mark.asyncio
async def test_finalize_verdict_publish_logs_and_skips_an_unsupported_resource() -> None:
    """A write node whose resource is not ``commit_status`` is refused: the
    forced verdict must never be injected into an unrelated write."""
    hub, write = _recording_hub()
    snapshot = _verdict_snapshot(instance_id=uuid.uuid4(), resource="pr")
    executor = _executor_with_verdict_publisher(snapshot, hub)
    teardown = AsyncMock()
    log = MagicMock()

    with _publisher_boundary(teardown=teardown, log=log):
        returned = await _drive_finalize(
            executor,
            final_run=_run_row(status="check_failed", error_code="check_blocked"),
            final_status="check_failed",
            error_code="check_blocked",
        )

    assert returned.status == "check_failed"
    write.assert_not_awaited()
    teardown.assert_not_awaited()
    log.error.assert_called_once()
    assert log.error.call_args.args[0] == "pipeline.terminal_verdict_config_invalid"
    assert "commit_status" in log.error.call_args.kwargs["extra"]["reason"]


@pytest.mark.asyncio
async def test_finalize_verdict_publish_skipped_for_a_non_blocked_check_failure() -> None:
    """Only ``check_blocked`` publishes — a plain check failure has no gate to name."""
    hub, write = _recording_hub()
    executor = _executor_with_verdict_publisher(_verdict_snapshot(instance_id=uuid.uuid4()), hub)

    with _publisher_boundary(teardown=AsyncMock(), log=MagicMock()):
        await _drive_finalize(
            executor,
            final_run=_run_row(status="check_failed", error_code="check.failed"),
            final_status="check_failed",
            error_code="check.failed",
        )

    write.assert_not_awaited()


# ---------------------------------------------------------------------------
# FAR-2888: a policy-gate pin-mismatch hard stop publishes after its commit
#
# The pin check terminalizes the run (``check_failed`` / ``check_blocked``) and
# returns from ``execute`` / ``resume`` BEFORE finalize, so it never reaches the
# shared finalization tail. The terminal verdict must STILL be published, and
# only after the terminalizing transaction committed.
# ---------------------------------------------------------------------------


def _make_tracking_session_factory(snapshot: Any, committed: dict[str, bool]) -> MagicMock:
    """A session factory whose ``begin().__aexit__`` records a committed write."""
    session = AsyncMock(spec=AsyncSession)

    def _begin() -> Any:
        @asynccontextmanager
        async def _cm() -> Any:
            yield None
            committed["value"] = True

        return _cm()

    session.begin = MagicMock(side_effect=_begin)
    result = MagicMock()
    result.scalars.return_value.first.return_value = snapshot
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _ctx() -> Any:
        yield session

    return MagicMock(side_effect=lambda: _ctx())


def _recording_verdict_hub(committed: dict[str, bool]) -> tuple[MagicMock, AsyncMock, list[bool]]:
    """A hub whose ``write`` records whether the block had committed yet."""
    observed: list[bool] = []

    async def _write(payload: Any) -> dict[str, Any]:
        observed.append(committed["value"])
        return {"check": {"state": payload.data.get("state")}}

    connector = MagicMock()
    connector.credential_class = "static"
    connector.with_agent_identity = MagicMock(return_value=connector)
    connector.with_issued_credential = MagicMock(return_value=connector)
    connector.issue_connector_credential = AsyncMock(return_value=None)
    connector.revoke_connector_credential = AsyncMock(return_value=True)
    connector.write = AsyncMock(side_effect=_write)
    hub = MagicMock()
    hub.get = MagicMock(return_value=connector)
    return hub, connector.write, observed


@pytest.mark.asyncio
async def test_execute_policy_pin_mismatch_publishes_the_terminal_verdict() -> None:
    instance_id = uuid.uuid4()
    snapshot = _verdict_snapshot(instance_id=instance_id)
    hub, write = _recording_hub()
    executor = _executor_with_verdict_publisher(snapshot, hub)
    halted = _run_row(
        status="check_failed",
        error_code="check_blocked",
        input_payload={"repo": "acme/thing", "sha": "deadbeef"},
        error_detail="policy gate 'fast-lane' changed since snapshot",
    )
    executor._execute_load_and_validate = AsyncMock(return_value=(MagicMock(), MagicMock(), snapshot, {"nodes": []}, {}))  # type: ignore[method-assign]
    executor._execute_policy_gate_pin = AsyncMock(return_value=halted)  # type: ignore[method-assign]

    with _publisher_boundary(teardown=AsyncMock(), log=MagicMock()):
        returned = await executor.execute(run_id=uuid.uuid4(), org_id=_ORG_ID, input_payload={})

    assert returned is halted
    write.assert_awaited_once()
    payload = write.await_args.args[0]
    assert payload.resource == "commit_status"
    assert payload.data["state"] == "failure"
    assert payload.data["repo"] == "acme/thing"
    assert payload.data["sha"] == "deadbeef"
    assert "fast-lane" in payload.data["description"]


@pytest.mark.asyncio
async def test_execute_policy_pin_mismatch_publish_failure_leaves_committed_status() -> None:
    hub, write = _recording_hub()
    write.side_effect = RuntimeError("connector down")
    executor = _executor_with_verdict_publisher(_verdict_snapshot(instance_id=uuid.uuid4()), hub)
    halted = _run_row(status="check_failed", error_code="check_blocked", error_detail="pin mismatch")
    executor._execute_load_and_validate = AsyncMock(return_value=(MagicMock(), MagicMock(), MagicMock(), {}, {}))  # type: ignore[method-assign]
    executor._execute_policy_gate_pin = AsyncMock(return_value=halted)  # type: ignore[method-assign]
    log = MagicMock()

    with _publisher_boundary(teardown=AsyncMock(), log=log):
        returned = await executor.execute(run_id=uuid.uuid4(), org_id=_ORG_ID, input_payload={})

    assert returned is halted
    assert returned.status == "check_failed"
    assert returned.error_code == "check_blocked"
    write.assert_awaited_once()
    assert log.exception.call_args.args[0] == "pipeline.terminal_verdict_publish_failed"


@pytest.mark.asyncio
async def test_resume_policy_pin_mismatch_publishes_after_the_phase_one_commit() -> None:
    snapshot = _verdict_snapshot(instance_id=uuid.uuid4())
    committed: dict[str, bool] = {"value": False}
    hub, write, observed = _recording_verdict_hub(committed)
    executor = PipelineExecutor(MagicMock())
    executor._session_factory = _make_tracking_session_factory(snapshot, committed)  # type: ignore[assignment]
    executor._init_connector_hub = AsyncMock(return_value=hub)  # type: ignore[method-assign]
    halted = _run_row(
        status="check_failed",
        error_code="check_blocked",
        input_payload={},
        error_detail="policy gate 'fast-lane' changed since snapshot",
    )
    executor._resume_load_and_validate = AsyncMock(return_value=(halted, None, None, None))  # type: ignore[method-assign]

    with _publisher_boundary(teardown=AsyncMock(), log=MagicMock()):
        returned = await executor.resume(
            run_id=uuid.uuid4(),
            org_id=_ORG_ID,
            resume_data={},
            claim_token=None,
            expected_claim_status=None,
            check_sandbox_capacity=False,
        )

    assert returned is halted
    # The publish observed the Phase 1 transaction already committed.
    assert observed == [True]
    # FAR-2888 MAJOR 3: the resume pin path returns before run-start initialised
    # the cached scope, so the publisher must pass the snapshot graph itself for
    # the hub to be scoped rather than org-wide.
    executor._init_connector_hub.assert_awaited_once_with(  # type: ignore[attr-defined]
        _ORG_ID,
        graph_json=snapshot.graph_json,
    )
    write.assert_awaited_once()
    payload = write.await_args.args[0]
    assert payload.data["state"] == "failure"
    assert "fast-lane" in payload.data["description"]


@pytest.mark.asyncio
async def test_resume_policy_pin_mismatch_publish_failure_leaves_committed_status() -> None:
    snapshot = _verdict_snapshot(instance_id=uuid.uuid4())
    committed: dict[str, bool] = {"value": False}
    hub, write, _observed = _recording_verdict_hub(committed)
    write.side_effect = RuntimeError("connector down")
    executor = PipelineExecutor(MagicMock())
    executor._session_factory = _make_tracking_session_factory(snapshot, committed)  # type: ignore[assignment]
    executor._init_connector_hub = AsyncMock(return_value=hub)  # type: ignore[method-assign]
    halted = _run_row(status="check_failed", error_code="check_blocked", error_detail="pin mismatch")
    executor._resume_load_and_validate = AsyncMock(return_value=(halted, None, None, None))  # type: ignore[method-assign]
    log = MagicMock()

    with _publisher_boundary(teardown=AsyncMock(), log=log):
        returned = await executor.resume(
            run_id=uuid.uuid4(),
            org_id=_ORG_ID,
            resume_data={},
            claim_token=None,
            expected_claim_status=None,
            check_sandbox_capacity=False,
        )

    assert returned is halted
    assert returned.status == "check_failed"
    assert returned.error_code == "check_blocked"
    write.assert_awaited_once()
    assert log.exception.call_args.args[0] == "pipeline.terminal_verdict_publish_failed"
