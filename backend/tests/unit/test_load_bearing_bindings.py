from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import farna.adapters.agent_runtime as agent_runtime_module
import farna.adapters.model_endpoint as model_endpoint_module
from farna.adapters.agent_runtime import (
    ARTIFACT_PATH,
    MAX_TASK_CHARS,
    AgentRuntimeError,
    LocalProcessAgentRuntimeAdapter,
    session_id_for,
)
from farna.adapters.model_endpoint import (
    DEFAULT_MODEL,
    MAX_INPUT_CHARS,
    MAX_PROMPT_CHARS,
    HttpModelEndpointAdapter,
    ModelEndpointError,
)
from farna.ci_cell_matrix.local_model_gateway import DEFAULT_MODEL as TARGET_DEFAULT_MODEL
from farna.ci_cell_matrix.local_model_gateway import (
    MAX_BODY_BYTES,
    MAX_DELAY_MS,
    LocalModelEndpointTarget,
    _chat_prompt,
    _GatewayHandler,
)
from farna.ci_cell_matrix.local_model_gateway import MAX_INPUT_CHARS as TARGET_MAX_INPUT_CHARS
from farna.ci_cell_matrix.local_model_gateway import MAX_PROMPT_CHARS as TARGET_MAX_PROMPT_CHARS
from farna.composition_root import build_agent_runtime_adapter, build_model_endpoint_adapter

pytestmark = pytest.mark.transport_allow_live_http


def test_runtime_adapter_manifest_probe_and_capability_manifest() -> None:
    adapter = build_agent_runtime_adapter()
    manifest = adapter.manifest()
    probe = adapter.probe()
    assert manifest.port.value == "agent_runtime"
    assert manifest.adapter.identifier == adapter.adapter_identity
    assert adapter.adapter_identity == "local-process-runtime"
    assert probe.succeeded is True
    assert probe.observed_capabilities == manifest.supported_capabilities
    assert set(manifest.supported_capabilities) == {
        "artifact.read",
        "log.tail",
        "session.cancel",
        "session.create",
        "session.execute",
        "session.stream",
        "session.teardown",
        "tool.call",
        "usage.report",
    }


def test_runtime_adapter_executes_real_subprocess_and_operations() -> None:
    adapter = LocalProcessAgentRuntimeAdapter()
    created = adapter.create_session("unit-session")
    session_id = str(created["session_id"])
    assert session_id == session_id_for("unit-session")
    assert created["state"] == "created"
    assert adapter.create_session("unit-session")["state"] == "created"
    assert not adapter.stream(session_id)["chunks"]

    executed = adapter.execute(session_id, "unit-task")
    assert executed == {"session_id": session_id, "exit": 0, "output": "unit-task"}
    assert adapter.stream(session_id)["chunks"] == [{"seq": 0, "stream": "stdout", "data": "unit-task"}]
    artifact = adapter.artifact_read(session_id, ARTIFACT_PATH)
    assert artifact == {"session_id": session_id, "path": "output.txt", "content": "unit-task"}
    assert adapter.log_tail(session_id)["tail"] == "unit-task"
    assert adapter.log_tail(session_id, max_bytes=2)["tail"] == "sk"
    assert not adapter.log_tail(session_id, max_bytes=0)["tail"]
    assert adapter.usage_report(session_id) == {"session_id": session_id, "calls": 1, "tokens": 0}
    assert adapter.tool_call(session_id, "echo", {"value": 1}) == {"session_id": session_id, "tool": "echo", "result": {"echo": {"value": 1}}}
    assert adapter.cancel(session_id)["state"] == "cancelled"
    assert adapter.teardown(session_id)["state"] == "torn_down"
    assert adapter.teardown(session_id)["state"] == "torn_down"
    assert adapter.teardown("missing-session")["state"] == "torn_down"
    assert adapter.create_session("unit-session")["state"] == "created"
    assert adapter.exercise_capabilities() == adapter.manifest().supported_capabilities
    fixture = adapter.replay_wire_fixture()
    assert fixture.request["operation"] == "session.execute"
    assert fixture.response["output"] == "fixture-task"


def test_runtime_adapter_rejects_invalid_inputs_and_closed_sessions() -> None:
    adapter = LocalProcessAgentRuntimeAdapter()
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.create_session(" ")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.session_not_found"):
        adapter.execute("missing", "task")
    session_id = str(adapter.create_session("invalid-inputs")["session_id"])
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, " ")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.task_too_long"):
        adapter.execute(session_id, "x" * (MAX_TASK_CHARS + 1))
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds=0)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds=float("nan"))
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds=float("inf"))
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds="5")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds=True)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "task", timeout_seconds=10**400)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.timeout"):
        adapter.execute(session_id, "timeout-task", timeout_seconds=0.000001)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.execute(session_id, "nul\x00task")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.tool_call(session_id, " ", {})
    with pytest.raises(AgentRuntimeError, match=r"runtime\.tool_denied"):
        adapter.tool_call(session_id, "forbidden", {})
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.tool_call(session_id, "echo", "not-a-mapping")
    adapter.execute(session_id, "real-task")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.artifact_not_found"):
        adapter.artifact_read(session_id, "missing.txt")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.artifact_read(session_id, "/etc/passwd")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.invalid_input"):
        adapter.artifact_read(session_id, "../outside.txt")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.artifact_not_found"):
        adapter.artifact_read(session_id, " ")
    adapter.teardown(session_id)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.session_closed"):
        adapter.execute(session_id, "task")


def test_runtime_adapter_maps_subprocess_timeout_and_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LocalProcessAgentRuntimeAdapter()
    session_id = str(adapter.create_session("timeout-session")["session_id"])

    def _timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    monkeypatch.setattr(subprocess, "run", _timeout)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.timeout"):
        adapter.execute(session_id, "task")

    def _os_error(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("cannot spawn")

    monkeypatch.setattr(subprocess, "run", _os_error)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.unavailable"):
        adapter.execute(session_id, "task")


def test_runtime_adapter_probe_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LocalProcessAgentRuntimeAdapter()

    def _fail() -> frozenset[str]:
        raise AgentRuntimeError("runtime.unavailable", "probe failed")

    monkeypatch.setattr(adapter, "exercise_capabilities", _fail)
    probe = adapter.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities
    assert "runtime.unavailable" in probe.detail


def test_runtime_adapter_child_environment_is_allowlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, str]] = []
    real_run = subprocess.run

    def _recording_run(argv: list[str], **kwargs: Any) -> object:
        env = kwargs.get("env")
        captured.append(dict(env) if isinstance(env, dict) else {})
        return real_run(argv, **kwargs)

    monkeypatch.setenv("FARNA_SECRET_SENTINEL", "secret")
    monkeypatch.setattr(agent_runtime_module.subprocess, "run", _recording_run)
    adapter = LocalProcessAgentRuntimeAdapter()
    session_id = str(adapter.create_session("env-allowlist")["session_id"])
    try:
        executed = adapter.execute(session_id, "env-task")
    finally:
        adapter.teardown(session_id)
    assert executed["output"] == "env-task"
    assert "FARNA_SECRET_SENTINEL" not in captured[0]
    assert set(captured[0]) <= set(agent_runtime_module._ENV_ALLOWLIST)


def test_composition_root_runtime_builder_reports_missing_executable() -> None:
    adapter = build_agent_runtime_adapter(executable="farna-missing-runtime-interpreter")
    session_id = str(adapter.create_session("missing-executable")["session_id"])
    with pytest.raises(AgentRuntimeError, match=r"runtime\.unavailable"):
        adapter.execute(session_id, "task")
    adapter.teardown(session_id)


def test_adapters_derive_exercised_capabilities_from_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_adapter = LocalProcessAgentRuntimeAdapter()
    runtime_claimed = frozenset({"session.create", "unobserved.runtime"})
    monkeypatch.setattr(runtime_adapter, "manifest", lambda: SimpleNamespace(supported_capabilities=runtime_claimed))
    observed_runtime = runtime_adapter.exercise_capabilities()
    assert observed_runtime == frozenset(
        {
            "artifact.read",
            "log.tail",
            "session.cancel",
            "session.create",
            "session.execute",
            "session.stream",
            "session.teardown",
            "tool.call",
            "usage.report",
        }
    )
    with LocalModelEndpointTarget() as target:
        gateway_adapter = build_model_endpoint_adapter(target.base_url)
        gateway_claimed = frozenset({"health.probe", "unobserved.gateway"})
        monkeypatch.setattr(gateway_adapter, "manifest", lambda: SimpleNamespace(supported_capabilities=gateway_claimed))
        observed_gateway = gateway_adapter.exercise_capabilities()
    assert observed_gateway == frozenset(
        {
            "completion.invoke",
            "completion.stream",
            "completion.structured",
            "embeddings.create",
            "health.probe",
            "model.list",
            "usage.report",
        }
    )


def test_gateway_adapter_real_http_operations() -> None:
    with LocalModelEndpointTarget() as target:
        adapter = build_model_endpoint_adapter(target.base_url)
        manifest = adapter.manifest()
        assert manifest.port.value == "model_endpoint"
        assert manifest.adapter.identifier == adapter.adapter_identity
        assert adapter.adapter_identity == "loopback-http-model-endpoint"
        probe = adapter.probe()
        assert probe.succeeded is True
        assert probe.observed_capabilities == manifest.supported_capabilities
        assert adapter.exercise_capabilities() == manifest.supported_capabilities

        completion = adapter.complete("hello")
        expected_content = f"local-completion:{hashlib.sha256(f'{DEFAULT_MODEL}:hello'.encode()).hexdigest()[:16]}"
        assert completion == {
            "model": DEFAULT_MODEL,
            "content": expected_content,
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }
        assert adapter.stream("hello") == {"model": DEFAULT_MODEL, "content": expected_content}
        assert adapter.structured("hello") == {"structured": {"echo": "hello"}}
        embeddings = adapter.embeddings("hello world")
        assert embeddings == {
            "model": DEFAULT_MODEL,
            "embedding": [11.0, 1.0],
            "usage": {"prompt_tokens": 2, "total_tokens": 2},
        }
        assert adapter.health() == {"status": "ok", "model": DEFAULT_MODEL}
        assert adapter.models() == {"models": [DEFAULT_MODEL]}
        usage = adapter.usage()
        assert usage["calls"] > 0
        assert usage["tokens"] > 0
        fixture = adapter.replay_wire_fixture()
        assert fixture.request["path"] == "/v1/chat/completions"
        assert fixture.response["status"] == 200

        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_input"):
            adapter.complete(" ")
        with pytest.raises(ModelEndpointError, match=r"gateway\.prompt_too_long"):
            adapter.complete("x" * (MAX_PROMPT_CHARS + 1))
        with pytest.raises(ModelEndpointError, match=r"gateway\.policy_denied"):
            adapter.complete("hello", model="forbidden-model")
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_input"):
            adapter.embeddings(" ")
        with pytest.raises(ModelEndpointError, match=r"gateway\.input_too_long"):
            adapter.embeddings("x" * (MAX_INPUT_CHARS + 1))
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
            adapter.complete("hello", timeout_seconds=0)
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
            adapter.health(timeout_seconds=0)
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
            adapter.stream("hello", timeout_seconds=0)
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
            build_model_endpoint_adapter(target.base_url, timeout_seconds=0)


def test_gateway_adapter_completion_cache_returns_independent_usage_copies() -> None:
    with LocalModelEndpointTarget() as target:
        adapter = build_model_endpoint_adapter(target.base_url)
        first = adapter.complete("cache prompt")
        first["usage"]["prompt_tokens"] = 999
        second = adapter.complete("cache prompt")
        second["content"] = "mutated"
        third = adapter.complete("cache prompt")
        calls = int(target.usage_snapshot()["calls"])
    assert calls == 1
    assert third["usage"]["prompt_tokens"] == 2
    assert third["content"].startswith("local-completion:")


def test_gateway_adapter_completion_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")
    prompts: list[str] = []

    def _request(_method: str, _path: str, **kwargs: Any) -> Any:
        json_body = kwargs.get("json_body")
        prompt = str(json_body["messages"][0]["content"]) if isinstance(json_body, dict) else ""
        prompts.append(prompt)
        return {
            "model": "m",
            "choices": [{"message": {"content": f"reply:{prompt}"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    monkeypatch.setattr(adapter, "_request", _request)
    max_entries = model_endpoint_module._COMPLETION_CACHE_MAX_ENTRIES
    for index in range(max_entries):
        adapter.complete(f"prompt-{index}")
    assert len(prompts) == max_entries
    adapter.complete("prompt-0")
    assert len(prompts) == max_entries
    adapter.complete(f"prompt-{max_entries}")
    assert len(prompts) == max_entries + 1
    assert len(adapter._completion_cache) == max_entries
    adapter.complete("prompt-0")
    assert len(prompts) == max_entries + 1
    adapter.complete("prompt-1")
    assert len(prompts) == max_entries + 2
    assert len(adapter._completion_cache) == max_entries


def test_gateway_adapter_rejects_invalid_endpoint_urls() -> None:
    for base_url in ("ftp://example.test", "http://user:pass@example.test", "http://", "http://[::1"):
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_endpoint"):
            HttpModelEndpointAdapter(base_url)
    for timeout in (float("nan"), float("inf"), float("-inf"), 10**400, True):
        with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
            HttpModelEndpointAdapter("http://example.test", timeout_seconds=timeout)
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
        HttpModelEndpointAdapter("http://example.test", timeout_seconds="5")
    assert HttpModelEndpointAdapter("http://example.test/", headers={"X-Test": "1"}).adapter_identity == "loopback-http-model-endpoint"


def test_gateway_adapter_timeout_and_unavailable_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    slow = LocalModelEndpointTarget(response_delay_ms=100)
    try:
        adapter = build_model_endpoint_adapter(slow.base_url, timeout_seconds=0.01)
        with pytest.raises(ModelEndpointError, match=r"gateway\.timeout"):
            adapter.complete("slow")
    finally:
        slow.close()
    adapter = build_model_endpoint_adapter("http://example.test", timeout_seconds=1)

    def _unavailable(_timeout_seconds: float | None) -> httpx.AsyncClient:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(adapter, "_client", _unavailable)
    with pytest.raises(ModelEndpointError, match=r"gateway\.unavailable"):
        adapter.health()
    probe = adapter.probe()
    assert probe.succeeded is False
    assert not probe.observed_capabilities


def test_gateway_adapter_request_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")

    def _handler_raising(exc: Exception):
        def _handler(_request: httpx.Request) -> httpx.Response:
            raise exc

        return _handler

    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_handler_raising(httpx.ReadTimeout("slow")))))
    with pytest.raises(ModelEndpointError, match=r"gateway\.timeout"):
        adapter.health()
    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_handler_raising(httpx.ConnectError("down")))))
    with pytest.raises(ModelEndpointError, match=r"gateway\.unavailable"):
        adapter.health()

    def _error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"code": "gateway.policy_denied"}}, request=_request)

    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_error_handler)))
    with pytest.raises(ModelEndpointError, match=r"gateway\.policy_denied"):
        adapter.health()

    def _plain_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="bad", request=_request)

    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_plain_error)))
    with pytest.raises(ModelEndpointError, match=r"gateway\.http_error"):
        adapter.health()

    def _bad_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json", request=_request)

    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_bad_json)))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.health()


def test_gateway_adapter_invalid_response_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")

    def _request_returning(payload: Any):
        def _request(*_args: Any, **_kwargs: Any) -> Any:
            return payload

        return _request

    monkeypatch.setattr(adapter, "_request", _request_returning([]))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": []}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": 1}, "model": "m"}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": "x"}}], "model": "m", "usage": {"prompt_tokens": "not-number"}}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": "x"}}], "model": "m"}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")

    monkeypatch.setattr(adapter, "_request", _request_returning([]))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.structured("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": []}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.structured("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": "not-json"}}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.structured("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": 1}}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.structured("prompt")
    monkeypatch.setattr(adapter, "_request", _request_returning({"choices": [{"message": {"content": "[1, 2]"}}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.structured("prompt")

    monkeypatch.setattr(adapter, "_request", _request_returning([]))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")
    monkeypatch.setattr(adapter, "_request", _request_returning({"model": "m", "data": []}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")
    monkeypatch.setattr(adapter, "_request", _request_returning({"model": "m", "data": [{"embedding": "bad"}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")
    monkeypatch.setattr(adapter, "_request", _request_returning({"model": "m", "data": [{"embedding": [1.0]}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")
    monkeypatch.setattr(adapter, "_request", _request_returning({"model": "m", "data": [{"embedding": []}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")
    monkeypatch.setattr(adapter, "_request", _request_returning({"model": "m", "data": [{"embedding": [float("nan")]}]}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.embeddings("text")

    monkeypatch.setattr(adapter, "_request", _request_returning([]))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.health()
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.models()
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.usage()
    monkeypatch.setattr(adapter, "_request", _request_returning({"models": "not-a-list"}))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.models()


def test_gateway_adapter_stream_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")

    def _stream_client(handler):
        return lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(handler))

    def _bad_event(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: not-json\n\n", request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_bad_event))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.stream("prompt")

    def _bad_choices(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'data: {"choices": []}\n\n', request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_bad_choices))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.stream("prompt")

    def _error_status(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": "gateway.invalid_input"}}, request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_error_status))
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_input"):
        adapter.stream("prompt")

    def _error_text(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="bad", request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_error_text))
    with pytest.raises(ModelEndpointError, match=r"gateway\.http_error"):
        adapter.stream("prompt")

    def _timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(adapter, "_client", _stream_client(_timeout))
    with pytest.raises(ModelEndpointError, match=r"gateway\.timeout"):
        adapter.stream("prompt")

    def _no_event(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []}, request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_no_event))
    with pytest.raises(ModelEndpointError, match="carried no data events"):
        adapter.stream("prompt")

    def _compact_sse(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'data:{"choices":[{"delta":{"content":"hi"}}]}\n\ndata:[DONE]\n\n', request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_compact_sse))
    assert adapter.stream("prompt") == {"model": DEFAULT_MODEL, "content": "hi"}

    def _no_content(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{}}]}\n\n', request=_request)

    monkeypatch.setattr(adapter, "_client", _stream_client(_no_content))
    assert adapter.stream("prompt") == {"model": DEFAULT_MODEL, "content": ""}


def test_composition_root_gateway_builder_variants() -> None:
    with LocalModelEndpointTarget() as target:
        default_adapter = build_model_endpoint_adapter(target.base_url)
        timed_adapter = build_model_endpoint_adapter(target.base_url, timeout_seconds=2.0, headers={"X-Test": "1"})
        assert default_adapter.manifest() == timed_adapter.manifest()
        assert timed_adapter.health()["status"] == "ok"


def _fake_handler(target: LocalModelEndpointTarget, *, path: str = "/", headers: dict[str, str] | None = None, body: bytes = b"") -> tuple[Any, list[tuple[Any, ...]]]:
    handler = object.__new__(_GatewayHandler)
    handler.path = path
    handler.headers = dict(headers or {})
    handler.rfile = io.BytesIO(body)
    handler.server = SimpleNamespace(target=target)
    sent: list[tuple[Any, ...]] = []
    handler._send_json = lambda status, payload: sent.append(("json", status, payload))
    handler._send_event_stream = lambda payload: sent.append(("stream", payload))
    return handler, sent


def test_local_model_gateway_handler_routes_and_bodies() -> None:
    with LocalModelEndpointTarget() as target:
        handler, sent = _fake_handler(target, path="/health")
        _GatewayHandler.do_GET(handler)
        assert sent == [("json", 200, {"status": "ok", "model": TARGET_DEFAULT_MODEL})]
        handler, sent = _fake_handler(target, path="/v1/models")
        _GatewayHandler.do_GET(handler)
        assert sent == [("json", 200, {"models": [TARGET_DEFAULT_MODEL]})]
        handler, sent = _fake_handler(target, path="/v1/usage")
        _GatewayHandler.do_GET(handler)
        assert sent[0][1] == 200
        assert sent[0][2]["model"] == TARGET_DEFAULT_MODEL
        handler, sent = _fake_handler(target, path="/missing")
        _GatewayHandler.do_GET(handler)
        assert sent == [("json", 404, {"error": {"code": "gateway.not_found"}})]

        completion = {"model": TARGET_DEFAULT_MODEL, "messages": [{"role": "user", "content": "hello"}]}
        handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={"Content-Length": str(len(json.dumps(completion)))}, body=json.dumps(completion).encode())
        _GatewayHandler.do_POST(handler)
        assert sent[0][0] == "json"
        assert sent[0][1] == 200
        expected_target_content = f"local-completion:{hashlib.sha256(f'{TARGET_DEFAULT_MODEL}:hello'.encode()).hexdigest()[:16]}"
        assert sent[0][2]["choices"][0]["message"]["content"] == expected_target_content
        assert sent[0][2]["usage"] == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
        usage_after = target.usage_snapshot()
        assert usage_after["calls"] == 1
        assert usage_after["tokens"] == 3

        stream_body = {**completion, "stream": True}
        handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={"Content-Length": str(len(json.dumps(stream_body)))}, body=json.dumps(stream_body).encode())
        _GatewayHandler.do_POST(handler)
        assert sent[0][0] == "stream"
        assert sent[0][1]["choices"][0]["message"]["content"] == expected_target_content

        structured_body = {**completion, "response_format": {"type": "json_object"}}
        handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={"Content-Length": str(len(json.dumps(structured_body)))}, body=json.dumps(structured_body).encode())
        _GatewayHandler.do_POST(handler)
        assert sent[0][2]["choices"][0]["message"]["content"] == '{"echo":"hello"}'

        forbidden_body = {**completion, "model": "forbidden-model"}
        handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={"Content-Length": str(len(json.dumps(forbidden_body)))}, body=json.dumps(forbidden_body).encode())
        _GatewayHandler.do_POST(handler)
        assert sent == [("json", 403, {"error": {"code": "gateway.policy_denied"}})]

        for body_obj, expected_code in (({"messages": [{"content": " "}]}, "gateway.invalid_input"), ({"prompt": "x" * (TARGET_MAX_PROMPT_CHARS + 1)}, "gateway.prompt_too_long")):
            handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={"Content-Length": str(len(json.dumps(body_obj)))}, body=json.dumps(body_obj).encode())
            _GatewayHandler.do_POST(handler)
            assert sent[0][1] == 400
            assert sent[0][2]["error"]["code"] == expected_code

        embeddings = {"model": TARGET_DEFAULT_MODEL, "input": "hello"}
        handler, sent = _fake_handler(target, path="/v1/embeddings", headers={"Content-Length": str(len(json.dumps(embeddings)))}, body=json.dumps(embeddings).encode())
        _GatewayHandler.do_POST(handler)
        assert sent[0][1] == 200
        assert sent[0][2]["data"][0]["embedding"] == [5.0, 1.0]
        for body_obj, expected_code in (({"input": " "}, "gateway.invalid_input"), ({"input": "x" * (TARGET_MAX_INPUT_CHARS + 1)}, "gateway.input_too_long")):
            handler, sent = _fake_handler(target, path="/v1/embeddings", headers={"Content-Length": str(len(json.dumps(body_obj)))}, body=json.dumps(body_obj).encode())
            _GatewayHandler.do_POST(handler)
            assert sent[0][1] == 400
            assert sent[0][2]["error"]["code"] == expected_code

        forbidden_embeddings = {"model": "forbidden-model", "input": "hello"}
        handler, sent = _fake_handler(target, path="/v1/embeddings", headers={"Content-Length": str(len(json.dumps(forbidden_embeddings)))}, body=json.dumps(forbidden_embeddings).encode())
        _GatewayHandler.do_POST(handler)
        assert sent == [("json", 403, {"error": {"code": "gateway.policy_denied"}})]

        handler, sent = _fake_handler(target, path="/unknown", headers={"Content-Length": "2"}, body=b"{}")
        _GatewayHandler.do_POST(handler)
        assert sent == [("json", 404, {"error": {"code": "gateway.not_found"}})]


def test_local_model_gateway_handler_body_errors_prompt_fallbacks_and_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    with LocalModelEndpointTarget() as target:
        cases = (
            ({"Content-Length": "abc"}, b"", 400, "gateway.invalid_input"),
            ({"Content-Length": str(MAX_BODY_BYTES + 1)}, b"", 413, "gateway.payload_too_large"),
            ({"Content-Length": "-1"}, b"", 413, "gateway.payload_too_large"),
            ({"Content-Length": "5"}, b"ab", 400, "gateway.invalid_input"),
            ({"Content-Length": "9"}, b"not-json!", 400, "gateway.invalid_input"),
            ({"Content-Length": "2"}, b"[]", 400, "gateway.invalid_input"),
        )
        for headers, body, status, code in cases:
            handler, sent = _fake_handler(target, path="/v1/chat/completions", headers=headers, body=body)
            _GatewayHandler.do_POST(handler)
            assert sent == [("json", status, {"error": {"code": code}})]

        handler, sent = _fake_handler(target, path="/v1/chat/completions", headers={}, body=b"")
        _GatewayHandler.do_POST(handler)
        assert sent[0][1] == 400
        assert sent[0][2]["error"]["code"] == "gateway.invalid_input"

        assert not _chat_prompt({})
        assert _chat_prompt({"messages": [{"content": 1}], "prompt": "fallback"}) == "fallback"
        assert _chat_prompt({"messages": [1], "prompt": "fallback"}) == "fallback"
        assert _chat_prompt({"messages": "not-list", "prompt": "fallback"}) == "fallback"
        assert not _chat_prompt({"prompt": 1})

        sleeps: list[float] = []
        monkeypatch.setattr("farna.ci_cell_matrix.local_model_gateway.time.sleep", sleeps.append)
        handler, _sent = _fake_handler(target, path="/?delay_ms=abc")
        _GatewayHandler._maybe_delay(handler)
        handler, _sent = _fake_handler(target, path="/?delay_ms=5")
        _GatewayHandler._maybe_delay(handler)
        handler, _sent = _fake_handler(target, path=f"/?delay_ms={MAX_DELAY_MS + 1000}")
        _GatewayHandler._maybe_delay(handler)
        assert sleeps == [0.005, MAX_DELAY_MS / 1000.0]


def test_local_model_gateway_handler_writes_and_drop_logging() -> None:
    class _BrokenPipe:
        def write(self, _data: bytes) -> None:
            raise BrokenPipeError

    handler = object.__new__(_GatewayHandler)
    handler.wfile = io.BytesIO()
    handler.statuses = []
    handler.headers_sent = []
    handler.send_response = handler.statuses.append
    handler.send_header = lambda name, value: handler.headers_sent.append((name, value))
    handler.end_headers = lambda: None
    handler.wfile.write(b"")
    handler.send_response(200)
    handler.statuses.clear()
    handler.headers_sent.clear()
    handler.wfile = io.BytesIO()
    _GatewayHandler._send_json(handler, 200, {"ok": True})
    assert handler.statuses == [200]
    assert ("X-Content-Type-Options", "nosniff") in handler.headers_sent
    assert handler.wfile.getvalue() == b'{"ok":true}'
    handler.statuses.clear()
    handler.headers_sent.clear()
    handler.wfile = io.BytesIO()
    _GatewayHandler._send_event_stream(handler, {"choices": [{"message": {"content": "chunk"}}]})
    assert handler.statuses == [200]
    assert ("X-Content-Type-Options", "nosniff") in handler.headers_sent
    assert b"data: " in handler.wfile.getvalue()

    handler.statuses.clear()
    handler.wfile = _BrokenPipe()
    _GatewayHandler._send_json(handler, 200, {"ok": True})
    _GatewayHandler._send_event_stream(handler, {"choices": [{"message": {"content": "chunk"}}]})
    assert handler.statuses == [200, 200]


def test_local_model_gateway_target_close_is_idempotent() -> None:
    target = LocalModelEndpointTarget()
    assert target.base_url.startswith("http://127.0.0.1:")
    target.close()
    target.close()
    assert target.usage_snapshot() == {"model": TARGET_DEFAULT_MODEL, "calls": 0, "tokens": 0}


def test_model_endpoint_error_payload_variants() -> None:
    assert model_endpoint_module._error_code_from_payload(None) == "gateway.http_error"
    assert model_endpoint_module._error_code_from_payload({"error": "not-a-mapping"}) == "gateway.http_error"
    assert model_endpoint_module._error_code_from_payload({"error": {"code": 1}}) == "gateway.http_error"
    assert model_endpoint_module._error_code_from_payload({"error": {"code": "gateway.policy_denied"}}) == "gateway.policy_denied"


def test_gateway_adapter_rejects_non_finite_usage_and_done_only_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")

    def _nan_usage(*_args: Any, **_kwargs: Any) -> Any:
        return {"choices": [{"message": {"content": "x"}}], "model": "m", "usage": {"prompt_tokens": float("nan")}}

    monkeypatch.setattr(adapter, "_request", _nan_usage)
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt")
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_timeout"):
        adapter.complete("prompt", timeout_seconds=float("nan"))

    def _huge_int_usage(*_args: Any, **_kwargs: Any) -> Any:
        return {"choices": [{"message": {"content": "x"}}], "model": "m", "usage": {"prompt_tokens": 10**400}}

    monkeypatch.setattr(adapter, "_request", _huge_int_usage)
    assert adapter.complete("prompt")["usage"] == {"prompt_tokens": 10**400}
    adapter._completion_cache.clear()
    monkeypatch.setattr(adapter, "_request", lambda *_a, **_k: {"choices": [{"message": {"content": "x"}}], "model": "m", "usage": {"prompt_tokens": float("inf")}})
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_response"):
        adapter.complete("prompt2")

    def _done_only(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: [DONE]\n\n", request=_request)

    monkeypatch.setattr(adapter, "_client", lambda timeout_seconds=None: httpx.AsyncClient(base_url="http://example.test", transport=httpx.MockTransport(_done_only)))
    with pytest.raises(ModelEndpointError, match="carried no data events"):
        adapter.stream("prompt")


def test_gateway_adapter_maps_refused_endpoint_and_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_model_endpoint_adapter("http://example.test")

    def _refuse(_timeout_seconds: float | None) -> httpx.AsyncClient:
        raise ValueError("blocked endpoint")

    monkeypatch.setattr(adapter, "_client", _refuse)
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_endpoint"):
        adapter.health()
    with pytest.raises(ModelEndpointError, match=r"gateway\.invalid_endpoint"):
        adapter.stream("prompt")

    def _drop(_timeout_seconds: float | None) -> httpx.AsyncClient:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(adapter, "_client", _drop)
    with pytest.raises(ModelEndpointError, match=r"gateway\.unavailable"):
        adapter.stream("prompt")


def test_runtime_adapter_maps_filesystem_failures(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    adapter = LocalProcessAgentRuntimeAdapter()
    session_id = str(adapter.create_session("workspace-failure")["session_id"])

    def _mkdtemp_failure(*_args: Any, **_kwargs: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(agent_runtime_module.tempfile, "mkdtemp", _mkdtemp_failure)
    with pytest.raises(AgentRuntimeError, match="could not create a runtime workspace"):
        adapter.execute(session_id, "task")
    assert adapter._sessions[session_id].state == "failed"
    monkeypatch.undo()

    write_adapter = LocalProcessAgentRuntimeAdapter()
    write_session = str(write_adapter.create_session("write-failure")["session_id"])

    def _write_failure(*_args: Any, **_kwargs: Any) -> int:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "write_text", _write_failure)
    with pytest.raises(AgentRuntimeError, match="could not write the runtime artifact"):
        write_adapter.execute(write_session, "task")
    assert write_adapter._sessions[write_session].state == "failed"
    monkeypatch.undo()

    read_adapter = LocalProcessAgentRuntimeAdapter()
    read_session = str(read_adapter.create_session("read-failure")["session_id"])
    read_adapter.execute(read_session, "task")

    def _read_failure(*_args: Any, **_kwargs: Any) -> str:
        raise OSError("gone")

    monkeypatch.setattr(Path, "read_text", _read_failure)
    with pytest.raises(AgentRuntimeError, match="could not read artifact"):
        read_adapter.artifact_read(read_session, ARTIFACT_PATH)
    monkeypatch.undo()

    resolve_adapter = LocalProcessAgentRuntimeAdapter()
    resolve_session = str(resolve_adapter.create_session("resolve-failure")["session_id"])
    resolve_adapter.execute(resolve_session, "task")

    def _resolve_failure(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("escaped")

    monkeypatch.setattr(Path, "resolve", _resolve_failure)
    with pytest.raises(AgentRuntimeError, match="leaves the workspace"):
        resolve_adapter.artifact_read(resolve_session, ARTIFACT_PATH)
    monkeypatch.undo()

    cleanup_adapter = LocalProcessAgentRuntimeAdapter()
    cleanup_session = str(cleanup_adapter.create_session("cleanup-failure")["session_id"])
    cleanup_adapter.execute(cleanup_session, "task")
    workspace = cleanup_adapter._sessions[cleanup_session].workspace

    def _rmtree_failure(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("locked")

    monkeypatch.setattr(shutil, "rmtree", _rmtree_failure)
    with caplog.at_level(logging.WARNING):
        assert cleanup_adapter.teardown(cleanup_session)["state"] == "torn_down"
    assert any("workspace cleanup failed" in record.message for record in caplog.records)
    monkeypatch.undo()
    if workspace is not None:
        shutil.rmtree(workspace, ignore_errors=True)


def test_runtime_adapter_clears_stale_artifact_and_reports_unlink_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LocalProcessAgentRuntimeAdapter()
    session_id = str(adapter.create_session("stale-artifact")["session_id"])
    adapter.execute(session_id, "first-output")

    def _timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    monkeypatch.setattr(subprocess, "run", _timeout)
    with pytest.raises(AgentRuntimeError, match=r"runtime\.timeout"):
        adapter.execute(session_id, "second-output")
    with pytest.raises(AgentRuntimeError, match=r"runtime\.artifact_not_found"):
        adapter.artifact_read(session_id, ARTIFACT_PATH)
    monkeypatch.undo()

    unlink_adapter = LocalProcessAgentRuntimeAdapter()
    unlink_session = str(unlink_adapter.create_session("unlink-failure")["session_id"])

    def _unlink_failure(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("denied")

    monkeypatch.setattr(Path, "unlink", _unlink_failure)
    with pytest.raises(AgentRuntimeError, match="could not clear the runtime artifact"):
        unlink_adapter.execute(unlink_session, "task")
    assert unlink_adapter._sessions[unlink_session].state == "failed"
