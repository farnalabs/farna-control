"""Executor wiring tests for the Review a PR onboarding job."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.connectors.base import ConnectorPartialWriteError, ConnectorQuery, ConnectorResult
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.library_service import onboarding_review_pr as bundle
from farna.core.onboarding_jobs.contracts import JobKind
from farna.core.onboarding_jobs.deliver_ticket import DELIVER_INPUT_SCHEMA, DeliverValidationError
from farna.core.onboarding_jobs.idempotency import OperationRecord, operation_key
from farna.core.onboarding_jobs.review_pr import ReviewJobError
from farna.core.onboarding_jobs.review_pr_runtime import ReviewJobOnboardingOutcome
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.run_execute import (
    _resolve_onboarding_placeholder_node,
    _resolve_onboarding_policy,
)

_GRAPH_NODES = bundle.REVIEW_PIPELINE["graph_nodes"]


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


def _mock_session_factory() -> MagicMock:
    factory = MagicMock()
    session = MagicMock()
    transaction = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=None)
    session.begin = MagicMock(return_value=transaction)
    session.execute = AsyncMock()
    factory.return_value = session
    return factory


@pytest.fixture(autouse=True)
def _background_grant() -> Any:
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        yield


class _ForgeConnector:
    def __init__(self, *, post_error: Exception | None = None) -> None:
        self.queries: list[ConnectorQuery] = []
        self.writes: list[Any] = []
        self.post_error = post_error

    async def query(self, query: ConnectorQuery) -> ConnectorResult:
        self.queries.append(query)
        resource = query.resource
        if resource == "pull":
            return ConnectorResult(
                records=[
                    {
                        "number": 7,
                        "title": "Add feature",
                        "state": "open",
                        "merged": False,
                        "head": {"ref": "feature", "sha": "abc1234"},
                        "base": {"ref": "main"},
                        "html_url": "https://forge.test/acme/repo/pull/7",
                    }
                ]
            )
        if resource == "pr_diff":
            return ConnectorResult(records=[{"diff": "diff --git a/src/app.py b/src/app.py\n+value = 1\n"}])
        if resource == "pr_files":
            return ConnectorResult(records=[{"filename": "src/app.py", "status": "modified"}])
        if resource == "file":
            return ConnectorResult(records=[{"path": "src/app.py", "content": "value = 1\n"}])
        if resource == "checks":
            return ConnectorResult(records=[{"name": "unit", "status": "completed", "conclusion": "success"}])
        if resource == "pull_reviews":
            return ConnectorResult(records=[])
        raise AssertionError(f"unexpected query resource: {resource}")

    async def write_code_source(self, payload: Any) -> dict[str, Any]:
        self.writes.append(payload)
        if self.post_error is not None:
            raise self.post_error
        return {"id": 77}


class _ConnectorHub:
    def __init__(self, connector: _ForgeConnector, connector_id: uuid.UUID) -> None:
        self._connector = connector
        self._id = connector_id

    def get(self, connector_id: uuid.UUID) -> _ForgeConnector:
        if connector_id != self._id:
            raise ConnectorNotFoundError(connector_id)
        return self._connector


class _Backend:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.invocations: list[Any] = []

    async def invoke(self, messages: Any) -> Any:
        self.invocations.append(messages)
        if self.error is not None:
            raise self.error
        payload = {
            "decision": "comment",
            "summary": "One nit.",
            "findings": [{"severity": "minor", "file": "src/app.py", "line": 1, "comment": "Nit."}],
        }
        return SimpleNamespace(content=json.dumps(payload), usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})


class _ModelHub:
    def __init__(self, backend: _Backend, backend_id: uuid.UUID) -> None:
        self._backend = backend
        self._id = backend_id
        self.calls = 0

    async def get(self, backend_id: uuid.UUID) -> _Backend:
        self.calls += 1
        if backend_id != self._id:
            raise AssertionError("unexpected backend id")
        return self._backend


def _executor() -> PipelineExecutor:
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = _mock_session_factory()
    executor._node_timeouts = {}
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    executor._finalize_then_publish_completed = AsyncMock(return_value=SimpleNamespace(status="complete"))
    return executor


def _wiring(
    *,
    connector: _ForgeConnector | None = None,
    backend_error: Exception | None = None,
) -> tuple[Any, ...]:
    connector_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    connector = connector or _ForgeConnector()
    backend = _Backend(backend_error)
    connector_hub = _ConnectorHub(connector, connector_id)
    model_hub = _ModelHub(backend, backend_id)
    connector_row = SimpleNamespace(id=connector_id, visibility="org", owner_team_id=None)
    backend_row = SimpleNamespace(id=backend_id, status="active", tier="standard", credentials_ciphertext=b"x", visibility="org", owner_team_id=None)
    return (
        connector,
        backend,
        connector_hub,
        model_hub,
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[connector_row])),
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_model_backend_rows", AsyncMock(return_value=[backend_row])),
        patch("farna.core.onboarding_jobs.review_pr_runtime._emit_audit_event", AsyncMock()),
    )


async def _execute(
    executor: PipelineExecutor,
    *,
    connector_hub: Any,
    model_hub: Any,
    graph_json: dict[str, Any] | None = None,
    scope: Any = None,
    records: list[OperationRecord] | None = None,
    run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    if records is not None:
        executor._load_onboarding_operation_records = AsyncMock(return_value=tuple(records))
    await executor._execute_onboarding_job_run(
        run_id=run_id if run_id is not None else uuid.uuid4(),
        org_id=uuid.uuid4(),
        pipeline_id=uuid.uuid4(),
        graph_json=graph_json if graph_json is not None else {"nodes": list(_GRAPH_NODES), "edges": []},
        snapshot=SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG)),
        input_payload={"provider": "github", "owner": "acme", "repository": "repo", "pull_number": "7"},
        node_type_map={"review-pr": "manual"},
        model_backend_hub=model_hub,
        connector_hub=connector_hub,
        scope=scope,
    )
    return dict(executor._finalize_then_publish_completed.await_args.kwargs)


def test_resolve_onboarding_policy_accepts_review_a_pr_and_placeholder_accepts_the_review_node() -> None:
    snapshot = SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG))
    policy, policy_error, applies = _resolve_onboarding_policy(snapshot)
    assert policy is not None
    assert policy_error is None
    assert applies is True
    assert policy.job is JobKind.REVIEW_A_PR
    assert _resolve_onboarding_placeholder_node({"nodes": list(_GRAPH_NODES), "edges": []}, job=policy.job) == "review-pr"
    assert _resolve_onboarding_placeholder_node({"nodes": list(_GRAPH_NODES), "edges": []}, job=JobKind.REVIEW_A_PR) == "review-pr"


def test_placeholder_validation_still_refuses_multi_node_edge_and_wrong_type_review_graphs() -> None:
    node = dict(_GRAPH_NODES[0])
    bad_graphs: list[Any] = [
        {"nodes": [node, dict(node)], "edges": []},
        {"nodes": [node], "edges": [{"id": "e"}]},
        {"nodes": [{**node, "node_type": "agent"}]},
        {"nodes": [{**node, "input_schema_json": {"type": "object"}}]},
    ]
    for graph in bad_graphs:
        with pytest.raises(DeliverValidationError, match="onboarding job"):
            _resolve_onboarding_placeholder_node(graph, job=JobKind.REVIEW_A_PR)


def test_placeholder_validation_binds_the_input_schema_to_the_job_kind() -> None:
    deliver_node = {"id": "deliver-ticket", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}
    review_node = dict(_GRAPH_NODES[0])
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node({"nodes": [deliver_node], "edges": []}, job=JobKind.REVIEW_A_PR)
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node({"nodes": [review_node], "edges": []}, job=JobKind.DELIVER_A_TICKET)
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node({"nodes": [review_node], "edges": []}, job=JobKind.FIND_AND_FIX)
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node({"nodes": [review_node], "edges": []}, job="unknown-job")


async def test_executor_review_job_end_to_end_posts_the_review_through_the_runtime() -> None:
    connector, backend, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring()
    executor = _executor()
    progress = MagicMock()
    executor.on_first_progress = progress
    with connector_rows, model_rows, audit:
        kwargs = await _execute(executor, connector_hub=connector_hub, model_hub=model_hub)
    assert kwargs["final_status"] == "complete"
    assert kwargs["error_code"] is None
    progress.assert_called_once()
    output = kwargs["completed_node_outputs"]["review-pr"]
    assert output["status"] == "posted"
    assert output["review_id"] == "77"
    assert output["operation_records"][0]["identifier"] == "77"
    assert output["model_tokens_total"] == 15
    assert output["observed"]["model_usage"]["total_tokens"] == 15
    assert kwargs["node_token_usage"]["review-pr"]["total_tokens"] == 15
    assert len(connector.writes) == 1
    write = connector.writes[0]
    assert write.resource == "pr_review"
    assert write.data["event"] == "COMMENT"
    assert "One nit." in write.data["body"]
    assert "farna-onboarding-review:" in write.data["body"]
    assert len(backend.invocations) == 1
    assert model_hub.calls == 1


async def test_executor_review_job_records_generated_not_posted_failure() -> None:
    from farna.connectors.code_source import CodeSourceError

    connector = _ForgeConnector(post_error=CodeSourceError("provider exploded"))
    _, _, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring(connector=connector)
    executor = _executor()
    with connector_rows, model_rows, audit:
        kwargs = await _execute(executor, connector_hub=connector_hub, model_hub=model_hub)
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "review.generated_not_posted"
    assert kwargs["error_detail"] == "review generated, not posted"
    output = kwargs["completed_node_outputs"]["review-pr"]
    assert output["status"] == "generated_not_posted"
    assert output["review"]["decision"] == "comment"


async def test_executor_review_job_records_partial_post_failure() -> None:
    connector = _ForgeConnector(post_error=ConnectorPartialWriteError("note failed", posted_id="12"))
    _, _, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring(connector=connector)
    executor = _executor()
    with connector_rows, model_rows, audit:
        kwargs = await _execute(executor, connector_hub=connector_hub, model_hub=model_hub)
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "review.partially_posted"
    output = kwargs["completed_node_outputs"]["review-pr"]
    assert output["status"] == "partially_posted"
    assert output["evidence"]["posted_id"] == "12"


async def test_executor_review_job_maps_a_runtime_refusal_to_a_review_error_code() -> None:
    from farna.core.model_backend_hub import BackendUnavailableError

    _, _, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring(backend_error=BackendUnavailableError("down"))
    executor = _executor()
    with connector_rows, model_rows, audit:
        kwargs = await _execute(executor, connector_hub=connector_hub, model_hub=model_hub)
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "review.model_backend_unavailable"
    assert "ReviewJobError" in kwargs["error_detail"]
    assert not kwargs["completed_node_outputs"]


async def test_executor_review_job_maps_target_refusal_and_placeholder_validation() -> None:
    _, _, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring()
    executor = _executor()
    with patch(
        "farna.core.onboarding_jobs.review_pr_runtime.run_review_pr_onboarding_job",
        AsyncMock(side_effect=ReviewJobError("closed", error_code="review_target_closed")),
    ):
        await executor._execute_onboarding_job_run(
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            graph_json={"nodes": list(_GRAPH_NODES), "edges": []},
            snapshot=SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG)),
            input_payload={},
            node_type_map={},
            model_backend_hub=model_hub,
            connector_hub=connector_hub,
        )
    kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert kwargs["error_code"] == "review.target_closed"
    executor._finalize_then_publish_completed.reset_mock()
    with connector_rows, model_rows, audit:
        kwargs = await _execute(
            executor,
            connector_hub=connector_hub,
            model_hub=model_hub,
            graph_json={"nodes": [dict(_GRAPH_NODES[0]), dict(_GRAPH_NODES[0])], "edges": []},
        )
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "review.validation_failed"
    assert "placeholder node" in kwargs["error_detail"]


async def test_executor_review_job_skips_duplicate_post_when_a_record_is_loaded() -> None:
    connector, _, connector_hub, model_hub, connector_rows, model_rows, audit = _wiring()
    executor = _executor()
    run_id = uuid.uuid4()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="acme/repo#7", operation="review.post", run_id=str(run_id))
    records = [OperationRecord(key=key, operation="review.post", identifier="55")]
    with connector_rows, model_rows, audit:
        kwargs = await _execute(
            executor,
            connector_hub=connector_hub,
            model_hub=model_hub,
            scope=SimpleNamespace(run_id=run_id),
            records=records,
            run_id=run_id,
        )
    assert kwargs["final_status"] == "complete"
    output = kwargs["completed_node_outputs"]["review-pr"]
    assert output["status"] == "already_posted"
    assert output["review_id"] == "55"
    assert not connector.writes


async def test_executor_review_attempt_handles_failure_outcome_without_placeholder_scope() -> None:
    from farna.core.onboarding_jobs.review_pr import REVIEW_STATUS_PARTIALLY_POSTED

    executor = _executor()
    completed: dict[str, Any] = {}
    outcome = ReviewJobOnboardingOutcome(
        status=REVIEW_STATUS_PARTIALLY_POSTED,
        message="review partially posted",
        review={"decision": "comment"},
        evidence={"target": "acme/repo#7"},
        operation_key="key",
        review_id=None,
        review_url=None,
        operation_records=(),
        audits=(),
        observed={"model_usage": None},
        failure_code="review.partially_posted",
    )
    with patch("farna.core.onboarding_jobs.review_pr_runtime.run_review_pr_onboarding_job", AsyncMock(return_value=outcome)):
        usage, final_status, error_code, error_detail = await executor._run_review_onboarding_job_attempt(
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            pipeline_id=uuid.uuid4(),
            input_payload={},
            policy=SimpleNamespace(job=JobKind.REVIEW_A_PR),
            graph_json={"nodes": list(_GRAPH_NODES), "edges": []},
            completed_node_outputs=completed,
            model_backend_hub=None,
            connector_hub=None,
            pipeline_owner_team_id=None,
            scope=None,
        )
    assert usage is None
    assert final_status == "failed"
    assert error_code == "review.partially_posted"
    assert error_detail == "review partially posted"
    assert completed["review-pr"]["status"] == "partially_posted"
