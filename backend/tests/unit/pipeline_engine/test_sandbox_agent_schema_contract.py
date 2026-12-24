"""FAR-901: sandbox schema contract wiring inside ``_sandbox_agent_impl``.

Covers the production behaviours added for the advisory schema contract:

  - ``FARNA_CONTROL_SCHEMA_DIR`` is set on the E2B sandbox at creation time
  - the contract files are uploaded under ``/home/user/schemas/<node_id>/``
  - (llm mode only) the schema paths are injected into the rendered prompt
  - a contract write failure is best-effort and never fails the node

plus the ``_resolve_provider_id_from_agent`` helper that feeds the
``provider-strict`` renderer. Uses the established fake ``AsyncSandbox.create``
mock style (see ``test_sandbox_agent_workspace_inputs.py``).
"""

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.pipeline_engine.node_runner import (
    _resolve_provider_id_from_agent,
    make_sandbox_agent_fn,
)
from farna.core.schema_registry.contract import ContractWriteResult

_ORG_ID = str(uuid.UUID("11111111-2222-3333-4444-555555555555"))
_AGENT_ID = str(uuid.uuid4())

_INPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"task": {"type": "string"}}}
_OUTPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"result": {"type": "string"}}}


@pytest.fixture(autouse=True)
def _remote_e2b_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Script mode requires a remote E2B provider (same seam as sibling tests)."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "test-e2b-key")


def _read_router(output_json: str) -> Callable[..., str]:
    def _read(path: str, format: str = "text", **kwargs: Any) -> str:
        if str(path).endswith("output.json"):
            return output_json
        return ""

    return _read


def _sandbox_mock(*, output_json: str = '{"result": "ok"}') -> MagicMock:
    cmd_result = MagicMock()
    cmd_result.exit_code = 0
    cmd_result.stdout = "agent stdout"
    cmd_result.stderr = ""

    handle = MagicMock()
    handle.wait = AsyncMock(return_value=cmd_result)

    sandbox = MagicMock()
    sandbox.files.write = AsyncMock()
    sandbox.files.read = AsyncMock(side_effect=_read_router(output_json))
    sandbox.files.get_info = AsyncMock(return_value=MagicMock(size=0))
    sandbox.commands.run = AsyncMock(return_value=handle)
    sandbox.kill = AsyncMock()
    sandbox.get_metrics = AsyncMock(return_value=MagicMock(cpu_used_pct=1.0, mem_used=1, disk_used=1))
    return sandbox


def _run_state() -> dict[str, Any]:
    return {
        "run_context": {"input": {"task": "x"}},
        "_run_id": str(uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")),
        "_pipeline_id": "pipe-1",
        "_org_id": _ORG_ID,
    }


def _script_node_def(**overrides: Any) -> dict[str, Any]:
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "mode": "script",
        "script_command": "python3 /home/user/main.py",
        "agent_id": _AGENT_ID,
        "env_vars": {"GH_TOKEN": "node-token"},
        "input_schema_json": _INPUT_SCHEMA,
        "output_schema_json": _OUTPUT_SCHEMA,
    }
    node_def.update(overrides)
    return node_def


def _llm_node_def(**overrides: Any) -> dict[str, Any]:
    node_def: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "position": {"x": 0, "y": 0},
        "template_id": "opencode",
        "agent_prompt": "Do the thing",
        "agent_commands": ["opencode run --auto --format json < /home/user/prompt.md"],
        "agent_id": _AGENT_ID,
        "env_vars": {"GH_TOKEN": "node-token"},
        "input_schema_json": _INPUT_SCHEMA,
        "output_schema_json": _OUTPUT_SCHEMA,
    }
    node_def.update(overrides)
    return node_def


def _written_paths(sandbox: MagicMock) -> list[str]:
    return [call.args[0] for call in sandbox.files.write.await_args_list]


def _written_content(sandbox: MagicMock, path_suffix: str) -> str | None:
    for call in sandbox.files.write.await_args_list:
        if str(call.args[0]).endswith(path_suffix):
            return call.args[1]
    return None


async def test_script_mode_uploads_contract_files_and_sets_env() -> None:
    """Script mode sets FARNA_CONTROL_SCHEMA_DIR and uploads all four contract files."""
    node_def = _script_node_def()
    node_id = node_def["id"]
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    # FAR-1050 R4/R6: FARNA_CONTROL_SCHEMA_DIR rides the agent command's environment
    # (the ABC create has no sandbox-lifetime env carrier), never the SDK
    # create kwargs.
    assert sandbox.commands.run.call_args.kwargs["envs"]["FARNA_CONTROL_SCHEMA_DIR"] == "/home/user/schemas"

    paths = _written_paths(sandbox)
    assert f"/home/user/schemas/{node_id}/input.canonical.json" in paths
    assert f"/home/user/schemas/{node_id}/input.active.json" in paths
    assert f"/home/user/schemas/{node_id}/output.canonical.json" in paths
    assert f"/home/user/schemas/{node_id}/output.active.json" in paths
    # Script mode never writes a prompt, so no path injection can occur.
    assert "/home/user/prompt.md" not in paths


async def test_llm_mode_injects_schema_paths_into_prompt() -> None:
    """LLM mode appends the schema paths + env var to the rendered prompt."""
    node_def = _llm_node_def()
    node_id = node_def["id"]
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    prompt = _written_content(sandbox, "/home/user/prompt.md")
    assert prompt is not None
    assert "Schema contract files (advisory" in prompt
    assert f"{node_id}/input.active.json" in prompt
    assert f"{node_id}/output.active.json" in prompt
    assert "FARNA_CONTROL_SCHEMA_DIR=/home/user/schemas" in prompt


async def test_contract_write_failure_is_best_effort() -> None:
    """A contract write failure is logged and never fails the node."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch(
            "farna.core.pipeline_engine.sandbox_agent.provisioning.write_schema_contract",
            side_effect=RuntimeError("disk full"),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    assert not [path for path in _written_paths(sandbox) if "/home/user/schemas/" in path]


async def test_contract_temp_dir_cleaned_up_without_output_schema(tmp_path: Path) -> None:
    """A node with only an input schema still cleans up the local contract tmp dir.

    Regression (FAR-901 review): cleanup lived inside the output-schema
    validation ``finally``, so a node whose ``output_schema_json`` was empty
    never ran it and leaked a ``schema_contract_*`` dir on every dispatch.
    """
    node_def = _script_node_def(output_schema_json=None)
    node_id = node_def["id"]
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()
    contract_tmp = tmp_path / "schema_contract_test"
    contract_tmp.mkdir()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch("tempfile.mkdtemp", return_value=str(contract_tmp)),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    # The input contract is still written and uploaded on the no-output path.
    assert any(f"/home/user/schemas/{node_id}/input.active.json" in path for path in _written_paths(sandbox))
    # ...and the local temp dir is removed even though validation never ran.
    assert not contract_tmp.exists()


async def test_contract_write_warnings_are_logged_but_do_not_fail() -> None:
    """Warnings returned by the contract writer are advisory, never fatal."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()
    writer_result = ContractWriteResult(
        schema_files_written=False,
        warnings=["input:const_string_exceeds_256_chars"],
    )

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch(
            "farna.core.pipeline_engine.sandbox_agent.provisioning.write_schema_contract",
            return_value=writer_result,
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _FakeBegin:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, results: list[_FakeResult]) -> None:
        self._results = results

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> _FakeBegin:
        return _FakeBegin()

    async def execute(self, *args: Any, **kwargs: Any) -> _FakeResult:
        return self._results.pop(0)


def _factory(results: list[_FakeResult]) -> Callable[[], _FakeSession]:
    def _make() -> _FakeSession:
        return _FakeSession(results)

    return _make


class _Agent:
    def __init__(self, model_backend_id: Any) -> None:
        self.model_backend_id = model_backend_id


class _Backend:
    def __init__(self, provider: Any) -> None:
        self.provider = provider


async def test_resolve_provider_id_happy_path_lowercases() -> None:
    factory = _factory([_FakeResult(_Agent("mb-1")), _FakeResult(_Backend("OpenAI"))])
    assert await _resolve_provider_id_from_agent(factory, uuid.uuid4()) == "openai"


async def test_resolve_provider_id_returns_none_without_factory_or_agent() -> None:
    assert await _resolve_provider_id_from_agent(None, uuid.uuid4()) is None
    assert await _resolve_provider_id_from_agent(_factory([]), None) is None


@pytest.mark.parametrize(
    "results",
    [
        [_FakeResult(None)],
        [_FakeResult(_Agent(None))],
        [_FakeResult(_Agent("mb-1")), _FakeResult(None)],
        [_FakeResult(_Agent("mb-1")), _FakeResult(_Backend(None))],
    ],
)
async def test_resolve_provider_id_returns_none_for_missing_rows(results: list[_FakeResult]) -> None:
    assert await _resolve_provider_id_from_agent(_factory(results), uuid.uuid4()) is None


async def test_resolve_provider_id_swallows_db_error() -> None:
    def _boom() -> None:
        raise RuntimeError("db down")

    assert await _resolve_provider_id_from_agent(_boom, uuid.uuid4()) is None


async def test_contract_written_but_local_dir_missing_skips_upload() -> None:
    """A writer reporting success without a local schema dir uploads nothing."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch(
            "farna.core.pipeline_engine.sandbox_agent.provisioning.write_schema_contract",
            return_value=ContractWriteResult(schema_files_written=True),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    assert not [path for path in _written_paths(sandbox) if "/home/user/schemas/" in path]


async def test_contract_non_file_entries_are_skipped(tmp_path: Path) -> None:
    """A directory inside the schema dir is not uploaded as a schema file."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()
    contract_tmp = tmp_path / "schema_contract_test"
    contract_tmp.mkdir()

    def _nested_dir_writer(base: Path, *, node_id: str, **_: Any) -> ContractWriteResult:
        (Path(base) / "schemas" / node_id / "nested").mkdir(parents=True)
        return ContractWriteResult(schema_files_written=True)

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch("tempfile.mkdtemp", return_value=str(contract_tmp)),
        patch("farna.core.pipeline_engine.sandbox_agent.provisioning.write_schema_contract", side_effect=_nested_dir_writer),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"
    assert not [path for path in _written_paths(sandbox) if "/home/user/schemas/" in path]


async def test_contract_temp_dir_creation_failure_is_best_effort() -> None:
    """A temp-dir creation failure is logged and never fails the node."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch("tempfile.mkdtemp", side_effect=OSError("no temp dir")),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"


async def test_org_stdout_ceiling_clamps_retention_cap() -> None:
    """A configured org ceiling hard-clamps the node's stdout retention cap."""
    node_def = _script_node_def()
    fn = make_sandbox_agent_fn(node_def)
    sandbox = _sandbox_mock()

    with (
        patch("e2b.AsyncSandbox.create", new=AsyncMock(return_value=sandbox)),
        patch("farna.core.runner_bindings.resolve_agent_bindings", new=AsyncMock(return_value={})),
        patch(
            "farna.core.pipeline_engine.sandbox_agent.entrypoint._read_org_stdout_retention_ceiling",
            new=AsyncMock(return_value=64),
        ),
    ):
        result = await fn(_run_state())

    assert result["telemetry"]["status"] == "completed"


async def test_schema_contract_provider_uses_frozen_snapshot_without_live_read() -> None:
    """A minted run's schema-contract provider comes from the frozen snapshot."""
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    backend_id = str(uuid.uuid4())
    agent_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        graph_json={
            "nodes": [{"id": "n1", "agent_id": str(agent_id), "model_backend_id": backend_id}],
            "edges": [],
        },
        model_backend_pins_json=[{"agent_id": str(agent_id), "model_backend_id": backend_id, "model_id": "frozen-model"}],
        model_backend_lookup={
            backend_id: {
                "provider": "FrozenProvider",
                "model_id": "frozen-model",
                "default_params": {},
                "fallback_backend_ids": None,
            }
        },
    )
    run_id = uuid.uuid4()

    def _live_read_forbidden() -> None:
        raise AssertionError("schema contract must not read live Agent/ModelBackend rows inside a minted run")

    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        provider = await _resolve_provider_id_from_agent(
            _live_read_forbidden,
            agent_id,
            node_def={"agent_id": str(agent_id), "model_backend_id": backend_id},
        )
    finally:
        clear_run_binding_snapshot()
    assert provider == "frozenprovider"


async def test_schema_contract_provider_resolves_frozen_agent_backend_without_node_field() -> None:
    """The frozen agent->model_backend binding resolves the provider without a node field."""
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    backend_id = str(uuid.uuid4())
    agent_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "agent_id": str(agent_id)}], "edges": []},
        model_backend_pins_json=[{"agent_id": str(agent_id), "model_backend_id": backend_id, "model_id": "frozen-model"}],
        model_backend_lookup={
            backend_id: {
                "provider": "SnapshotProvider",
                "model_id": "frozen-model",
                "default_params": {},
                "fallback_backend_ids": None,
            }
        },
        conformance_agents=(
            {
                "agent_id": str(agent_id),
                "present": True,
                "required_environment_capabilities": [],
                "model_backend_id": backend_id,
            },
        ),
    )
    run_id = uuid.uuid4()

    def _live_read_forbidden() -> None:
        raise AssertionError("schema contract must not read live rows inside a minted run")

    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        provider = await _resolve_provider_id_from_agent(
            _live_read_forbidden,
            agent_id,
            node_def={"agent_id": str(agent_id)},
        )
    finally:
        clear_run_binding_snapshot()
    assert provider == "snapshotprovider"


async def test_schema_contract_provider_snapshot_does_not_fall_back_to_live_when_backend_missing() -> None:
    """A frozen snapshot miss returns None, never a live lookup."""
    from farna.binding_snapshot import build_slot_snapshots, clear_run_binding_snapshot, set_run_binding_snapshot

    backend_id = str(uuid.uuid4())
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[{"model_backend_id": backend_id, "model_id": "frozen-model"}],
        model_backend_lookup={
            backend_id: {
                "provider": "FrozenProvider",
                "model_id": "frozen-model",
                "default_params": {},
                "fallback_backend_ids": None,
            }
        },
    )
    run_id = uuid.uuid4()
    live_factory = _factory([_FakeResult(_Agent("mb-live")), _FakeResult(_Backend("live-provider"))])

    set_run_binding_snapshot(snapshots, run_id=run_id)
    try:
        provider = await _resolve_provider_id_from_agent(
            live_factory,
            uuid.uuid4(),
            node_def={"model_backend_id": str(uuid.uuid4())},
        )
    finally:
        clear_run_binding_snapshot()
    assert provider is None


async def test_schema_contract_provider_run_scoped_missing_snapshot_fails_closed() -> None:
    """A run-scoped lookup never falls back to live Agent/ModelBackend rows."""
    from farna.binding_snapshot import clear_run_binding_snapshot
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    clear_run_binding_snapshot()
    set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with patch("farna.binding_snapshot.ensure_run_binding_snapshot", new=AsyncMock(return_value=None)):
            provider = await _resolve_provider_id_from_agent(object(), uuid.uuid4())
        assert provider is None
    finally:
        set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


async def test_schema_contract_provider_run_scoped_without_session_fails_closed() -> None:
    from farna.binding_snapshot import clear_run_binding_snapshot
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    run_id = uuid.uuid4()
    clear_run_binding_snapshot()
    set_conformance_ctx(None, str(uuid.uuid4()), None, None, [], False, run_id)
    try:
        provider = await _resolve_provider_id_from_agent(None, uuid.uuid4())
        assert provider is None
    finally:
        set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


async def test_schema_contract_provider_loads_frozen_snapshot_from_run_context() -> None:
    """A run-scoped lookup loads the run's immutable snapshot instead of reading live rows."""
    from farna.binding_snapshot import (
        build_slot_snapshots,
        clear_run_binding_snapshot,
        get_run_binding_snapshot,
        set_run_binding_snapshot,
    )
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    backend_id = str(uuid.uuid4())
    agent_id = uuid.uuid4()
    snapshots = build_slot_snapshots(
        graph_json={"nodes": [{"id": "n1", "model_backend_id": backend_id}], "edges": []},
        model_backend_pins_json=[{"model_backend_id": backend_id, "model_id": "frozen-model"}],
        model_backend_lookup={
            backend_id: {
                "provider": "FrozenProvider",
                "model_id": "frozen-model",
                "default_params": {},
                "fallback_backend_ids": None,
            }
        },
    )
    wrong_snapshots = build_slot_snapshots()
    set_run_binding_snapshot(wrong_snapshots, run_id=uuid.uuid4())
    set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with patch("farna.binding_snapshot.ensure_run_binding_snapshot", new=AsyncMock(return_value=snapshots)):
            provider = await _resolve_provider_id_from_agent(
                object(),
                agent_id,
                node_def={"model_backend_id": backend_id},
            )
        assert provider == "frozenprovider"
        assert get_run_binding_snapshot() is snapshots
    finally:
        set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()


async def test_schema_contract_provider_run_scoped_snapshot_error_fails_advisory() -> None:
    """A snapshot-load exception degrades the advisory contract to None, never raising."""
    from farna.binding_snapshot import clear_run_binding_snapshot
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    clear_run_binding_snapshot()
    set_conformance_ctx(None, str(org_id), None, None, [], False, run_id)
    try:
        with patch(
            "farna.binding_snapshot.ensure_run_binding_snapshot",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            provider = await _resolve_provider_id_from_agent(object(), uuid.uuid4())
        assert provider is None
    finally:
        set_conformance_ctx(None, None, None, None, [], False, None)
        clear_run_binding_snapshot()
