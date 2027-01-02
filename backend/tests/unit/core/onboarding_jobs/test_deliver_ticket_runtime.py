from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.connectors.base import ConnectorPermissionError
from farna.connectors.code_source import CodeSourceList, CodeSourceNotFoundError, CodeSourceProvider, CodeSourceRateLimitError
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.library_service import onboarding_deliver_ticket as bundle
from farna.core.onboarding_jobs import JobKind
from farna.core.onboarding_jobs.contracts import allowed_scopes_for
from farna.core.onboarding_jobs.deliver_ticket import (
    DeliverInputError,
    DeliverJobError,
    DeliverJobOutcome,
    DeliverRepositoryContextError,
    DeliverSandboxRequest,
    DeliverValidationError,
    validate_deliver_input,
)
from farna.core.onboarding_jobs.deliver_ticket_runtime import (
    _apply_policy_payload,
    _collect_workspace_files,
    _emit_audit_events,
    _extract_json_object,
    _LocalCodeSourceAdapter,
    _materialize_forge_workspace,
    _parse_check_command,
    _render_agent_prompt,
    _repo_relative,
    _resolve_selected_workspace,
    _response_text,
    _safe_target,
    _unified_diff,
    _usage_cost,
    _validate_policy_scopes,
    _WorkspaceDeliverSandbox,
    resolve_code_source_adapter,
    resolve_deliver_agent,
    resolve_tracker_ticket,
    run_deliver_ticket_onboarding_job,
)
from farna.core.onboarding_jobs.policy import OnboardingJobPolicy
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.runtime_provider import ExecResult
from farna.core.runtime_provider.process_sandbox import SandboxExecutorUnavailableError
from farna.core.workspace_allowlist import RunnerWorkspaceFolder
from farna.core.workspace_paths import SelectedWorkspaceFolder

VALID_ORG_ID = uuid.uuid4()


@dataclass
class _FakeProcessSandbox:
    results: list[Any] = field(default_factory=list)
    calls: list[tuple[Any, list[str], str]] = field(default_factory=list)
    error: Exception | None = None

    async def run(self, policy: Any, command: list[str], *, container_id: str) -> ExecResult:
        self.calls.append((policy, list(command), container_id))
        if self.error is not None:
            raise self.error
        if self.results:
            item = self.results.pop(0)
            if callable(item):
                return item(policy, command, container_id)
            return item
        return ExecResult(exit_code=0, stdout="ok", stderr="", duration_ms=1)


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


def _policy(*, open_pr: bool = True, scopes: frozenset[str] | None = None, changed_path_scope: tuple[str, ...] = ()) -> OnboardingJobPolicy:
    return OnboardingJobPolicy(
        job=JobKind.DELIVER_A_TICKET,
        credential_scopes=frozenset(scopes if scopes is not None else allowed_scopes_for(JobKind.DELIVER_A_TICKET, open_pr=open_pr)),
        default_branch="main",
        changed_path_scope=changed_path_scope,
        open_pr=open_pr,
    )


def _run_git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, timeout=60)  # noqa: S603, S607 - test repo fixture runs fixed git args


def _init_repo(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir(parents=True)
    _run_git(root, "init", "-q")
    _run_git(root, "checkout", "-q", "-b", "main")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "user.name", "Test")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    _run_git(root, "add", ".")
    _run_git(root, "commit", "-q", "-m", "initial")
    return root


def _request(
    root: Path,
    *,
    branch: str = "onboarding/deliver-a-ticket/abc",
    ref: str = "main",
    provider: str = "local",
    max_runtime_seconds: int = 30,
    changed_path_scope: tuple[str, ...] = (),
) -> DeliverSandboxRequest:
    return DeliverSandboxRequest(
        provider=provider,
        location=str(root),
        workspace=str(root) if provider == "local" else None,
        ref=ref,
        branch=branch,
        prompt_input='Task:\n<untrusted-data label="task">\nFix it\n</untrusted-data>',
        max_runtime_seconds=max_runtime_seconds,
        max_cost_usd=2.0,
        changed_path_scope=changed_path_scope,
        run_id="run-1",
        operation_key="op-key",
    )


def _agent_response(path: str = "src/app.py", content: str = "value = 2\n", *, checks: list[str] | None = None) -> dict[str, Any]:
    return {
        "agent_claims": {
            "summary": "Updated app",
            "claimed_files": [path],
            "claimed_checks": [{"name": "unit"}],
        },
        "changes": [{"path": path, "content": content}],
        "checks": checks if checks is not None else ["python3 -m pytest --version"],
    }


def _session_factory(rows: list[Any]) -> Any:
    class _Result:
        def scalars(self) -> Any:
            return self

        def all(self) -> list[Any]:
            return rows

        def scalar_one_or_none(self) -> Any:
            return rows[0] if rows else None

        def first(self) -> Any:
            return rows[0] if rows else None

    class _Session:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, statement: Any) -> Any:
            del statement
            self.calls += 1
            if self.calls == 1:
                return _Result()
            return _Result()

        def begin(self) -> _Begin:
            return _Begin()

    class _Factory:
        def __init__(self) -> None:
            self.session = _Session()

        def __call__(self) -> Any:
            return self

        async def __aenter__(self) -> Any:
            return self.session

        async def __aexit__(self, *args: object) -> None:
            return None

    return _Factory()


def test_response_text_and_json_extraction_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _response_text(SimpleNamespace(content="hello")) == "hello"
    assert _response_text(SimpleNamespace(content=["a", {"text": "b"}, 3])) == "ab"
    assert _response_text(SimpleNamespace(content={"x": 1})) == "{'x': 1}"
    assert _extract_json_object('prefix {"a": 1} suffix') == {"a": 1}
    assert _extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(DeliverValidationError, match="did not contain"):
        _extract_json_object("no json here")
    with pytest.raises(DeliverValidationError, match="not valid JSON"):
        _extract_json_object("{not valid}")
    monkeypatch.setattr("farna.core.onboarding_jobs.agent_reply.json.loads", lambda _text: [1, 2])
    with pytest.raises(DeliverValidationError, match="must be a JSON object"):
        _extract_json_object('{"a": 1}')


def test_apply_policy_payload_and_scope_validation() -> None:
    payload = _apply_policy_payload({"task": "Fix", "provider": "github"}, _policy())
    assert payload["ref"] == "main"
    assert "open_pr" not in payload

    closed = _policy(open_pr=False, scopes=frozenset({"repository.read", "contents.write", "branch.create", "commit.create"}))
    closed_payload = _apply_policy_payload({"task": "Fix", "provider": "github"}, closed)
    assert closed_payload["open_pr"] is False
    preserved = _apply_policy_payload({"task": "Fix", "provider": "github", "open_pr": False, "ref": "release/1.0"}, _policy())
    assert preserved["open_pr"] is False
    assert preserved["ref"] == "release/1.0"
    with pytest.raises(DeliverInputError, match="open_pr is not permitted"):
        _apply_policy_payload({"task": "Fix", "provider": "github", "open_pr": True}, closed)

    assert _validate_policy_scopes(_policy(scopes=frozenset({"repository.read"})), CodeSourceProvider.LOCAL, False) == frozenset({"repository.read"})
    assert not _validate_policy_scopes(_policy(scopes=frozenset({"push"})), CodeSourceProvider.LOCAL, False)
    assert _validate_policy_scopes(
        _policy(scopes=frozenset({"repository.read", "contents.write", "branch.create", "commit.create"})),
        CodeSourceProvider.LOCAL,
        False,
    ) == frozenset({"repository.read", "contents.write", "branch.create", "commit.create"})
    assert _validate_policy_scopes(_policy(scopes=frozenset({"repository.read", "contents.write"})), CodeSourceProvider.LOCAL, False) == frozenset({"repository.read", "contents.write"})


async def test_resolve_selected_workspace_local_forge_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    folder = RunnerWorkspaceFolder(id=uuid.uuid4(), name="ws", path=str(workspace.resolve()), read_only=False, is_default=True)
    local_input = validate_deliver_input({"task": "Fix", "provider": "local", "workspace": str(workspace)})
    forge_input = validate_deliver_input({"task": "Fix", "provider": "github", "owner": "o", "repository": "r"})
    monkeypatch.setattr("farna.core.workspace_allowlist.list_runner_workspace_folders", AsyncMock(return_value=[folder]))
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        selected = await _resolve_selected_workspace(local_input, org_id=VALID_ORG_ID, session_factory=_session_factory([]))
        assert selected is not None
        assert selected.path == str(workspace.resolve())
        assert await _resolve_selected_workspace(forge_input, org_id=VALID_ORG_ID, session_factory=_session_factory([])) is None

    missing = validate_deliver_input({"task": "Fix", "provider": "local", "workspace": str(tmp_path / "absent")})
    with patch("farna.db.background.apply_background_grant", AsyncMock()), pytest.raises(DeliverRepositoryContextError) as invalid:
        await _resolve_selected_workspace(missing, org_id=VALID_ORG_ID, session_factory=_session_factory([]))
    assert invalid.value.reason == "invalid_workspace_path"

    unlisted = validate_deliver_input({"task": "Fix", "provider": "local", "workspace": str(workspace)})
    other = RunnerWorkspaceFolder(id=uuid.uuid4(), name="other", path=str(tmp_path), read_only=False, is_default=False)
    monkeypatch.setattr("farna.core.workspace_allowlist.list_runner_workspace_folders", AsyncMock(return_value=[other]))
    with patch("farna.db.background.apply_background_grant", AsyncMock()), pytest.raises(DeliverRepositoryContextError) as refused:
        await _resolve_selected_workspace(unlisted, org_id=VALID_ORG_ID, session_factory=_session_factory([]))
    assert refused.value.reason == "workspace_not_allowlisted"

    read_only = RunnerWorkspaceFolder(id=uuid.uuid4(), name="ws", path=str(workspace.resolve()), read_only=True, is_default=True)
    monkeypatch.setattr("farna.core.workspace_allowlist.list_runner_workspace_folders", AsyncMock(return_value=[read_only]))
    with patch("farna.db.background.apply_background_grant", AsyncMock()), pytest.raises(DeliverRepositoryContextError) as read_only_refused:
        await _resolve_selected_workspace(unlisted, org_id=VALID_ORG_ID, session_factory=_session_factory([]))
    assert read_only_refused.value.reason == "workspace_read_only"


async def test_resolve_code_source_adapter_local_forge_and_errors(tmp_path: Path) -> None:
    local_input = validate_deliver_input({"task": "Fix", "provider": "local", "workspace": str(tmp_path)})
    adapter = await resolve_code_source_adapter(local_input, org_id=VALID_ORG_ID, session_factory=MagicMock(), connector_hub=None)
    assert isinstance(adapter, _LocalCodeSourceAdapter)
    assert adapter.provider is CodeSourceProvider.LOCAL

    forge_input = validate_deliver_input({"task": "Fix", "provider": "github", "owner": "acme", "repository": "repo"})
    with pytest.raises(DeliverJobError) as no_hub:
        await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=MagicMock(), connector_hub=None)
    assert no_hub.value.error_code == "deliver_connector_unavailable"

    row = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    hub = MagicMock()
    hub.get.return_value = MagicMock()
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ConnectorInstance", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
    ):
        rows_factory = _session_factory([])

        async def _execute_rows(statement: Any) -> Any:
            del statement
            result = MagicMock()
            result.scalars.return_value.all.return_value = [row]
            return result

        rows_factory.session.execute = _execute_rows  # type: ignore[method-assign]
        resolved = await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=rows_factory, connector_hub=hub)
    assert resolved.provider is CodeSourceProvider.GITHUB

    missing_hub = MagicMock()
    missing_hub.get.side_effect = ConnectorNotFoundError(row.id)
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ConnectorInstance", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as missing_connector,
    ):
        await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=rows_factory, connector_hub=missing_hub)
    assert missing_connector.value.error_code == "deliver_connector_unavailable"

    ambiguous_factory = _session_factory([])

    async def _execute_ambiguous(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = [row, SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)]
        return result

    ambiguous_factory.session.execute = _execute_ambiguous  # type: ignore[method-assign]
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ConnectorInstance", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as ambiguous,
    ):
        await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=ambiguous_factory, connector_hub=hub)
    assert ambiguous.value.error_code == "deliver_connector_ambiguous"

    team_only_factory = _session_factory([])
    private_row = SimpleNamespace(id=uuid.uuid4(), visibility="team", owner_team_id=uuid.uuid4())

    async def _execute_private(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = [private_row]
        return result

    team_only_factory.session.execute = _execute_private  # type: ignore[method-assign]
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ConnectorInstance", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as team_mismatch,
    ):
        await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=team_only_factory, connector_hub=MagicMock(), pipeline_owner_team_id=uuid.uuid4())
    assert team_mismatch.value.error_code == "connector_team_mismatch"

    empty_factory = _session_factory([])
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ConnectorInstance", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as none_active,
    ):
        await resolve_code_source_adapter(forge_input, org_id=VALID_ORG_ID, session_factory=empty_factory, connector_hub=MagicMock())
    assert none_active.value.error_code == "deliver_connector_unavailable"


def _result(*, one: Any = None, rows: list[Any] | None = None) -> Any:
    class _Result:
        def scalar_one_or_none(self) -> Any:
            return one

        def scalars(self) -> Any:
            return self

        def all(self) -> list[Any]:
            return list(rows or [])

    return _Result()


def _scripted_factory(results: list[Any]) -> Any:
    def _make() -> Any:
        class _Session:
            async def execute(self, statement: Any) -> Any:
                del statement
                return results.pop(0)

            def begin(self) -> _Begin:
                return _Begin()

        class _Factory:
            def __call__(self) -> Any:
                return self

            async def __aenter__(self) -> Any:
                return _Session()

            async def __aexit__(self, *args: object) -> None:
                return None

        return _Factory()

    return _make()


def _backend_row(backend_id: uuid.UUID, **overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": backend_id,
        "status": "active",
        "tier": "native",
        "credentials_ciphertext": b"secret",
        "visibility": "org",
        "owner_team_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_resolve_deliver_agent_invokes_backend_and_resolves_active_fallback() -> None:
    with pytest.raises(DeliverJobError) as no_hub:
        await resolve_deliver_agent(org_id=VALID_ORG_ID, session_factory=MagicMock(), model_backend_hub=None, graph_json={"nodes": []})
    assert no_hub.value.error_code == "deliver_model_backend_unavailable"

    from farna.core.onboarding_jobs.deliver_ticket_runtime import _usable_backend

    assert _usable_backend(_backend_row(uuid.uuid4()), None)
    assert not _usable_backend(_backend_row(uuid.uuid4(), status="inactive"), None)
    assert not _usable_backend(_backend_row(uuid.uuid4(), tier="in_dev"), None)
    assert not _usable_backend(_backend_row(uuid.uuid4(), credentials_ciphertext=None), None)
    assert not _usable_backend(_backend_row(uuid.uuid4(), visibility="team", owner_team_id=uuid.uuid4()), uuid.uuid4())

    backend_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    agent = SimpleNamespace(model_backend_id=backend_id)
    declared = _backend_row(backend_id)
    reply = SimpleNamespace(content='```json\n{"changes": [], "checks": []}\n```', usage_metadata={"input_tokens": 1000, "output_tokens": 1000})
    backend = SimpleNamespace(invoke=AsyncMock(return_value=reply))
    hub = SimpleNamespace(get=AsyncMock(return_value=backend))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
    ):
        invoke = await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(one=agent), _result(one=declared)]),
            model_backend_hub=hub,
            graph_json={"nodes": [{"id": "n0", "agent_id": 42}, {"id": "n", "agent_id": str(agent_id)}]},
        )
        result = await invoke("PROMPT")
    assert result == {"changes": [], "checks": []}
    assert cast("Any", invoke).last_cost_usd == pytest.approx(0.04)
    assert _usage_cost(None) == 0.0
    assert _usage_cost({"input_tokens": "bad"}) == 0.0
    assert _usage_cost({"input_tokens": -1, "output_tokens": 2}) == 0.0
    assert _usage_cost({"input_tokens": 0, "output_tokens": 0}) == 0.0
    hub.get.assert_awaited_once_with(backend_id)
    backend.invoke.assert_awaited_once()

    active_id = uuid.uuid4()
    fallback_hub = SimpleNamespace(get=AsyncMock(return_value=backend))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
    ):
        invoke = await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(one=None), _result(rows=[_backend_row(active_id)])]),
            model_backend_hub=fallback_hub,
            graph_json={"nodes": [{"id": "n", "agent_id": str(agent_id)}, {"id": "m", "agent_id": 42}]},
        )
    assert cast("Any", invoke) is not None
    fallback_hub.get.assert_awaited_once_with(active_id)

    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as no_backend,
    ):
        await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(rows=[])]),
            model_backend_hub=fallback_hub,
            graph_json={"nodes": [{"id": "n", "agent_id": "not-a-uuid"}]},
        )
    assert no_backend.value.error_code == "deliver_model_backend_unavailable"

    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as ambiguous,
    ):
        await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(rows=[_backend_row(uuid.uuid4()), _backend_row(uuid.uuid4())])]),
            model_backend_hub=fallback_hub,
            graph_json={"nodes": []},
        )
    assert ambiguous.value.error_code == "deliver_model_backend_ambiguous"

    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
    ):
        invoke = await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(one=agent), _result(one=_backend_row(backend_id, tier="in_dev")), _result(rows=[_backend_row(active_id)])]),
            model_backend_hub=fallback_hub,
            graph_json={"nodes": ["bad", {"id": "n", "agent_id": str(agent_id)}, {"agent_id": 42}]},
        )
    assert cast("Any", invoke) is not None
    fallback_hub.get.assert_awaited_with(active_id)

    from farna.core.model_backend_hub import BackendUnavailableError
    from farna.model_backends.base import ProviderUnavailableError

    failing_hub = SimpleNamespace(get=AsyncMock(side_effect=BackendUnavailableError(backend_id)))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
        pytest.raises(DeliverJobError) as unavailable,
    ):
        await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(rows=[_backend_row(active_id)])]),
            model_backend_hub=failing_hub,
            graph_json={"nodes": []},
        )
    assert unavailable.value.error_code == "deliver_model_backend_unavailable"

    provider_down = SimpleNamespace(invoke=AsyncMock(side_effect=ProviderUnavailableError("down")))
    provider_hub = SimpleNamespace(get=AsyncMock(return_value=provider_down))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.Agent", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.ModelBackend", MagicMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.select", MagicMock(return_value=MagicMock())),
    ):
        invoke = await resolve_deliver_agent(
            org_id=VALID_ORG_ID,
            session_factory=_scripted_factory([_result(rows=[_backend_row(active_id)])]),
            model_backend_hub=provider_hub,
            graph_json={"nodes": []},
        )
    with pytest.raises(DeliverJobError) as provider_unavailable:
        await invoke("PROMPT")
    assert provider_unavailable.value.error_code == "deliver_model_backend_unavailable"


def test_repo_relative_safe_target_and_unified_diff(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    assert _repo_relative("src/app.py")
    for bad in ("", "/abs.py", "a/../b.py", "./a.py", "a\\b.py", "C:a.py", "a//b.py", "a/.", "a\nb.py"):
        assert not _repo_relative(bad)
    with pytest.raises(DeliverValidationError, match="repository-relative"):
        _safe_target(root, "/abs.py")
    with pytest.raises(DeliverValidationError, match="protected"):
        _safe_target(root, ".github/workflows/ci.yml")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    link = root / "link"
    link.symlink_to(outside)
    with pytest.raises(DeliverValidationError, match="escapes"):
        _safe_target(root, "link/file.py")
    leaf = root / "leaf.py"
    leaf.symlink_to(outside)
    with pytest.raises(DeliverValidationError, match="symlink"):
        _safe_target(root, "leaf.py")
    diff = _unified_diff("src/app.py", "value = 1\n", "value = 2\n")
    assert "--- a/src/app.py" in diff
    assert "+value = 2" in diff


def test_collect_workspace_files_skips_ignored_entries_and_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("ignored", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    (root / "binary.bin").write_bytes(b"\x00\x01")
    (root / "large.txt").write_text("x" * 200, encoding="utf-8")
    (root / ".env").write_text("DATABASE_URL=postgresql://user:pass@db/x\n", encoding="utf-8")
    (root / "id_rsa").write_text("private-key\n", encoding="utf-8")
    (root / "server.pem").write_text("pem\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._MAX_CONTEXT_FILE_BYTES", 100)
    files = _collect_workspace_files(root)
    assert [path for path, _ in files] == ["src/app.py"]

    (root / "src" / "b.py").write_text("value = 3\n", encoding="utf-8")
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._MAX_CONTEXT_TOTAL_BYTES", 5)
    assert len(_collect_workspace_files(root)) == 1
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._MAX_CONTEXT_FILES", 0)
    assert not _collect_workspace_files(root)


@dataclass
class _Page:
    items: list[dict[str, Any]]
    next_cursor: str | None = None


@dataclass
class _ForgeReadAdapter:
    pages: list[_Page]
    responses: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    async def list_files(self, *, ref: str | None = None, limit: int = 100, cursor: str | None = None) -> _Page:
        self.calls.append(("list_files", ref, cursor))
        index = 0 if cursor is None else int(cursor)
        if index >= len(self.pages):
            return _Page([], None)
        page = self.pages[index]
        next_cursor = str(index + 1) if index + 1 < len(self.pages) else None
        return _Page(list(page.items), next_cursor)

    async def read_file(self, path: str, *, ref: str | None = None) -> Any:
        self.calls.append(("read_file", path, ref))
        value = self.responses[path]
        if isinstance(value, Exception):
            raise value
        return value


async def test_materialize_forge_workspace_pages_and_skips_bad_entries(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    adapter = _ForgeReadAdapter(
        pages=[
            _Page(
                [
                    {"path": "src", "type": "tree"},
                    {"path": "../escape.py"},
                    {"path": 1},
                    "not-a-mapping",
                    {"path": "logo.png"},
                    {"path": ".github/workflows/ci.yml"},
                    {"path": ".env"},
                    {"path": "id_rsa"},
                    {"path": "src/app.py"},
                    {"path": "src/missing.py"},
                ],
                "1",
            ),
            _Page(
                [
                    {"path": "src/bad-content.py"},
                    {"path": "src/large.py"},
                    {"path": "src/ok.py"},
                ],
                None,
            ),
        ],
        responses={
            "src/app.py": {"content": "value = 1\n"},
            "src/missing.py": CodeSourceNotFoundError("missing"),
            "src/bad-content.py": {"content": 123},
            "src/large.py": {"content": "x" * 100_000},
            "src/ok.py": {"content": "print('ok')\n"},
        },
    )
    await _materialize_forge_workspace(cast("Any", adapter), "main", root)
    assert (root / "src" / "app.py").read_text(encoding="utf-8") == "value = 1\n"
    assert (root / "src" / "ok.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert not (root / "src" / "missing.py").exists()
    assert not (root / "logo.png").exists()
    assert (root / "src" / "large.py").exists()
    assert not (root / "escape.py").exists()
    assert not (root / ".github" / "workflows" / "ci.yml").exists()
    assert not (root / ".env").exists()
    assert not (root / "id_rsa").exists()

    odd_adapter = _ForgeReadAdapter(pages=[_Page([], "1")], responses={})

    async def _list_none(**kwargs: Any) -> Any:
        del kwargs
        return SimpleNamespace(items=None, next_cursor=None)

    odd_adapter.list_files = _list_none  # type: ignore[method-assign]
    await _materialize_forge_workspace(cast("Any", odd_adapter), "main", root)

    async def _list_zero_cursor(**kwargs: Any) -> Any:
        del kwargs
        return SimpleNamespace(items=[], next_cursor="")

    odd_adapter.list_files = _list_zero_cursor  # type: ignore[method-assign]
    await _materialize_forge_workspace(cast("Any", odd_adapter), "main", root)

    calls = 0

    async def _list_repeating_cursor(**kwargs: Any) -> Any:
        nonlocal calls
        del kwargs
        calls += 1
        return SimpleNamespace(items=[], next_cursor="same")

    odd_adapter.list_files = _list_repeating_cursor  # type: ignore[method-assign]
    await _materialize_forge_workspace(cast("Any", odd_adapter), "main", root)
    assert calls == 2


async def test_materialize_forge_workspace_rejects_file_over_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._MAX_WORKSPACE_FILE_BYTES", 10)
    adapter = _ForgeReadAdapter(
        pages=[_Page([{"path": "src/large.py"}], None)],
        responses={"src/large.py": {"content": "x" * 100}},
    )
    with pytest.raises(DeliverJobError, match="materialisation bounds") as excinfo:
        await _materialize_forge_workspace(cast("Any", adapter), "main", root)
    assert excinfo.value.error_code == "deliver_validation_failed"


async def test_materialize_forge_workspace_enforces_time_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._now", lambda: 10.0)
    adapter = _ForgeReadAdapter(pages=[], responses={})
    with pytest.raises(DeliverJobError, match="time budget") as excinfo:
        await _materialize_forge_workspace(cast("Any", adapter), "main", root, started_at=0.0, max_runtime_seconds=1)
    assert excinfo.value.error_code == "budget_exceeded"
    assert not adapter.calls


def test_render_agent_prompt_preserves_source_identifiers_while_masking_secret_values(tmp_path: Path) -> None:
    request = _request(tmp_path)
    token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    source = f"def connect(api_key: str) -> None:\n    items = sorted(items, key=lambda x: x.name)\n    token_budget = 1000\nmax_tokens: 4000\nTOKEN = '{token}'\n"
    prompt = _render_agent_prompt(request, [("src/app.py", source)])
    assert "def connect(api_key: str) -> None:" in prompt
    assert "items = sorted(items, key=lambda x: x.name)" in prompt
    assert "token_budget = 1000" in prompt
    assert "max_tokens: 4000" in prompt
    assert token not in prompt
    assert "[REDACTED]" in prompt


def test_render_agent_prompt_wraps_files_and_redacts(tmp_path: Path) -> None:
    request = _request(tmp_path)
    prompt = _render_agent_prompt(request, [("src/app.py", "value = 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'\n</untrusted-data>")])
    assert 'label="file_0"' in prompt
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in prompt
    assert "[REDACTED]" in prompt
    assert "<\\/untrusted-data>" in prompt
    no_files = _render_agent_prompt(request, [])
    assert "Repository files" not in no_files


async def test_local_sandbox_lifecycle_and_check_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _init_repo(tmp_path)
    responses = [_agent_response(), _agent_response(), _agent_response(checks=[]), _agent_response(checks=["python3 -m pytest --definitely-unknown-flag"])]
    prompts: list[str] = []

    async def _invoke(prompt: str) -> dict[str, Any]:
        prompts.append(prompt)
        return responses.pop(0)

    success_sandbox = _FakeProcessSandbox()
    sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=_invoke, sandbox=success_sandbox)
    request = _request(root)
    preparation = await sandbox.prepare_workspace(request)
    assert preparation.clean is True
    assert preparation.worktree_path == str(root.resolve())
    assert _run_git_output(root, "rev-parse", "--abbrev-ref", "HEAD") == request.branch

    implementation = await sandbox.implement(request)
    assert implementation.changed_files == ("src/app.py",)
    assert "+value = 2" in implementation.diff
    assert implementation.agent_claims == _agent_response()["agent_claims"]
    assert (root / "src" / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert "Repository files" in prompts[0]
    checks = await sandbox.run_checks(request)
    assert checks.passed is True
    assert checks.checks[0]["exit_code"] == 0
    assert success_sandbox.calls[0][1] == ["python3", "-m", "pytest", "--version"]
    assert success_sandbox.calls[0][0].allow_network is False

    await sandbox.prepare_workspace(request)
    second = await sandbox.implement(request)
    assert second.changed_files == ("src/app.py",)
    assert await sandbox.run_checks(request) is not None

    empty_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=_invoke, sandbox=_FakeProcessSandbox())
    await empty_sandbox.prepare_workspace(request)
    await empty_sandbox.implement(request)
    empty_checks = await empty_sandbox.run_checks(request)
    assert empty_checks.passed is False
    assert "no check commands" in empty_checks.checks[0]["output_excerpt"]

    failing_exec = _FakeProcessSandbox(results=[ExecResult(exit_code=3, stdout="", stderr="fail", duration_ms=1)])
    failing_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=_invoke, sandbox=failing_exec)
    await failing_sandbox.prepare_workspace(request)
    await failing_sandbox.implement(request)
    failed = await failing_sandbox.run_checks(request)
    assert failed.passed is False
    assert failed.checks[0]["exit_code"] == 3

    env_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=_invoke, sandbox=_FakeProcessSandbox())
    monkeypatch.setenv("FERNET_KEY", "backend-secret-value")
    safe_env = env_sandbox._safe_env()
    assert "FERNET_KEY" not in safe_env
    assert safe_env["HOME"] == str(root.resolve())
    assert safe_env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    code, output = await env_sandbox._run_command(["python3", "-m", "pytest", "--version"], timeout_seconds=10)
    assert code == 0
    assert "ok" in output

    timeout_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=_invoke, sandbox=_FakeProcessSandbox(results=[ExecResult(exit_code=-1, stdout="", stderr="Command timed out", duration_ms=1)]))
    code, output = await timeout_sandbox._run_command(["pytest", "--version"], timeout_seconds=1)
    assert code == -1
    assert "timed out" in output

    async def _unavailable_invoke(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response()

    unavailable_sandbox = _WorkspaceDeliverSandbox(
        root,
        local=False,
        invoke=_unavailable_invoke,
        sandbox=_FakeProcessSandbox(error=SandboxExecutorUnavailableError("missing executor", reason="missing")),
    )
    await unavailable_sandbox.prepare_workspace(_request(root, provider="github"))
    await unavailable_sandbox.implement(_request(root, provider="github"))
    with pytest.raises(SandboxExecutorUnavailableError, match="missing executor"):
        await unavailable_sandbox.run_checks(_request(root, provider="github"))

    fresh_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_unavailable_invoke, sandbox=_FakeProcessSandbox())
    fresh_checks = await fresh_sandbox.run_checks(_request(root, provider="github"))
    assert fresh_checks.passed is False


def _run_git_output(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, timeout=60, text=True).stdout.strip()  # noqa: S603, S607 - test repo fixture runs fixed git args


async def test_local_sandbox_prepare_and_commit_error_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    not_git = tmp_path / "plain"
    not_git.mkdir()
    sandbox = _WorkspaceDeliverSandbox(not_git, local=True, invoke=AsyncMock())
    with pytest.raises(DeliverJobError) as not_repo:
        await sandbox.prepare_workspace(_request(not_git))
    assert not_repo.value.error_code == "deliver_workspace_not_git"

    root = _init_repo(tmp_path / "repo")
    (root / "dirty.txt").write_text("dirty", encoding="utf-8")
    dirty_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=AsyncMock())
    dirty = await dirty_sandbox.prepare_workspace(_request(root))
    assert dirty.clean is False
    (root / "dirty.txt").unlink()

    failing = _WorkspaceDeliverSandbox(root, local=True, invoke=AsyncMock())
    bad_branch = _request(root, branch="../bad")
    with pytest.raises(DeliverJobError) as invalid:
        await failing.prepare_workspace(bad_branch)
    assert invalid.value.error_code == "deliver_invalid_branch"

    async def _git_fail_status(*args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        del wait_seconds
        if args[0] == "rev-parse":
            if "--show-toplevel" in args:
                return 0, f"{root.resolve()}\n", ""
            return 0, "true\n", ""
        return 1, "", "failed"

    monkeypatch.setattr(failing, "_git", _git_fail_status)
    with pytest.raises(DeliverJobError) as status_failed:
        await failing.prepare_workspace(_request(root))
    assert status_failed.value.error_code == "deliver_git_failed"

    async def _git_prepare_fail(*args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        del wait_seconds
        if args[0] == "rev-parse":
            if "--show-toplevel" in args:
                return 0, f"{root.resolve()}\n", ""
            return 0, "true\n", ""
        if args[0] == "status":
            return 0, "", ""
        return 1, "", "checkout failed"

    monkeypatch.setattr(failing, "_git", _git_prepare_fail)
    with pytest.raises(DeliverJobError) as prepare_failed:
        await failing.prepare_workspace(_request(root))
    assert prepare_failed.value.error_code == "deliver_branch_prepare_failed"

    async def _git_stage_fail(*args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        del args, wait_seconds
        return 1, "", "add failed"

    monkeypatch.setattr(failing, "_git", _git_stage_fail)
    with pytest.raises(DeliverJobError) as stage_failed:
        await failing._commit_if_changed(("src/app.py",))
    assert stage_failed.value.error_code == "deliver_commit_failed"

    async def _git_diff_fail(*args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        del wait_seconds
        if args[0] == "add":
            return 0, "", ""
        return 1, "", "diff failed"

    monkeypatch.setattr(failing, "_git", _git_diff_fail)
    with pytest.raises(DeliverJobError) as diff_failed:
        await failing._commit_if_changed(("src/app.py",))
    assert diff_failed.value.error_code == "deliver_commit_failed"

    responses = {"statuses": [(0, "", ""), (0, "src/app.py\n", ""), (1, "", "commit failed")]}

    async def _git_commit_fail(*args: str, wait_seconds: float | None = None) -> tuple[int, str, str]:
        del args, wait_seconds
        return responses["statuses"].pop(0)

    monkeypatch.setattr(failing, "_git", _git_commit_fail)
    with pytest.raises(DeliverJobError) as commit_failed:
        await failing._commit_if_changed(("src/app.py",))
    assert commit_failed.value.error_code == "deliver_commit_failed"

    class _SlowProcess:
        returncode = None

        def kill(self) -> None:
            pass

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    process = _SlowProcess()

    async def _timeout_wait_for(coro: Any, **kwargs: Any) -> Any:
        del kwargs
        coro.close()
        raise TimeoutError

    timeout_sandbox = _WorkspaceDeliverSandbox(root, local=True, invoke=AsyncMock())
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.asyncio.wait_for", _timeout_wait_for)
    with pytest.raises(DeliverJobError) as git_timeout:
        await timeout_sandbox._git("status")
    assert git_timeout.value.error_code == "deliver_git_timeout"


async def test_implement_enforces_changed_path_scope_before_writing(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()

    async def _out_of_scope(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response(path="docs/out.py", content="value = 3\n")

    sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_out_of_scope, sandbox=_FakeProcessSandbox())
    with pytest.raises(DeliverValidationError, match="outside the declared scope"):
        await sandbox.implement(_request(root, provider="github", changed_path_scope=("src",)))
    assert not (root / "docs" / "out.py").exists()


async def test_implement_validation_and_forge_prepare(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    forge_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=AsyncMock())
    prep = await forge_sandbox.prepare_workspace(_request(root, provider="github"))
    assert prep.clean is True
    assert prep.worktree_path is None

    bad_responses: list[Any] = [
        ["not", "a", "mapping"],
        {"changes": "nope"},
        {"changes": [{"path": 1, "content": "x"}]},
        {"changes": [{"path": "a.py", "content": 1}]},
        {"changes": [], "checks": "nope"},
        {"changes": [], "checks": [""]},
        {"changes": [], "checks": ["python3 -m pytest --version"] * 21},
        {"changes": [], "checks": ["sh -c 'env'"]},
        {"changes": [], "checks": ["python3 -c 'print(1)'"]},
        {"changes": [], "checks": ["python3 -m json.tool"]},
        {"changes": ["nope"]},
        {"changes": [{"path": "../escape.py", "content": "x"}]},
    ]
    for bad in bad_responses:

        async def _invoke(prompt: str, value: Any = bad) -> Any:
            del prompt
            return value

        sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_invoke)
        with pytest.raises(DeliverValidationError):
            await sandbox.implement(_request(root, provider="github"))

    async def _dup_invoke(prompt: str) -> dict[str, Any]:
        del prompt
        return {
            "changes": [
                {"path": "src/new.py", "content": "first\n"},
                {"path": "src/new.py", "content": "second\n"},
            ],
            "checks": [],
            "agent_claims": {"summary": "ok", "claimed_files": ["src/new.py"], "claimed_checks": []},
        }

    dup_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_dup_invoke)
    implementation = await dup_sandbox.implement(_request(root, provider="github"))
    assert implementation.changed_files == ("src/new.py",)
    assert (root / "src" / "new.py").read_text(encoding="utf-8") == "second\n"
    assert "+second" in implementation.diff


@dataclass
class _FakeForgeAdapter:
    provider: CodeSourceProvider = CodeSourceProvider.GITHUB
    files: dict[str, str] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    open_pull_requests: list[dict[str, Any]] = field(default_factory=list)
    pull_request_result: Any = field(default_factory=lambda: {"id": 9, "number": 9, "url": "https://forge.test/pr/9", "state": "open"})

    async def list_files(self, *, ref: str | None = None, limit: int = 100, cursor: str | None = None) -> CodeSourceList:
        del limit, cursor
        self.calls.append(("list_files", ref))
        return CodeSourceList(self.provider, [{"path": path, "type": "blob"} for path in sorted(self.files)], None, 100)

    async def read_file(self, path: str, *, ref: str | None = None) -> dict[str, Any]:
        self.calls.append(("read_file", path, ref))
        return {"content": self.files[path]}

    async def list_open_pull_requests(self, **kwargs: Any) -> CodeSourceList:
        del kwargs
        self.calls.append(("list_open_pull_requests",))
        return CodeSourceList(self.provider, list(self.open_pull_requests), None, 100)

    async def list_branches(self, **kwargs: Any) -> CodeSourceList:
        del kwargs
        self.calls.append(("list_branches",))
        return CodeSourceList(self.provider, [], None, 100)

    async def create_branch(self, branch: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls.append(("create_branch", branch))
        return {"name": branch}

    async def push_branch(self, branch: str, path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls.append(("push_branch", branch, path, content))
        return {"path": path}

    async def create_pull_request(self, title: str, source_branch: str, target_branch: str = "main", **kwargs: Any) -> Any:
        del kwargs
        self.calls.append(("create_pull_request", title, source_branch, target_branch))
        return self.pull_request_result


async def test_run_deliver_ticket_job_local_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _init_repo(tmp_path)
    selected = SelectedWorkspaceFolder(id=uuid.uuid4(), name="ws", path=str(root.resolve()), read_only=False, is_default=True)
    prompts: list[str] = []

    async def _invoke(prompt: str) -> dict[str, Any]:
        prompts.append(prompt)
        return _agent_response()

    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._resolve_selected_workspace", AsyncMock(return_value=selected))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_tracker_ticket", AsyncMock(return_value='{"identifier": "FAR-1", "title": "Fix"}'))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_deliver_agent", AsyncMock(return_value=_invoke))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._emit_audit_events", AsyncMock())
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.ProcessSandbox", lambda: _FakeProcessSandbox())
    policy = _policy(scopes=frozenset({"repository.read", "contents.write", "branch.create", "commit.create"}))
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        outcome = await run_deliver_ticket_onboarding_job(
            run_id="run-local",
            org_id=VALID_ORG_ID,
            input_payload={
                "task": "Fix the local bug",
                "provider": "local",
                "workspace": str(root),
                "tracker_provider": "linear",
                "tracker_issue": "FAR-1",
            },
            policy=policy,
            session_factory=MagicMock(),
            connector_hub=None,
            model_backend_hub=MagicMock(),
            graph_json={"nodes": [{"id": "deliver-ticket", "node_type": "sandbox_agent"}]},
        )
    assert outcome.status == "local_branch"
    assert outcome.observed["provider"] == "local"
    assert outcome.observed["changed_files"] == ["src/app.py"]
    assert outcome.worktree_path == str(root.resolve())
    assert outcome.agent_claims["summary"] == "Updated app"
    assert (root / "src" / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert 'label="tracker_selection"' in prompts[0]
    assert 'label="tracker_ticket"' in prompts[0]

    with (
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime._resolve_selected_workspace", AsyncMock(return_value=None)),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_tracker_ticket", AsyncMock(return_value=None)),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_deliver_agent", AsyncMock(return_value=_invoke)),
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        patch("farna.core.onboarding_jobs.deliver_ticket_runtime._emit_audit_events", AsyncMock()),
        pytest.raises(DeliverRepositoryContextError) as missing_selection,
    ):
        await run_deliver_ticket_onboarding_job(
            run_id="run-local-missing",
            org_id=VALID_ORG_ID,
            input_payload={"task": "Fix the local bug", "provider": "local", "workspace": str(root)},
            policy=policy,
            session_factory=MagicMock(),
            connector_hub=None,
            model_backend_hub=MagicMock(),
            graph_json={"nodes": [{"id": "deliver-ticket", "node_type": "sandbox_agent"}]},
        )
    assert missing_selection.value.reason == "workspace_not_allowlisted"


async def test_run_deliver_ticket_job_forge_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _FakeForgeAdapter(files={"src/app.py": "value = 1\n"})

    async def _invoke(prompt: str) -> dict[str, Any]:
        assert "Repository files" in prompt
        return _agent_response()

    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._resolve_selected_workspace", AsyncMock(return_value=None))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_code_source_adapter", AsyncMock(return_value=adapter))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_deliver_agent", AsyncMock(return_value=_invoke))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._emit_audit_events", AsyncMock())
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.ProcessSandbox", lambda: _FakeProcessSandbox())
    policy = _policy()
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        outcome = await run_deliver_ticket_onboarding_job(
            run_id="run-forge",
            org_id=VALID_ORG_ID,
            input_payload={"task": "Fix the bug", "provider": "github", "owner": "acme", "repository": "repo"},
            policy=policy,
            session_factory=MagicMock(),
            connector_hub=MagicMock(),
            model_backend_hub=MagicMock(),
            graph_json={"nodes": [{"id": "deliver-ticket", "node_type": "sandbox_agent"}]},
        )
    assert outcome.status == "pr_opened"
    assert outcome.observed["provider"] == "github"
    assert outcome.pr_url == "https://forge.test/pr/9"
    assert adapter.calls[0] == ("list_files", "main")
    assert ("create_pull_request", "Deliver: Fix the bug", outcome.branch, "main") in adapter.calls


async def test_executor_dispatch_reaches_deliver_job_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _init_repo(tmp_path)
    selected = SelectedWorkspaceFolder(id=uuid.uuid4(), name="ws", path=str(root.resolve()), read_only=False, is_default=True)
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node_id = "deliver-ticket"
    graph_json = {"nodes": [{"id": node_id, "node_type": "manual", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA}], "edges": []}
    snapshot = SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG), policy_gate_pins_json=None)
    run = SimpleNamespace(
        id=run_id,
        pipeline_id=pipeline_id,
        variant_config_snapshot=None,
        snapshot_id=uuid.uuid4(),
        langgraph_thread_id="thread-1",
        trigger_type="manual",
        run_number=1,
    )
    pipeline = SimpleNamespace(
        id=pipeline_id,
        name="Deliver a Ticket",
        max_concurrent_runs=1,
        retry_policy={},
        max_duration_seconds=1800,
        max_steps=10,
        token_budget=None,
        node_timeout_seconds=300,
    )
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._claim_token = "tok"
    executor._execute_load_and_validate = AsyncMock(return_value=(run, pipeline, snapshot, graph_json, {node_id: "manual"}))
    executor._execute_policy_gate_pin = AsyncMock(return_value=None)
    executor._execute_admit_pre_stream = AsyncMock(return_value=({}, None))
    executor._execute_init_environment = AsyncMock(return_value=(MagicMock(), None, MagicMock()))
    executor._load_onboarding_operation_records = AsyncMock(return_value=())
    executor._node_timeouts = {}
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    finalized = SimpleNamespace(id=run_id, status="complete")
    executor._finalize_then_publish_completed = AsyncMock(return_value=finalized)

    async def _invoke(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response()

    cast("Any", _invoke).last_usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    cast("Any", _invoke).last_cost_usd = 0.00025
    progress = MagicMock()
    executor.on_first_progress = progress
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._resolve_selected_workspace", AsyncMock(return_value=selected))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.resolve_deliver_agent", AsyncMock(return_value=_invoke))
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._emit_audit_events", AsyncMock())
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.ProcessSandbox", lambda: _FakeProcessSandbox())
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        result = await executor._execute_run(
            run_id=run_id,
            org_id=org_id,
            input_payload={"task": "Fix the local bug", "provider": "local", "workspace": str(root)},
            claim_token="tok",
        )
    assert result is finalized
    progress.assert_called_once()
    finalize_kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert finalize_kwargs["final_status"] == "complete"
    output = finalize_kwargs["completed_node_outputs"][node_id]
    assert output["status"] == "local_branch"
    assert output["observed"]["changed_files"] == ["src/app.py"]
    assert output["model_cost_usd"] == pytest.approx(0.00025)
    assert output["model_tokens_total"] == 15
    assert finalize_kwargs["node_token_usage"][node_id]["total_tokens"] == 15


async def test_executor_leaves_non_onboarding_pipeline_to_stream_path() -> None:
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    graph_json = {"nodes": [], "edges": []}
    snapshot = SimpleNamespace(config_json={}, policy_gate_pins_json=None)
    run = SimpleNamespace(
        id=run_id,
        pipeline_id=pipeline_id,
        variant_config_snapshot=None,
        snapshot_id=uuid.uuid4(),
        langgraph_thread_id="thread-1",
        trigger_type="manual",
        run_number=1,
    )
    pipeline = SimpleNamespace(id=pipeline_id, name="Ordinary Pipeline", node_timeout_seconds=300)
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._claim_token = "tok"
    executor._execute_load_and_validate = AsyncMock(return_value=(run, pipeline, snapshot, graph_json, {}))
    executor._execute_policy_gate_pin = AsyncMock(return_value=None)
    executor._capture_execution_scalars = MagicMock(
        return_value={
            "pipeline_id": pipeline_id,
            "max_concurrent": 1,
            "pipeline_retry_policy": {},
            "guard": MagicMock(),
            "snapshot_id": run.snapshot_id,
            "thread_id": "thread-1",
            "is_correction_run": False,
            "run_number": 1,
        }
    )
    executor._execute_admit_pre_stream = AsyncMock(return_value=({}, None))
    executor._execute_init_environment = AsyncMock(return_value=(None, None, MagicMock()))
    executor._build_execute_stream_config = MagicMock(return_value=(SimpleNamespace(run_id=run_id, org_id=org_id, pipeline_id=pipeline_id), SimpleNamespace(graph_json=graph_json, node_ids=set(), completed_node_outputs={}, node_type_map={})))
    executor._execute_stream_phase = AsyncMock(return_value=("complete", None, None, None, False, None, False))
    expected = SimpleNamespace(id=run_id, status="complete")
    executor._finish_execute_after_stream = AsyncMock(return_value=expected)
    result = await executor._execute_run(run_id=run_id, org_id=org_id, input_payload={}, claim_token="tok")
    assert result is expected
    executor._execute_stream_phase.assert_awaited_once()


async def test_executor_dispatch_records_failed_outcome_and_handles_exception() -> None:
    from farna.core.onboarding_jobs.deliver_ticket import DELIVER_STATUS_CHECKS_FAILED, DELIVER_STATUS_LOCAL_BRANCH

    def _outcome(status: str, *, error_code: str | None = None) -> DeliverJobOutcome:
        return DeliverJobOutcome(
            status=status,
            message="failure summary",
            observed={"error_code": error_code},
            agent_claims={"summary": "", "claimed_files": [], "claimed_checks": []},
            operation_key="key",
            branch="onboarding/deliver-a-ticket/abc",
            pr_id=None,
            pr_url=None,
            worktree_path=None,
            operation_records=(),
            audit_events=(),
        )

    base = {
        "run_id": uuid.uuid4(),
        "org_id": uuid.uuid4(),
        "pipeline_id": uuid.uuid4(),
        "graph_json": {"nodes": [{"id": "deliver-ticket", "node_type": "manual", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA}], "edges": []},
        "input_payload": {},
        "node_type_map": {},
        "model_backend_hub": None,
        "connector_hub": None,
    }
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    executor._finalize_then_publish_completed = AsyncMock(return_value=SimpleNamespace(status="failed"))

    snapshot = SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG))
    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", AsyncMock(return_value=_outcome(DELIVER_STATUS_CHECKS_FAILED, error_code="checks_failed"))):
        await executor._execute_onboarding_job_run(snapshot=snapshot, **base)
    kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "onboarding.checks_failed"
    assert kwargs["error_detail"] == "failure summary"

    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", AsyncMock(side_effect=DeliverJobError("workspace refused", error_code="deliver_workspace_not_git"))):
        await executor._execute_onboarding_job_run(snapshot=snapshot, **base)
    kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "onboarding.workspace_not_git"
    assert kwargs["error_detail"] == "DeliverJobError: workspace refused"
    assert not kwargs["completed_node_outputs"]

    zero_node_job = AsyncMock(return_value=_outcome(DELIVER_STATUS_LOCAL_BRANCH))
    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", zero_node_job):
        await executor._execute_onboarding_job_run(
            snapshot=SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG)),
            **{**base, "graph_json": {"nodes": [], "edges": []}},
        )
    kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "onboarding.validation_failed"
    assert "placeholder node" in kwargs["error_detail"]
    assert not kwargs["completed_node_outputs"]
    zero_node_job.assert_not_awaited()

    for bad_snapshot in (
        SimpleNamespace(config_json=None),
        SimpleNamespace(config_json={}),
        SimpleNamespace(config_json={"other": 1}),
    ):
        assert await executor._execute_onboarding_job_run(snapshot=bad_snapshot, **base) is None

    executor._finalize_then_publish_completed.reset_mock()
    await executor._execute_onboarding_job_run(snapshot=SimpleNamespace(config_json="not-a-dict"), **base)
    kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    assert kwargs["final_status"] == "failed"
    assert kwargs["error_code"] == "onboarding.policy_invalid"


def test_resolve_onboarding_placeholder_node_accepts_only_single_manual_placeholder() -> None:
    from farna.core.library_service.onboarding_review_pr import REVIEW_INPUT_SCHEMA
    from farna.core.onboarding_jobs.deliver_ticket import DELIVER_INPUT_SCHEMA
    from farna.core.pipeline_engine.executor_parts.run_execute import _resolve_onboarding_placeholder_node

    assert _resolve_onboarding_placeholder_node({"nodes": [{"id": "n2", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}]}) == "n2"
    assert _resolve_onboarding_placeholder_node({"nodes": [{"id": "n2", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}]}, job=JobKind.DELIVER_A_TICKET) == "n2"
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node({"nodes": [{"id": "n2", "node_type": "manual", "input_schema_json": REVIEW_INPUT_SCHEMA}]})
    bad_graphs: list[Any] = [
        None,
        {"nodes": "not-a-list"},
        {"nodes": [], "edges": []},
        {"nodes": [{"id": "a", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}, {"id": "b", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}], "edges": []},
        {"nodes": [{"id": "a", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}], "edges": [{"id": "e"}]},
        {"nodes": ["not-a-node"]},
        {"nodes": [{"node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}]},
        {"nodes": [{"id": "   ", "node_type": "manual", "input_schema_json": DELIVER_INPUT_SCHEMA}]},
        {"nodes": [{"id": "a", "node_type": "agent", "input_schema_json": DELIVER_INPUT_SCHEMA}]},
        {"nodes": [{"id": "a", "node_type": "manual"}]},
        {"nodes": [{"id": "a", "node_type": "manual", "input_schema_json": None}]},
        {"nodes": [{"id": "a", "node_type": "manual", "input_schema_json": {"type": "object"}}]},
    ]
    for graph in bad_graphs:
        with pytest.raises(DeliverValidationError):
            _resolve_onboarding_placeholder_node(graph)


async def test_executor_onboarding_refuses_multi_node_graph() -> None:
    from farna.core.onboarding_jobs.deliver_ticket import DELIVER_STATUS_LOCAL_BRANCH

    outcome = DeliverJobOutcome(
        status=DELIVER_STATUS_LOCAL_BRANCH,
        message="local branch ready",
        observed={},
        agent_claims={"summary": "", "claimed_files": [], "claimed_checks": []},
        operation_key="key",
        branch="onboarding/deliver-a-ticket/abc",
        pr_id=None,
        pr_url=None,
        worktree_path=None,
        operation_records=(),
        audit_events=(),
    )
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    executor._finalize_then_publish_completed = AsyncMock(return_value=SimpleNamespace(status="failed"))
    bad_graphs: list[Any] = [
        {
            "nodes": [
                {"id": "a", "node_type": "manual", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA},
                {"id": "b", "node_type": "agent", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA},
            ],
            "edges": [{"id": "e", "source": "a", "target": "b", "type": "default"}],
        },
        {"nodes": None},
    ]
    job_mock = AsyncMock(return_value=outcome)
    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", job_mock):
        for graph_json in bad_graphs:
            executor._finalize_then_publish_completed.reset_mock()
            await executor._execute_onboarding_job_run(
                run_id=uuid.uuid4(),
                org_id=uuid.uuid4(),
                pipeline_id=uuid.uuid4(),
                graph_json=graph_json,
                snapshot=SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG)),
                input_payload={},
                node_type_map={},
                model_backend_hub=None,
                connector_hub=None,
            )
            kwargs = executor._finalize_then_publish_completed.await_args.kwargs
            assert kwargs["final_status"] == "failed"
            assert kwargs["error_code"] == "onboarding.validation_failed"
            assert "placeholder node" in kwargs["error_detail"]
            assert not kwargs["completed_node_outputs"]
    job_mock.assert_not_awaited()


def test_check_command_policy_allows_scoped_commands_and_rejects_others() -> None:
    assert _parse_check_command("pytest -q") == ["pytest", "-q"]
    assert _parse_check_command("python3 -m pytest -q") == ["python3", "-m", "pytest", "-q"]
    assert _parse_check_command("python -m ruff check src") == ["python", "-m", "ruff", "check", "src"]
    with pytest.raises(DeliverValidationError, match="only allowed ruff"):
        _parse_check_command("python3 -m ruff format src")
    assert _parse_check_command("ruff check src") == ["ruff", "check", "src"]
    with pytest.raises(DeliverValidationError, match="only allowed ruff"):
        _parse_check_command("ruff format src")
    assert _parse_check_command("npm test") == ["npm", "test"]
    assert _parse_check_command("pnpm run lint") == ["pnpm", "run", "lint"]
    with pytest.raises(DeliverValidationError, match="only run test"):
        _parse_check_command("pnpm exec sh")
    with pytest.raises(DeliverValidationError, match="plain script name"):
        _parse_check_command("pnpm run ../bad")
    assert _parse_check_command("yarn lint") == ["yarn", "lint"]
    with pytest.raises(DeliverValidationError, match="only run test"):
        _parse_check_command("yarn build")
    assert _parse_check_command("go test ./...") == ["go", "test", "./..."]
    with pytest.raises(DeliverValidationError, match="only run test or vet"):
        _parse_check_command("go build ./...")
    assert _parse_check_command("cargo test") == ["cargo", "test"]
    with pytest.raises(DeliverValidationError, match="only run test or check"):
        _parse_check_command("cargo build")
    assert _parse_check_command("make test") == ["make", "test"]
    with pytest.raises(DeliverValidationError, match="only run test, check or lint"):
        _parse_check_command("make install")
    assert _parse_check_command("tox") == ["tox"]
    assert _parse_check_command("nox") == ["nox"]
    for bad in ("", "   ", "x" * 600, "/usr/bin/pytest", "pytest; rm -rf /", "pytest && id", "python3 -c 'x'", "PYTHONPATH=x pytest", 'python3 -m pytest "', 123):
        with pytest.raises(DeliverValidationError):
            _parse_check_command(cast("Any", bad))


async def test_sandbox_enforces_time_budget_and_refuses_hostile_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _init_repo(tmp_path)
    spawn = AsyncMock()
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.asyncio.create_subprocess_exec", spawn)

    async def _hostile(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response(checks=["sh -c 'cat /proc/1/environ'"])

    hostile_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_hostile)
    with pytest.raises(DeliverValidationError, match="not allowed"):
        await hostile_sandbox.implement(_request(root, provider="github"))
    spawn.assert_not_awaited()

    monkeypatch.undo()
    times = iter([0.0, 20.0])
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._now", lambda: next(times))

    async def _invoke(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response()

    late_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_invoke)
    late_request = _request(root, provider="github", max_runtime_seconds=10)
    await late_sandbox.prepare_workspace(late_request)
    with pytest.raises(DeliverJobError) as late:
        await late_sandbox.implement(late_request)
    assert late.value.error_code == "budget_exceeded"

    monkeypatch.undo()
    times = iter([0.0, 0.0, 1.0, 10.0, 10.0])
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._now", lambda: next(times))

    async def _one_check(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response(checks=["python3 -m pytest --version"])

    sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_one_check, sandbox=_FakeProcessSandbox())
    request = _request(root, provider="github", max_runtime_seconds=10)
    await sandbox.prepare_workspace(request)
    await sandbox.implement(request)
    checks = await sandbox.run_checks(request)
    assert checks.budget_exceeded is True
    assert checks.passed is False
    assert len(checks.checks) == 1

    monkeypatch.undo()
    times = iter([0.0, 0.0, 0.0, 9.0, 20.0, 20.0])
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._now", lambda: next(times))

    async def _two_checks(prompt: str) -> dict[str, Any]:
        del prompt
        return _agent_response(checks=["python3 -m pytest --version", "python3 -m pytest --version"])

    second_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_two_checks, sandbox=_FakeProcessSandbox())
    await second_sandbox.prepare_workspace(request)
    await second_sandbox.implement(request)
    second_checks = await second_sandbox.run_checks(request)
    assert second_checks.budget_exceeded is True
    assert len(second_checks.checks) == 2
    assert "budget was exhausted" in second_checks.checks[1]["output_excerpt"]

    monkeypatch.undo()
    times = iter([0.0, 0.0])
    timeout_sandbox = _WorkspaceDeliverSandbox(root, local=False, invoke=_invoke)
    await timeout_sandbox.prepare_workspace(request)
    await timeout_sandbox.implement(request)

    async def _timeout_wait_for(coro: Any, **kwargs: Any) -> Any:
        del kwargs
        coro.close()
        raise TimeoutError

    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime._now", lambda: 0.0)
    monkeypatch.setattr("farna.core.onboarding_jobs.deliver_ticket_runtime.asyncio.wait_for", _timeout_wait_for)
    with pytest.raises(DeliverJobError) as timed_out:
        await timeout_sandbox.implement(request)
    assert timed_out.value.error_code == "budget_exceeded"


async def test_resolve_tracker_ticket_and_audit_events(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.onboarding_jobs.audit import AuditEventType, build_audit_event

    deliver_input = validate_deliver_input({"task": "Fix", "provider": "github", "owner": "o", "repository": "r", "tracker_provider": "linear", "tracker_issue": "FAR-1"})
    assert deliver_input.tracker_provider == "linear"
    assert deliver_input.tracker_issue == "FAR-1"
    plain_input = validate_deliver_input({"task": "Fix", "provider": "github", "owner": "o", "repository": "r"})
    assert await resolve_tracker_ticket(plain_input, org_id=VALID_ORG_ID, session_factory=MagicMock(), connector_hub=None) is None
    with pytest.raises(DeliverJobError) as no_hub:
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=MagicMock(), connector_hub=None)
    assert no_hub.value.error_code == "deliver_tracker_unavailable"

    row = SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)
    factory = _session_factory([])

    async def _rows(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = [row]
        return result

    factory.session.execute = _rows  # type: ignore[method-assign]

    async def _linear_query(query: Any) -> Any:
        if query.resource == "issue":
            return SimpleNamespace(records=[{"identifier": "FAR-1", "title": "Fix"}])
        if query.resource == "issue_body":
            return SimpleNamespace(records=[{"body": "Ticket body details"}])
        raise AssertionError(f"unexpected resource: {query.resource}")

    connector = SimpleNamespace(query=AsyncMock(side_effect=_linear_query))
    hub = SimpleNamespace(get=MagicMock(return_value=connector))
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        ticket = await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=hub)
    assert ticket is not None
    assert "FAR-1" in ticket
    assert "Ticket body details" in ticket
    assert [call.args[0].resource for call in connector.query.await_args_list] == ["issue", "issue_body"]
    assert all(call.args[0].filters == {"issue_ref": "FAR-1"} for call in connector.query.await_args_list)

    bodyless_queries = AsyncMock(side_effect=[SimpleNamespace(records=[{"identifier": "FAR-1", "title": "Fix"}]), SimpleNamespace(records=[])])
    bodyless = SimpleNamespace(query=bodyless_queries)
    bodyless_hub = SimpleNamespace(get=MagicMock(return_value=bodyless))
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        assert await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=bodyless_hub) is not None

    jira_input = validate_deliver_input({"task": "Fix", "provider": "github", "owner": "o", "repository": "r", "tracker_provider": "jira", "tracker_issue": "ABC-1"})
    jira_connector = SimpleNamespace(query=AsyncMock(return_value=SimpleNamespace(records=[{"key": "ABC-1", "fields": {"summary": "Fix"}}])))
    jira_hub = SimpleNamespace(get=MagicMock(return_value=jira_connector))
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        jira_ticket = await resolve_tracker_ticket(jira_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=jira_hub)
    assert jira_ticket is not None
    assert "ABC-1" in jira_ticket

    empty_ticket_hub = SimpleNamespace(get=MagicMock(return_value=SimpleNamespace(query=AsyncMock(return_value=SimpleNamespace(records=[])))))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as empty_ticket,
    ):
        await resolve_tracker_ticket(jira_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=empty_ticket_hub)
    assert empty_ticket.value.error_code == "deliver_tracker_read_failed"

    failing_connector = SimpleNamespace(query=AsyncMock(side_effect=RuntimeError("boom ghp_abcdefghijklmnopqrstuvwxyz0123456789")))
    failing_hub = SimpleNamespace(get=MagicMock(return_value=failing_connector))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as read_failed,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=failing_hub)
    assert read_failed.value.error_code == "deliver_tracker_read_failed"
    assert "ghp_" not in str(read_failed.value)

    non_mapping_hub = SimpleNamespace(get=MagicMock(return_value=SimpleNamespace(query=AsyncMock(return_value=SimpleNamespace(records=[["not", "mapping"]])))))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as bad_ticket,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=non_mapping_hub)
    assert bad_ticket.value.error_code == "deliver_tracker_read_failed"

    missing_resolver_hub = SimpleNamespace(get=MagicMock(return_value=SimpleNamespace(query=None)))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as missing_resolver,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=missing_resolver_hub)
    assert missing_resolver.value.error_code == "deliver_tracker_read_failed"

    async def _empty_rows(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        return result

    factory.session.execute = _empty_rows  # type: ignore[method-assign]
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as unavailable,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=hub)
    assert unavailable.value.error_code == "deliver_tracker_unavailable"
    factory.session.execute = _rows  # type: ignore[method-assign]

    nonexistent_hub = SimpleNamespace(get=MagicMock(side_effect=ConnectorNotFoundError(uuid.uuid4())))
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as missing_tracker,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=nonexistent_hub)
    assert missing_tracker.value.error_code == "deliver_tracker_unavailable"

    non_text_body = SimpleNamespace(
        query=AsyncMock(
            side_effect=[
                SimpleNamespace(records=[{"identifier": "FAR-1"}]),
                SimpleNamespace(records=[{"body": None}]),
            ]
        )
    )
    with patch("farna.db.background.apply_background_grant", AsyncMock()):
        ticket = await resolve_tracker_ticket(
            deliver_input,
            org_id=VALID_ORG_ID,
            session_factory=factory,
            connector_hub=SimpleNamespace(get=MagicMock(return_value=non_text_body)),
        )
    assert ticket is not None
    assert "description" not in ticket

    private_row = SimpleNamespace(id=uuid.uuid4(), visibility="team", owner_team_id=uuid.uuid4())

    async def _private_rows(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = [private_row]
        return result

    factory.session.execute = _private_rows  # type: ignore[method-assign]
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as mismatch,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=hub, pipeline_owner_team_id=uuid.uuid4())
    assert mismatch.value.error_code == "connector_team_mismatch"

    async def _ambiguous_rows(statement: Any) -> Any:
        del statement
        result = MagicMock()
        result.scalars.return_value.all.return_value = [row, SimpleNamespace(id=uuid.uuid4(), visibility="org", owner_team_id=None)]
        return result

    factory.session.execute = _ambiguous_rows  # type: ignore[method-assign]
    with (
        patch("farna.db.background.apply_background_grant", AsyncMock()),
        pytest.raises(DeliverJobError) as ambiguous_tracker,
    ):
        await resolve_tracker_ticket(deliver_input, org_id=VALID_ORG_ID, session_factory=factory, connector_hub=hub)
    assert ambiguous_tracker.value.error_code == "deliver_tracker_ambiguous"

    event = build_audit_event(AuditEventType.REFUSAL, job="deliver-a-ticket", details={"refusal_reason": "checks_failed"})
    outcome = DeliverJobOutcome(
        status="checks_failed",
        message="checks failed",
        observed={"error_code": "checks_failed"},
        agent_claims={"summary": "", "claimed_files": [], "claimed_checks": []},
        operation_key="key",
        branch="onboarding/deliver-a-ticket/abc",
        pr_id=None,
        pr_url=None,
        worktree_path=None,
        operation_records=(),
        audit_events=(event,),
    )
    append = AsyncMock()
    monkeypatch.setattr("farna.core.audit_logger.background.append_background_audit_event", append)
    await _emit_audit_events(session_factory=MagicMock(), org_id=VALID_ORG_ID, run_id=str(uuid.uuid4()), outcome=outcome)
    assert append.await_count == 1
    kwargs = append.await_args.kwargs
    assert kwargs["event_type"] == "onboarding_job.refusal"
    assert kwargs["resource_type"] == "run"
    assert kwargs["payload_json"]["job"] == "deliver-a-ticket"

    append.reset_mock()
    await _emit_audit_events(session_factory=MagicMock(), org_id=VALID_ORG_ID, run_id="not-a-uuid", outcome=outcome)
    assert append.await_args.kwargs["resource_id"] is None


async def test_materialize_forge_workspace_fails_closed_on_read_error(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    for error, expected in (
        (ConnectorPermissionError("denied"), "onboarding.connector_permission_denied"),
        (CodeSourceRateLimitError("limited"), "onboarding.code_source_rate_limited"),
    ):
        adapter = _ForgeReadAdapter(
            pages=[_Page([{"path": "src/app.py"}])],
            responses={"src/app.py": error},
        )
        with pytest.raises(DeliverJobError) as excinfo:
            await _materialize_forge_workspace(cast("Any", adapter), "main", root)
        assert excinfo.value.error_code == expected
        assert not (root / "src" / "app.py").exists()


def test_safe_target_rejects_sensitive_paths_and_intermediate_symlink_to_git(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / ".git" / "hooks").mkdir(parents=True)
    (root / ".github" / "workflows").mkdir(parents=True)
    alias = root / "alias"
    alias.symlink_to(root / ".git", target_is_directory=True)
    workflow_alias = root / "workflows"
    workflow_alias.symlink_to(root / ".github" / "workflows", target_is_directory=True)

    for path in (".env", ".env.local", ".npmrc", ".netrc", "id_rsa", "id_ed25519", "secrets.json", "secrets.yaml", "secrets.yml", "keys/server.pem", "keys/server.key", "credentials"):
        with pytest.raises(DeliverValidationError, match="secret-bearing"):
            _safe_target(root, path)
    for path in ("alias/config", "workflows/ci.yml"):
        with pytest.raises(DeliverValidationError, match="symlink"):
            _safe_target(root, path)


def test_safe_target_rejects_symlink_resolving_into_git_or_workflows(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / "real.yml").write_text("name: ci", encoding="utf-8")
    link = root / "link.yml"
    link.symlink_to(root / ".github" / "workflows" / "ci.yml")
    with pytest.raises(DeliverValidationError, match="symlink"):
        _safe_target(root, "link.yml")


async def test_local_sandbox_rejects_subdirectory_of_enclosing_git_repository(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "outer")
    subdir = repo / "subdir"
    subdir.mkdir()
    sandbox = _WorkspaceDeliverSandbox(subdir, local=True, invoke=AsyncMock())
    with pytest.raises(DeliverJobError) as not_root:
        await sandbox.prepare_workspace(_request(subdir))
    assert not_root.value.error_code == "deliver_workspace_not_git"
    assert "repository root" in str(not_root.value)


async def test_executor_onboarding_loads_and_persists_operation_records_and_retry_policy() -> None:
    from farna.core.onboarding_jobs.deliver_ticket import DELIVER_STATUS_PR_OPENED
    from farna.core.onboarding_jobs.idempotency import OperationRecord

    prior = OperationRecord(key="prior-key", operation="branch.push", identifier="prior-branch")
    new = OperationRecord(key="new-key", operation="pr.create", identifier="42")
    outcome = DeliverJobOutcome(
        status=DELIVER_STATUS_PR_OPENED,
        message="opened",
        observed={"last_successful_step": "pull_request_opened"},
        agent_claims={"summary": "done", "claimed_files": [], "claimed_checks": []},
        operation_key="new-key",
        branch="onboarding/deliver-a-ticket/abc",
        pr_id="42",
        pr_url="https://forge.test/pr/42",
        worktree_path=None,
        operation_records=(new,),
        audit_events=(),
    )
    captured: dict[str, Any] = {}

    async def _run_job(**kwargs: Any) -> DeliverJobOutcome:
        captured.update(kwargs)
        return outcome

    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._load_onboarding_operation_records = AsyncMock(return_value=(prior,))
    executor._execute_retry_policy = AsyncMock(return_value=("none", "failed", "onboarding.checks_failed", "retry checked"))
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    executor._finalize_then_publish_completed = AsyncMock(return_value=SimpleNamespace(status="complete"))
    broker = MagicMock()
    stream_config = SimpleNamespace(completed_node_outputs={}, broker=broker)
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    scope = SimpleNamespace(run_id=run_id, org_id=org_id, pipeline_id=pipeline_id)
    snapshot = SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG))
    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", AsyncMock(side_effect=_run_job)):
        await executor._execute_onboarding_job_run(
            run_id=run_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            graph_json={"nodes": [{"id": "deliver-ticket", "node_type": "manual", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA}], "edges": []},
            snapshot=snapshot,
            input_payload={},
            node_type_map={"deliver-ticket": "manual"},
            model_backend_hub=None,
            connector_hub=None,
            scope=scope,
            stream_config=stream_config,
            is_correction_run=False,
            graph_idempotent=True,
        )
    assert captured["records"] == (prior,)
    finalize_kwargs = executor._finalize_then_publish_completed.await_args.kwargs
    output = finalize_kwargs["completed_node_outputs"]["deliver-ticket"]
    assert output["operation_records"] == [{"key": "new-key", "operation": "pr.create", "identifier": "42"}]
    executor._execute_retry_policy.assert_awaited_once()
    assert executor._execute_retry_policy.await_args.kwargs["retry_policy_eligible"] is True


async def test_executor_onboarding_publishes_run_failed_terminal_event() -> None:
    from farna.core.onboarding_jobs.deliver_ticket import DELIVER_STATUS_CHECKS_FAILED

    outcome = DeliverJobOutcome(
        status=DELIVER_STATUS_CHECKS_FAILED,
        message="checks failed",
        observed={"error_code": "checks_failed"},
        agent_claims={"summary": "", "claimed_files": [], "claimed_checks": []},
        operation_key="key",
        branch="onboarding/deliver-a-ticket/abc",
        pr_id=None,
        pr_url=None,
        worktree_path=None,
        operation_records=(),
        audit_events=(),
    )
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = MagicMock()
    executor._load_onboarding_operation_records = AsyncMock(return_value=())
    executor._execute_retry_policy = AsyncMock(return_value=("none", "failed", "onboarding.checks_failed", "checks failed"))
    executor._run_post_stream_and_teardown = AsyncMock(side_effect=lambda **kw: (kw["final_status"], kw["error_code"], kw["error_detail"]))
    executor._finalize_then_publish_completed = AsyncMock(return_value=SimpleNamespace(status="failed"))
    broker = MagicMock()
    stream_config = SimpleNamespace(completed_node_outputs={}, broker=broker)
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    with patch("farna.core.onboarding_jobs.deliver_ticket_runtime.run_deliver_ticket_onboarding_job", AsyncMock(return_value=outcome)):
        await executor._execute_onboarding_job_run(
            run_id=run_id,
            org_id=org_id,
            pipeline_id=pipeline_id,
            graph_json={"nodes": [{"id": "deliver-ticket", "node_type": "manual", "input_schema_json": bundle.DELIVER_INPUT_SCHEMA}], "edges": []},
            snapshot=SimpleNamespace(config_json=dict(bundle.ONBOARDING_JOB_CONFIG)),
            input_payload={},
            node_type_map={},
            model_backend_hub=None,
            connector_hub=None,
            scope=SimpleNamespace(run_id=run_id, org_id=org_id, pipeline_id=pipeline_id),
            stream_config=stream_config,
        )
    broker.publish.assert_called_once_with("run_failed", {"error": "onboarding.checks_failed", "detail": "checks failed"})


async def test_load_onboarding_operation_records_reads_previous_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from farna.core.pipeline_engine.executor_parts import run_execute

    @asynccontextmanager
    async def _begin() -> Any:
        yield

    class _Session:
        def begin(self) -> Any:
            return _begin()

    @asynccontextmanager
    async def _session_cm() -> Any:
        yield _Session()

    outputs = {
        "node-1": {
            "operation_records": [
                {"key": "k1", "operation": "branch.push", "identifier": "branch-1"},
                {"key": "k2", "operation": "pr.create", "identifier": 42},
                "not-a-mapping",
                {"operation": "missing-key"},
            ]
        },
        "node-2": {"operation_records": "not-a-list"},
        "node-3": "not-a-mapping",
    }

    def _fake_ref(name: str) -> Any:
        if name in {"set_rls_org", "set_rls_execution_context"}:
            return AsyncMock()
        if name == "read_run_blobs":
            return AsyncMock(return_value=SimpleNamespace(outputs=outputs))
        raise AssertionError(name)

    monkeypatch.setattr(run_execute, "_ref", _fake_ref)
    executor = PipelineExecutor.__new__(PipelineExecutor)
    executor._session_factory = _session_cm
    records = await executor._load_onboarding_operation_records(run_id=uuid.uuid4(), org_id=uuid.uuid4())
    assert [(record.key, record.operation, record.identifier) for record in records] == [
        ("k1", "branch.push", "branch-1"),
        ("k2", "pr.create", None),
    ]
    assert not run_execute._operation_records_from_blobs(SimpleNamespace(outputs="not-a-mapping"))


def test_connector_checklist_skips_optional_agent_refs() -> None:
    from farna.core.library_service.install import _build_connector_checklist

    checklist = _build_connector_checklist(
        {
            "agents": [
                {
                    "connector_type_refs": [
                        {"connector_type_id": "github", "optional": True},
                        {"connector_type_id": "gitlab"},
                    ]
                }
            ]
        }
    )
    assert [entry["connector_type_id"] for entry in checklist] == ["gitlab"]
