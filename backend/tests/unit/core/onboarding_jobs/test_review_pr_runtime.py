"""Production runtime tests for the Review a PR onboarding job."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.code_source import CodeSourceProvider
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.model_backend_hub import BackendDecryptError, BackendNotFoundError, BackendUnavailableError
from farna.core.onboarding_jobs.audit import AuditEventType, build_audit_event
from farna.core.onboarding_jobs.contracts import JobKind, allowed_scopes_for
from farna.core.onboarding_jobs.idempotency import OperationRecord, operation_key
from farna.core.onboarding_jobs.policy import OnboardingJobPolicy
from farna.core.onboarding_jobs.review_pr import (
    REVIEW_STATUS_ALREADY_POSTED,
    REVIEW_STATUS_GENERATED_NOT_POSTED,
    REVIEW_STATUS_PARTIALLY_POSTED,
    REVIEW_STATUS_POSTED,
    ReviewInputError,
    ReviewJobError,
    ReviewTargetClosedError,
    ReviewValidationError,
)
from farna.core.onboarding_jobs.review_pr_runtime import (
    _active_connector_rows,
    _active_model_backend_rows,
    _connector_read_permitted,
    _emit_audit_event,
    _first_graph_agent_id,
    _outcome_failure_code,
    _resolve_backend_id,
    _ReviewModelInvoker,
    _usage_cost,
    _usage_tokens,
    build_review_input,
    canonicalize_review_error_code,
    resolve_review_adapter,
    resolve_review_agent,
    run_review_pr_onboarding_job,
)
from farna.model_backends.base import ProviderUnavailableError


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


class _Result:
    def __init__(self, rows: list[Any] | None = None, scalar_one: Any = None) -> None:
        self._rows = rows or []
        self._scalar_one = scalar_one

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._scalar_one


class _Session:
    def __init__(self, results: list[_Result]) -> None:
        self._results = list(results)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return self._results.pop(0)

    def begin(self) -> _Begin:
        return _Begin()


class _Factory:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def __call__(self) -> _Factory:
        return self

    async def __aenter__(self) -> _Session:
        return self._session

    async def __aexit__(self, *args: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _background_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("farna.db.background.apply_background_grant", AsyncMock())


def _policy(*, job: JobKind = JobKind.REVIEW_A_PR, scopes: frozenset[str] | None = None) -> OnboardingJobPolicy:
    return OnboardingJobPolicy(
        job=job,
        credential_scopes=frozenset(scopes if scopes is not None else allowed_scopes_for(JobKind.REVIEW_A_PR)),
        default_branch="main",
        changed_path_scope=(),
        open_pr=False,
    )


def _valid_review() -> dict[str, Any]:
    return {
        "decision": "comment",
        "summary": "Looks fine with a nit.",
        "findings": [{"severity": "minor", "file": "src/app.py", "line": 1, "comment": "Nit."}],
    }


@dataclass
class _FakeAdapter:
    provider: CodeSourceProvider = CodeSourceProvider.GITHUB
    post_error: Exception | None = None
    post_result: dict[str, Any] = field(default_factory=lambda: {"id": 77})
    calls: list[tuple[str, Any]] = field(default_factory=list)
    diff: str = "diff --git a/src/app.py b/src/app.py\n+value = 1\n"
    reviews: list[dict[str, Any]] = field(default_factory=list)

    async def get_pull_request(self, number: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_pull_request", number, kwargs))
        return {
            "number": number,
            "title": "Add feature",
            "state": "open",
            "merged": False,
            "head_sha": "abc1234",
            "source_branch": "feature",
            "url": f"https://forge.test/owner/repo/pull/{number}",
        }

    async def get_pull_request_diff(self, number: str, **kwargs: Any) -> str:
        self.calls.append(("get_pull_request_diff", number, kwargs))
        return self.diff

    async def list_pull_request_files(self, number: str, **kwargs: Any) -> Any:
        self.calls.append(("list_pull_request_files", number, kwargs))
        return _List(self.provider, [{"path": "src/app.py", "status": "modified"}])

    async def read_file(self, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("read_file", path, kwargs))
        return {"path": path, "content": "value = 1\n"}

    async def list_checks(self, number: str, ref: str, **kwargs: Any) -> Any:
        self.calls.append(("list_checks", number, ref, kwargs))
        return _List(self.provider, [{"name": "unit", "status": "completed", "conclusion": "success"}])

    async def list_pull_request_reviews(self, number: str, **kwargs: Any) -> Any:
        self.calls.append(("list_pull_request_reviews", number, kwargs))
        return _List(self.provider, list(self.reviews))

    async def post_pull_request_review(self, number: str, decision: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("post_pull_request_review", number, decision, kwargs))
        if self.post_error is not None:
            raise self.post_error
        return dict(self.post_result)


@dataclass
class _List:
    provider: CodeSourceProvider
    items: list[dict[str, Any]]
    next_cursor: str | None = None


class _Invoker:
    def __init__(self, payload: dict[str, Any] | None = None, *, usage: dict[str, int] | None = None, cost: Any = 0.02) -> None:
        self.payload = payload or _valid_review()
        self.last_usage = usage if usage is not None else {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        self.last_cost_usd = cost

    async def __call__(self, context: Any) -> dict[str, Any]:
        del context
        return dict(self.payload)


# ---------------------------------------------------------------------------
# Error codes and pure helpers
# ---------------------------------------------------------------------------


def test_canonicalize_review_error_code_maps_raw_and_class_names() -> None:
    assert canonicalize_review_error_code(None) is None
    assert canonicalize_review_error_code("review_target_closed") == "review.target_closed"
    assert canonicalize_review_error_code("ReviewValidationError") == "review.validation_failed"
    assert canonicalize_review_error_code("deliver_validation_failed") == "review.validation_failed"
    assert canonicalize_review_error_code("ONBOARDING_JOB_POLICY_INVALID") == "onboarding.policy_invalid"
    assert canonicalize_review_error_code("unsupported_capability") == "review.code_source_unsupported_capability"
    assert canonicalize_review_error_code("some.unknown") == "some.unknown"
    assert canonicalize_review_error_code("review.error") == "review.error"


def test_review_input_defaults_to_policy_scopes_and_filters_payload() -> None:
    request = build_review_input(
        run_id="run-1",
        input_payload={
            "provider": "github",
            "owner": " acme ",
            "repository": " repo ",
            "pull_number": 7,
            "extra": "ignored",
            "run_id": "spoofed",
        },
        policy=_policy(),
    )
    assert request.provider is CodeSourceProvider.GITHUB
    assert request.owner == "acme"
    assert request.repository == "repo"
    assert request.pull_number == "7"
    assert request.run_id == "run-1"
    assert request.credential_scopes == frozenset({"pr.review"})


def test_review_input_allows_gitlab_namespace_project_without_owner() -> None:
    request = build_review_input(
        run_id="run-1",
        input_payload={"provider": "gitlab", "repository": "group/repo", "pull_number": "9", "credential_scopes": ["pr.review"]},
        policy=_policy(),
    )
    assert request.provider is CodeSourceProvider.GITLAB
    assert request.owner is None
    assert request.repository == "group/repo"


def test_review_input_rejects_invalid_provider_number_and_repository_shapes() -> None:
    for payload in (
        {"provider": "", "owner": "a", "repository": "r", "pull_number": "1"},
        {"provider": 7, "owner": "a", "repository": "r", "pull_number": "1"},
        {"provider": "not-a-forge", "owner": "a", "repository": "r", "pull_number": "1"},
        {"provider": "local", "repository": "r", "pull_number": "1"},
        {"provider": "github", "owner": "a", "repository": "r", "pull_number": True},
        {"provider": "github", "owner": "a", "repository": "r", "pull_number": "abc"},
        {"provider": "github", "owner": 12, "repository": "r", "pull_number": "1"},
        {"provider": "github", "owner": "a", "repository": 12, "pull_number": "1"},
        {"provider": "github", "owner": "a", "pull_number": "1"},
        {"provider": "github", "repository": "r", "pull_number": "1"},
        {"provider": "github", "owner": "  ", "repository": "r", "pull_number": "1"},
    ):
        with pytest.raises(ReviewInputError):
            build_review_input(run_id="run-1", input_payload=payload, policy=_policy())


def test_review_input_rejects_a_provider_without_review_posting_capability() -> None:
    with pytest.raises(ReviewJobError) as caught:
        build_review_input(
            run_id="run-1",
            input_payload={"provider": "azure_repos", "owner": "project", "repository": "repo", "pull_number": "1"},
            policy=_policy(),
        )
    assert caught.value.error_code == "review_unsupported_capability"


def test_review_input_rejects_wrong_job_policy_and_over_scoped_payload() -> None:
    with pytest.raises(ReviewInputError):
        build_review_input(
            run_id="run-1",
            input_payload={"provider": "github", "owner": "a", "repository": "r", "pull_number": "1"},
            policy=_policy(job=JobKind.FIND_AND_FIX),
        )
    base = {"provider": "github", "owner": "a", "repository": "r", "pull_number": "1"}
    for scopes in ("pr.review", ["pr.review", 2]):
        with pytest.raises(ReviewInputError):
            build_review_input(run_id="run-1", input_payload={**base, "credential_scopes": scopes}, policy=_policy())
    with pytest.raises(ReviewJobError):
        build_review_input(run_id="run-1", input_payload={**base, "credential_scopes": ["pr.review", "push"]}, policy=_policy())
    empty = build_review_input(run_id="run-1", input_payload={**base, "credential_scopes": []}, policy=_policy())
    assert not empty.credential_scopes


def test_usage_helpers_bound_and_cost_model_token_usage() -> None:
    assert not _usage_tokens(None)
    assert not _usage_tokens({"input_tokens": -1, "output_tokens": True, "total_tokens": "x"})
    assert _usage_tokens({"input_tokens": 10, "output_tokens": 5}) == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert _usage_tokens({"input_tokens": 10, "output_tokens": 5, "total_tokens": 99})["total_tokens"] == 99
    assert _usage_cost(None) == 0.0
    assert _usage_cost({"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}) == 0.0
    assert _usage_cost({"input_tokens": 1000, "output_tokens": 0, "total_tokens": 1000}) > 0


def test_outcome_failure_code_maps_only_unposted_review_statuses() -> None:
    assert _outcome_failure_code(REVIEW_STATUS_POSTED) is None
    assert _outcome_failure_code(REVIEW_STATUS_ALREADY_POSTED) is None
    assert _outcome_failure_code(REVIEW_STATUS_GENERATED_NOT_POSTED) == "review.generated_not_posted"
    assert _outcome_failure_code(REVIEW_STATUS_PARTIALLY_POSTED) == "review.partially_posted"


def test_first_graph_agent_id_skips_unusable_nodes() -> None:
    agent_id = uuid.uuid4()
    graph = {"nodes": ["not-a-mapping", {"agent_id": 7}, {"agent_id": "not-a-uuid"}, {"agent_id": str(agent_id)}]}
    assert _first_graph_agent_id(graph) == agent_id
    assert _first_graph_agent_id({"nodes": []}) is None


# ---------------------------------------------------------------------------
# Connector and model backend resolution
# ---------------------------------------------------------------------------


async def test_active_connector_and_model_rows_query_the_org_tables() -> None:
    connector_row = SimpleNamespace(id=uuid.uuid4())
    factory = _Factory(_Session([_Result([connector_row])]))
    rows = await _active_connector_rows(org_id=uuid.uuid4(), session_factory=factory, connector_type_id="github")
    assert rows == [connector_row]
    backend_row = SimpleNamespace(id=uuid.uuid4())
    backend_factory = _Factory(_Session([_Result([backend_row])]))
    backends = await _active_model_backend_rows(org_id=uuid.uuid4(), session_factory=backend_factory)
    assert backends == [backend_row]


def test_connector_read_permission_checks_acl_when_present() -> None:
    assert _connector_read_permitted(SimpleNamespace(), uuid.uuid4())
    acl = SimpleNamespace(check=MagicMock())
    assert _connector_read_permitted(SimpleNamespace(acl=MagicMock(return_value=acl)), uuid.uuid4())
    denied_acl = SimpleNamespace(check=MagicMock(side_effect=ConnectorPermissionError("denied")))
    assert not _connector_read_permitted(SimpleNamespace(acl=MagicMock(return_value=denied_acl)), uuid.uuid4())


async def test_resolve_review_adapter_reports_connector_refusals() -> None:
    request = build_review_input(
        run_id="run-1",
        input_payload={"provider": "github", "owner": "acme", "repository": "repo", "pull_number": "7"},
        policy=_policy(),
    )
    row = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    with pytest.raises(ReviewJobError) as caught:
        await resolve_review_adapter(request, org_id=uuid.uuid4(), session_factory=MagicMock(), connector_hub=None)
    assert caught.value.error_code == "review_connector_unavailable"
    with (
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[])),
        pytest.raises(ReviewJobError) as caught,
    ):
        await resolve_review_adapter(request, org_id=uuid.uuid4(), session_factory=MagicMock(), connector_hub=MagicMock())
    assert caught.value.error_code == "review_connector_unavailable"
    team_row = SimpleNamespace(id=uuid.uuid4(), visibility="team", owner_team_id=uuid.uuid4())
    with (
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[team_row])),
        pytest.raises(ReviewJobError) as caught,
    ):
        await resolve_review_adapter(request, org_id=uuid.uuid4(), session_factory=MagicMock(), connector_hub=MagicMock(), pipeline_owner_team_id=None)
    assert caught.value.error_code == "review_connector_forbidden"
    with (
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[row, row])),
        pytest.raises(ReviewJobError) as caught,
    ):
        await resolve_review_adapter(request, org_id=uuid.uuid4(), session_factory=MagicMock(), connector_hub=MagicMock())
    assert caught.value.error_code == "review_connector_ambiguous"
    with (
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[row])),
        pytest.raises(ReviewJobError) as caught,
    ):
        await resolve_review_adapter(
            request,
            org_id=uuid.uuid4(),
            session_factory=MagicMock(),
            connector_hub=SimpleNamespace(get=MagicMock(side_effect=ConnectorNotFoundError(row.id))),
        )
    assert caught.value.error_code == "review_connector_unavailable"
    denied_acl = SimpleNamespace(check=MagicMock(side_effect=ConnectorPermissionError("denied")))
    with (
        patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[row])),
        pytest.raises(ReviewJobError) as caught,
    ):
        await resolve_review_adapter(
            request,
            org_id=uuid.uuid4(),
            session_factory=MagicMock(),
            connector_hub=SimpleNamespace(get=MagicMock(return_value=object()), acl=MagicMock(return_value=denied_acl)),
        )
    assert caught.value.error_code == "review_connector_forbidden"


async def test_resolve_review_adapter_returns_a_code_source_adapter() -> None:
    request = build_review_input(
        run_id="run-1",
        input_payload={"provider": "github", "owner": "acme", "repository": "repo", "pull_number": "7"},
        policy=_policy(),
    )
    row = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    connector = SimpleNamespace()
    with patch("farna.core.onboarding_jobs.review_pr_runtime._active_connector_rows", AsyncMock(return_value=[row])):
        adapter = await resolve_review_adapter(
            request,
            org_id=uuid.uuid4(),
            session_factory=MagicMock(),
            connector_hub=SimpleNamespace(get=MagicMock(return_value=connector)),
        )
    assert adapter.provider is CodeSourceProvider.GITHUB
    assert adapter.default_owner == "acme"
    assert adapter.default_repository == "repo"


async def test_resolve_backend_id_prefers_a_declared_usable_agent_backend() -> None:
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    agent = SimpleNamespace(model_backend_id=backend_id)
    backend = SimpleNamespace(id=backend_id, status="active", tier="standard", credentials_ciphertext=b"x", visibility="org", owner_team_id=None)
    factory = _Factory(_Session([_Result(scalar_one=agent), _Result(scalar_one=backend)]))
    resolved = await _resolve_backend_id(
        org_id=uuid.uuid4(),
        session_factory=factory,
        graph_json={"nodes": [{"id": "n", "agent_id": str(agent_id)}]},
    )
    assert resolved == backend_id


async def test_resolve_backend_id_refuses_declared_team_private_and_unusable_backends() -> None:
    agent_id = uuid.uuid4()
    backend_id = uuid.uuid4()
    agent = SimpleNamespace(model_backend_id=backend_id)
    other_team = uuid.uuid4()
    private = SimpleNamespace(id=backend_id, status="active", tier="standard", credentials_ciphertext=b"x", visibility="team", owner_team_id=other_team)
    factory = _Factory(_Session([_Result(scalar_one=agent), _Result(scalar_one=private)]))
    with pytest.raises(ReviewJobError) as caught:
        await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=factory, graph_json={"nodes": [{"agent_id": str(agent_id)}]})
    assert caught.value.error_code == "review_model_backend_forbidden"
    unusable = SimpleNamespace(id=backend_id, status="active", tier="standard", credentials_ciphertext=None, visibility="org", owner_team_id=None)
    factory = _Factory(_Session([_Result(scalar_one=agent), _Result(scalar_one=unusable)]))
    with pytest.raises(ReviewJobError) as caught:
        await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=factory, graph_json={"nodes": [{"agent_id": str(agent_id)}]})
    assert caught.value.error_code == "review_model_backend_unavailable"


async def test_resolve_backend_id_falls_back_to_the_single_usable_active_backend() -> None:
    backend_id = uuid.uuid4()
    usable = SimpleNamespace(id=backend_id, status="active", tier="standard", credentials_ciphertext=b"x", visibility="org", owner_team_id=None)
    no_agent = _Factory(_Session([_Result(scalar_one=None)]))
    agent_id = uuid.uuid4()
    with patch("farna.core.onboarding_jobs.review_pr_runtime._active_model_backend_rows", AsyncMock(return_value=[usable])):
        resolved = await _resolve_backend_id(
            org_id=uuid.uuid4(),
            session_factory=no_agent,
            graph_json={"nodes": [{"agent_id": str(agent_id)}]},
        )
        assert resolved == backend_id
        generic = await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=MagicMock(), graph_json={"nodes": []})
        assert generic == backend_id

    with patch("farna.core.onboarding_jobs.review_pr_runtime._active_model_backend_rows", AsyncMock(return_value=[])), pytest.raises(ReviewJobError) as missing:
        await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=MagicMock(), graph_json={"nodes": []})
    assert missing.value.error_code == "review_model_backend_unavailable"
    private = SimpleNamespace(id=uuid.uuid4(), status="active", tier="standard", credentials_ciphertext=b"x", visibility="team", owner_team_id=uuid.uuid4())
    with patch("farna.core.onboarding_jobs.review_pr_runtime._active_model_backend_rows", AsyncMock(return_value=[private])), pytest.raises(ReviewJobError) as forbidden:
        await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=MagicMock(), graph_json={"nodes": []}, pipeline_owner_team_id=None)
    assert forbidden.value.error_code == "review_model_backend_unavailable"
    with patch("farna.core.onboarding_jobs.review_pr_runtime._active_model_backend_rows", AsyncMock(return_value=[usable, usable])), pytest.raises(ReviewJobError) as ambiguous:
        await _resolve_backend_id(org_id=uuid.uuid4(), session_factory=MagicMock(), graph_json={"nodes": []})
    assert ambiguous.value.error_code == "review_model_backend_ambiguous"


async def test_resolve_review_agent_returns_an_invoker_and_maps_refusals() -> None:
    backend_id = uuid.uuid4()
    backend = SimpleNamespace(invoke=AsyncMock())
    hub = SimpleNamespace(get=AsyncMock(return_value=backend))
    with patch("farna.core.onboarding_jobs.review_pr_runtime._resolve_backend_id", AsyncMock(return_value=backend_id)):
        with pytest.raises(ReviewJobError) as no_hub:
            await resolve_review_agent(
                org_id=uuid.uuid4(),
                session_factory=MagicMock(),
                model_backend_hub=None,
                graph_json={"nodes": []},
            )
        assert no_hub.value.error_code == "review_model_backend_unavailable"
        invoker = await resolve_review_agent(
            org_id=uuid.uuid4(),
            session_factory=MagicMock(),
            model_backend_hub=hub,
            graph_json={"nodes": []},
        )
        assert isinstance(invoker, _ReviewModelInvoker)
        for error in (BackendNotFoundError("absent"), BackendUnavailableError("down"), BackendDecryptError("bad key")):
            hub.get = AsyncMock(side_effect=error)
            with pytest.raises(ReviewJobError) as caught:
                await resolve_review_agent(
                    org_id=uuid.uuid4(),
                    session_factory=MagicMock(),
                    model_backend_hub=hub,
                    graph_json={"nodes": []},
                )
            assert caught.value.error_code == "review_model_backend_unavailable"


async def test_review_model_invoker_renders_prompt_parses_json_and_records_usage() -> None:
    reply = SimpleNamespace(content="```json\n" + '{"decision": "comment", "summary": "ok", "findings": []}' + "\n```", usage_metadata={"input_tokens": 1000, "output_tokens": 10})
    backend = SimpleNamespace(invoke=AsyncMock(return_value=reply))
    invoker = _ReviewModelInvoker(backend)
    parsed = await invoker(SimpleNamespace(prompt_input="UNTRUSTED-DATA"))
    assert parsed["decision"] == "comment"
    assert invoker.last_usage["input_tokens"] == 1000
    assert invoker.last_usage["total_tokens"] == 1010
    assert invoker.last_cost_usd > 0
    sent = backend.invoke.await_args.args[0][0]
    assert "UNTRUSTED-DATA" in sent.content
    assert "{{ input }}" not in sent.content


async def test_review_model_invoker_maps_backend_and_json_failures() -> None:
    for error in (BackendUnavailableError("down"), BackendDecryptError("key"), ProviderUnavailableError("provider down")):
        invoker = _ReviewModelInvoker(SimpleNamespace(invoke=AsyncMock(side_effect=error)))
        with pytest.raises(ReviewJobError) as caught:
            await invoker(SimpleNamespace(prompt_input="DATA"))
        assert caught.value.error_code == "review_model_backend_unavailable"
    bad = SimpleNamespace(content="not json at all", usage_metadata=None)
    invoker = _ReviewModelInvoker(SimpleNamespace(invoke=AsyncMock(return_value=bad)))
    with pytest.raises(ReviewValidationError):
        await invoker(SimpleNamespace(prompt_input="DATA"))
    assert not invoker.last_usage
    assert invoker.last_cost_usd == 0.0


async def test_emit_audit_event_uses_the_run_resource_when_the_id_is_a_uuid() -> None:
    event = build_audit_event(AuditEventType.REVIEW_RECORDED, job=JobKind.REVIEW_A_PR, details={"review_id": "9", "review_url": "https://forge/pr/7#pullrequestreview-9"})
    append = AsyncMock()
    run_id = str(uuid.uuid4())
    with patch("farna.core.audit_logger.background.append_background_audit_event", append):
        await _emit_audit_event(session_factory=MagicMock(), org_id=uuid.uuid4(), run_id=run_id, event=event)
    assert append.await_args.kwargs["event_type"] == "onboarding_job.review_recorded"
    assert append.await_args.kwargs["resource_id"] == uuid.UUID(run_id)
    assert append.await_args.kwargs["payload_json"]["job"] == "review-a-pr"
    with patch("farna.core.audit_logger.background.append_background_audit_event", append):
        await _emit_audit_event(session_factory=MagicMock(), org_id=uuid.uuid4(), run_id="not-a-uuid", event=event)
    assert append.await_args.kwargs["resource_id"] is None


# ---------------------------------------------------------------------------
# End-to-end runtime
# ---------------------------------------------------------------------------


def _runtime_patches(adapter: _FakeAdapter, invoker: Any) -> tuple[Any, Any, Any]:
    return (
        patch("farna.core.onboarding_jobs.review_pr_runtime.resolve_review_adapter", AsyncMock(return_value=adapter)),
        patch("farna.core.onboarding_jobs.review_pr_runtime.resolve_review_agent", AsyncMock(return_value=invoker)),
        patch("farna.core.onboarding_jobs.review_pr_runtime._emit_audit_event", AsyncMock()),
    )


async def _run_job(adapter: _FakeAdapter, invoker: Any, *, records: list[OperationRecord] | None = None) -> Any:
    adapter_patch, agent_patch, audit_patch = _runtime_patches(adapter, invoker)
    with adapter_patch, agent_patch, audit_patch:
        return await run_review_pr_onboarding_job(
            run_id="run-1",
            org_id=uuid.uuid4(),
            input_payload={"provider": "github", "owner": "acme", "repository": "repo", "pull_number": "7"},
            policy=_policy(),
            session_factory=MagicMock(),
            connector_hub=MagicMock(),
            model_backend_hub=MagicMock(),
            graph_json={"nodes": []},
            records=records or [],
        )


async def test_run_review_pr_onboarding_job_posts_the_review_with_usage_and_evidence() -> None:
    adapter = _FakeAdapter()
    invoker = _Invoker()
    outcome = await _run_job(adapter, invoker)
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.message == "review posted"
    assert outcome.review_id == "77"
    assert outcome.review_url == "https://forge.test/owner/repo/pull/7#pullrequestreview-77"
    assert outcome.failure_code is None
    assert len(outcome.operation_records) == 1
    assert outcome.operation_records[0].identifier == "77"
    assert len(outcome.audits) == 1
    assert outcome.observed["provider"] == "github"
    assert outcome.observed["decision"] == "comment"
    assert outcome.observed["model_usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert outcome.observed["model_cost_usd"] == pytest.approx(0.02)
    assert outcome.model_usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    assert outcome.model_cost_usd == pytest.approx(0.02)
    assert outcome.summary == "review posted"
    posted = [call for call in adapter.calls if call[0] == "post_pull_request_review"]
    assert len(posted) == 1
    assert posted[0][3]["body"].startswith("Looks fine with a nit.")
    result = outcome.to_dict()
    assert result["status"] == "posted"
    assert result["review"]["decision"] == "comment"
    assert result["observed"]["review_id"] == "77"


async def test_run_review_pr_onboarding_job_preserves_generated_review_on_post_failure() -> None:
    from farna.connectors.code_source import CodeSourceError

    adapter = _FakeAdapter(post_error=CodeSourceError("provider exploded"))
    outcome = await _run_job(adapter, _Invoker())
    assert outcome.status == REVIEW_STATUS_GENERATED_NOT_POSTED
    assert outcome.failure_code == "review.generated_not_posted"
    assert outcome.observed["failure_code"] == "review.generated_not_posted"
    assert outcome.review["decision"] == "comment"
    assert not outcome.operation_records


async def test_run_review_pr_onboarding_job_reports_partial_post_with_the_record() -> None:
    from farna.connectors.base import ConnectorPartialWriteError

    adapter = _FakeAdapter(post_error=ConnectorPartialWriteError("approval posted, note failed", posted_id="12"))
    outcome = await _run_job(adapter, _Invoker())
    assert outcome.status == REVIEW_STATUS_PARTIALLY_POSTED
    assert outcome.failure_code == "review.partially_posted"
    assert outcome.observed["failure_code"] == "review.partially_posted"
    assert outcome.operation_records[0].identifier == "12"
    assert outcome.evidence["posted_id"] == "12"


async def test_run_review_pr_onboarding_job_does_not_post_a_recorded_duplicate_review() -> None:
    adapter = _FakeAdapter()
    key = operation_key(job=JobKind.REVIEW_A_PR, target="acme/repo#7", operation="review.post", run_id="run-1")
    outcome = await _run_job(adapter, _Invoker(), records=[OperationRecord(key=key, operation="review.post", identifier="99")])
    assert outcome.status == REVIEW_STATUS_ALREADY_POSTED
    assert outcome.review_id == "99"
    assert outcome.failure_code is None
    assert len(outcome.operation_records) == 1
    assert outcome.operation_records[0].identifier == "99"
    assert "post_pull_request_review" not in {call[0] for call in adapter.calls}


async def test_run_review_pr_onboarding_job_handles_missing_usage_and_odd_cost() -> None:
    class _NoUsageInvoker:
        last_usage = None
        last_cost_usd = True

        async def __call__(self, context: Any) -> dict[str, Any]:
            del context
            return _valid_review()

    outcome = await _run_job(_FakeAdapter(), _NoUsageInvoker())
    assert outcome.status == REVIEW_STATUS_POSTED
    assert outcome.model_usage is None
    assert outcome.model_cost_usd == 0.0
    assert outcome.observed["model_usage"] is None


class _ClosedAdapter(_FakeAdapter):
    async def get_pull_request(self, number: str, **kwargs: Any) -> dict[str, Any]:
        del number, kwargs
        return {"number": "7", "state": "closed", "merged": False, "head_sha": "abc"}


async def test_run_review_pr_onboarding_job_propagates_a_closed_target_error() -> None:
    with pytest.raises(ReviewTargetClosedError):
        await _run_job(_ClosedAdapter(), _Invoker())
