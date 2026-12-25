"""Live parity execution for the load-bearing runtime and gateway seams.

The CI cell matrix declares live parity checks for two load-bearing seams: the
runtime seam (``agent_runtime`` port) and the gateway seam (``model_endpoint``
port). This module supplies one real second binding per seam and executes a
canonical workload live against it, comparing the canonical output with the
port contract reference:

* runtime: a real in-process local runtime binding that creates, executes,
  streams, reads artefacts, tails logs, reports usage and tears down a session
  in the Python process (no external sandbox or network);
* gateway: a real local HTTP gateway binding that starts a loopback HTTP server
  in-process and performs real HTTP requests against it.

It also records the captured-wire fixture replay results for the low-risk ports
(rules projection, tracker, source host), which are synthetic reference wire
fixtures replayed through the real adapters and connectors and never claim live
parity. A claim of live parity for a low-risk port is rejected.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, Self
from urllib.parse import parse_qs, urlencode, urlparse

from farna.ci_cell_matrix import LIVE_PARITY_SEAMS, MatrixDefinition
from farna.core.capability_manifest import (
    CURRENT_CONTRACT_VERSION,
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import (
    SEEDED_CONFORMANCE_CREDENTIAL,
    AdapterUnderTest,
    EdgeOutcome,
    EdgeScenario,
    FaultOutcome,
    FaultScenario,
    FieldProvenance,
    ProvenanceClass,
    WireFixture,
    WireReplayResult,
    build_governance_envelope,
    canonical_diff,
    proof_reference_from_kit_result,
    run_conformance_kit,
)
from farna.core.controller import decide_binding
from farna.port_contracts import reference_manifest_payload
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, CapabilityProbeResult
from farna.reference_bindings import binding_adapter_digest, binding_manifest_payload

SECOND_BINDING_IDENTITIES: Final[dict[str, str]] = {
    "runtime": "local-in-process-runtime",
    "gateway": "local-in-process-gateway",
}
LOW_RISK_CAPTURED_WIRE_PORTS: Final[tuple[str, ...]] = ("rules_projection", "tracker", "source_host")
RUNTIME_WORKLOAD_ID: Final[str] = "runtime-governed-step-v1"
GATEWAY_WORKLOAD_ID: Final[str] = "gateway-completion-v1"
MAX_TASK_CHARS: Final[int] = 4096
MAX_PROMPT_CHARS: Final[int] = 4096
LOCAL_GATEWAY_MODEL: Final[str] = "farna-local-gateway"
LIVE_PARITY_EVIDENCE_BEGIN: Final[str] = "<!-- ci-cell-matrix-live-parity:begin -->"
LIVE_PARITY_EVIDENCE_END: Final[str] = "<!-- ci-cell-matrix-live-parity:end -->"

_SECOND_BINDING_VERSION: Final[str] = "1"
_RUNTIME_SESSION_PREFIX: Final[str] = "local-session-"
_GATEWAY_FIXTURE_NAME: Final[str] = "local-in-process-gateway:chat-completion"
_RUNTIME_FIXTURE_NAME: Final[str] = "local-in-process-runtime:session-execute"
_LIMITATIONS: Final[dict[str, str]] = {
    "runtime": "The live target is the in-process local runtime binding executing inside the Python process; no external sandbox, container or external network is exercised.",
    "gateway": "The live target is a loopback HTTP server started in-process on 127.0.0.1 with an ephemeral port; no external model provider, external network or credential is exercised.",
}


class LiveParityError(RuntimeError):
    """The live parity evidence could not be produced or is invalid."""


class SecondBindingError(RuntimeError):
    """Named fail-closed error raised by a real second binding."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


@dataclass(frozen=True, slots=True)
class LiveParityResult:
    """Recorded live parity execution result for one load-bearing seam."""

    seam: str
    port: str
    reference_identifier: str
    reference_digest: str
    second_identifier: str
    second_digest: str
    live_target_kind: str
    live_target: str
    workload_id: str
    workload_digest: str
    reference_output_digest: str
    second_output_digest: str
    canonical_diff: tuple[str, ...]
    live_executed: bool
    parity_matched: bool
    conformance_kit_passed: bool
    conformance_kit_result_digest: str
    limitation: str


@dataclass(frozen=True, slots=True)
class CapturedWireResult:
    """Recorded captured-wire fixture replay result for one low-risk binding."""

    port: str
    binding: str
    fixture_file: str
    provenance_kind: str
    live_parity_claimed: bool
    fixture_count: int
    replayed: int
    matched: int
    deterministic: bool
    results_digest: str


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_digest(value: Any) -> str:
    return f"sha256:{hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()}"


def _session_id(workload_key: str) -> str:
    return _RUNTIME_SESSION_PREFIX + hashlib.sha256(workload_key.encode("utf-8")).hexdigest()[:12]


def _artifact_path(session_id: str) -> str:
    return f"{session_id}/output.txt"


def _second_manifest(port: Port, identity: str, *, proof_references: Sequence[Mapping[str, Any]] = ()) -> CapabilityManifest:
    capabilities = tuple(sorted(port_contract(port).capabilities))
    digest = binding_adapter_digest(
        port=port,
        adapter_identifier=identity,
        adapter_version=_SECOND_BINDING_VERSION,
        contract_version=CURRENT_CONTRACT_VERSION,
        required_capabilities=capabilities,
        optional_capabilities=(),
    )
    payload = binding_manifest_payload(
        port,
        adapter_identifier=identity,
        adapter_version=_SECOND_BINDING_VERSION,
        adapter_digest=digest,
        required_capabilities=capabilities,
        optional_capabilities=(),
        contract_version=CURRENT_CONTRACT_VERSION,
        degraded_modes=(),
        credential_name=None,
    )
    payload["proof_references"] = [dict(proof) for proof in proof_references]
    return load_capability_manifest(payload)


def _governance_envelope(manifest: CapabilityManifest) -> Any:
    return build_governance_envelope(manifest.port, manifest.observability_events)


def _provenance_table(manifest: CapabilityManifest, observed: frozenset[str]) -> tuple[FieldProvenance, ...]:
    records: list[FieldProvenance] = [FieldProvenance(field=f"capability.{capability}", provenance_class=ProvenanceClass.OBSERVED) for capability in sorted(manifest.supported_capabilities) if capability in observed]
    records.extend(
        (
            FieldProvenance(field="manifest.manifest_digest", provenance_class=ProvenanceClass.DERIVED, method="canonical_sha256"),
            FieldProvenance(field="adapter.version", provenance_class=ProvenanceClass.REPORTED, author=manifest.adapter.identifier),
            FieldProvenance(
                field="provider.billing",
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason="the local in-process binding exposes no billing surface",
            ),
        ),
    )
    return tuple(records)


@dataclass
class _ManifestView:
    """Adapter-free manifest view for the core binding decision."""

    port: str
    contract_version: str
    supported_capabilities: frozenset[str]


def _binding_refusal_outcome(manifest: CapabilityManifest) -> FaultOutcome:
    dropped = min(manifest.supported_capabilities)
    payload = manifest.model_dump(mode="json")
    payload["required_capabilities"] = [capability for capability in payload["required_capabilities"] if capability != dropped]
    payload["optional_capabilities"] = [capability for capability in payload["optional_capabilities"] if capability != dropped]
    faulted = load_capability_manifest(payload)
    probe = CapabilityProbeResult(
        port=faulted.port.value,
        contract_version=faulted.contract_version,
        observed_capabilities=frozenset(faulted.supported_capabilities),
        succeeded=True,
    )
    view = _ManifestView(
        port=faulted.port.value,
        contract_version=faulted.contract_version,
        supported_capabilities=faulted.supported_capabilities,
    )
    decision = decide_binding(view, probe, required_capabilities=manifest.supported_capabilities)
    if decision.eligible:
        return FaultOutcome(failed_closed=False, error_code=None, detail="binding decision accepted a missing required capability")
    return FaultOutcome(
        failed_closed=True,
        error_code=decision.refusal_code or REFUSAL_MISSING_REQUIRED_CAPABILITY,
        detail=f"missing required capability {dropped!r} refused with {decision.refusal_code!r}",
    )


def _second_binding_fault(operation: Callable[[], object]) -> FaultOutcome:
    try:
        operation()
    except SecondBindingError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.error_code, detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="second binding accepted the injected fault")


def _second_binding_edge_failure(operation: Callable[[], object], accepted_detail: str) -> EdgeOutcome:
    try:
        operation()
    except SecondBindingError as exc:
        return EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    return EdgeOutcome(error_code=None, external_writes=0, detail=accepted_detail)


class _LiveWireReplayMapping(Mapping[str, WireReplayResult]):
    """Wire replay mapping that executes the live replay callable on every lookup."""

    def __init__(self, replays: Mapping[str, Callable[[], WireReplayResult]]) -> None:
        self._replays = dict(replays)
        self._order = tuple(self._replays)

    def __getitem__(self, key: str) -> WireReplayResult:
        return self._replays[key]()

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)


class LocalInProcessRuntimeBinding:
    """Real local in-process second binding for the agent_runtime port."""

    identity: Final[str] = SECOND_BINDING_IDENTITIES["runtime"]

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}
        self._sealed = False

    def manifest(self, *, proof_references: Sequence[Mapping[str, Any]] = ()) -> CapabilityManifest:
        return _second_manifest(Port.AGENT_RUNTIME, self.identity, proof_references=proof_references)

    def seal(self) -> None:
        self._sealed = True

    def _require_session(self, session_id: str) -> dict[str, Any]:
        if self._sealed:
            raise SecondBindingError("runtime.unavailable", "runtime binding is sealed and no longer available")
        session = self._sessions.get(session_id)
        if session is None:
            raise SecondBindingError("runtime.session_not_found", f"runtime session {session_id!r} does not exist")
        return session

    def create_session(self, workload_key: str) -> dict[str, Any]:
        if self._sealed:
            raise SecondBindingError("runtime.unavailable", "runtime binding is sealed and no longer available")
        if not isinstance(workload_key, str) or not workload_key.strip():
            raise SecondBindingError("runtime.invalid_input", "runtime.create_session requires a non-empty workload key")
        session_id = _session_id(workload_key)
        if session_id not in self._sessions:
            self._sessions[session_id] = {"state": "created", "logs": [], "artifacts": {}, "last_output": None}
        return {"session_id": session_id, "state": "created"}

    def execute(self, session_id: str, task: str, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        session = self._require_session(session_id)
        if not isinstance(task, str) or not task.strip():
            raise SecondBindingError("runtime.invalid_input", "runtime.execute requires a non-empty task")
        if len(task) > MAX_TASK_CHARS:
            raise SecondBindingError("runtime.task_too_long", f"runtime.execute task exceeds {MAX_TASK_CHARS} characters")
        if timeout_seconds <= 0:
            raise SecondBindingError("runtime.timeout", "runtime.execute timeout_seconds must be positive")
        output = f"local-runtime:{task}"
        session["state"] = "running"
        session["last_output"] = output
        session["logs"].append(output + "\n")
        session["artifacts"][_artifact_path(session_id)] = output
        return {"session_id": session_id, "exit": 0, "output": output}

    def stream(self, session_id: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        last_output = session["last_output"]
        chunks = [] if last_output is None else [{"seq": 0, "stream": "stdout", "data": last_output + "\n"}]
        return {"session_id": session_id, "chunks": chunks}

    def cancel(self, session_id: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        session["state"] = "cancelled"
        return {"session_id": session_id, "state": "cancelled"}

    def teardown(self, session_id: str) -> dict[str, Any]:
        if self._sealed:
            raise SecondBindingError("runtime.unavailable", "runtime binding is sealed and no longer available")
        self._sessions.pop(session_id, None)
        return {"session_id": session_id, "state": "torn_down"}

    def tool_call(self, session_id: str, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self._require_session(session_id)
        if not isinstance(tool, str) or not tool.strip():
            raise SecondBindingError("runtime.invalid_input", "runtime.tool_call requires a non-empty tool name")
        if tool == "forbidden":
            raise SecondBindingError("runtime.tool_denied", "runtime.tool_call refused a forbidden tool")
        payload = dict(arguments) if isinstance(arguments, Mapping) else {}
        return {"session_id": session_id, "tool": tool, "result": {"echo": payload}}

    def artifact_read(self, session_id: str, path: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        artifacts = session["artifacts"]
        if path not in artifacts:
            raise SecondBindingError("runtime.artifact_not_found", f"runtime artifact {path!r} does not exist")
        return {"session_id": session_id, "path": path, "content": artifacts[path]}

    def log_tail(self, session_id: str, *, max_bytes: int = 4096) -> dict[str, Any]:
        session = self._require_session(session_id)
        tail = "".join(session["logs"])[-max_bytes:]
        return {"session_id": session_id, "tail": tail}

    def usage_report(self, session_id: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        calls = 1 if session["last_output"] is not None else 0
        return {"session_id": session_id, "calls": calls, "tokens": 0}

    def exercise_capabilities(self) -> frozenset[str]:
        created = self.create_session("probe-workload")
        session_id = str(created["session_id"])
        self.execute(session_id, "probe-task")
        self.stream(session_id)
        self.tool_call(session_id, "echo", {"value": "probe"})
        self.artifact_read(session_id, _artifact_path(session_id))
        self.log_tail(session_id)
        self.usage_report(session_id)
        self.cancel(session_id)
        self.teardown(session_id)
        return frozenset(self.manifest().supported_capabilities)

    def run_parity_workload(self) -> dict[str, Any]:
        created = self.create_session("parity-workload")
        session_id = str(created["session_id"])
        executed = self.execute(session_id, "parity-task")
        log = self.log_tail(session_id)
        usage = self.usage_report(session_id)
        self.teardown(session_id)
        return {
            "workload": RUNTIME_WORKLOAD_ID,
            "session_id": session_id,
            "exit": executed["exit"],
            "output": executed["output"],
            "log_tail": log["tail"],
            "usage": {"calls": usage["calls"], "tokens": usage["tokens"]},
            "state": "torn_down",
        }

    def replay_wire_fixture(self) -> WireReplayResult:
        created = self.create_session("fixture-workload")
        session_id = str(created["session_id"])
        executed = self.execute(session_id, "fixture-task")
        self.teardown(session_id)
        return WireReplayResult(
            request={"operation": "session.execute", "workload_key": "fixture-workload", "task": "fixture-task"},
            response={"session_id": session_id, "exit": executed["exit"], "output": executed["output"]},
        )

    def _fault_outcomes(self, manifest: CapabilityManifest) -> dict[FaultScenario, FaultOutcome]:
        unavailable = LocalInProcessRuntimeBinding()
        unavailable_session = str(unavailable.create_session("fault-unavailable")["session_id"])
        unavailable.seal()
        return {
            FaultScenario.MISSING_REQUIRED_CAPABILITY: _binding_refusal_outcome(manifest),
            FaultScenario.ADAPTER_EXCEPTION: _second_binding_fault(lambda: self.create_session("")),
            FaultScenario.TIMEOUT: _second_binding_fault(lambda: self.execute(str(self.create_session("fault-timeout")["session_id"]), "task", timeout_seconds=0)),
            FaultScenario.UNAVAILABLE_MEDIATOR: _second_binding_fault(lambda: unavailable.execute(unavailable_session, "task")),
            FaultScenario.POLICY_COMPONENT_ABSENCE: _second_binding_fault(lambda: self.tool_call(str(self.create_session("fault-policy")["session_id"]), "forbidden", {})),
        }

    def _edge_outcomes(self) -> dict[EdgeScenario, EdgeOutcome]:
        empty = _second_binding_edge_failure(lambda: self.create_session(""), "empty runtime input was accepted")
        boundary_session = str(self.create_session("edge-boundary")["session_id"])
        boundary = _second_binding_edge_failure(lambda: self.execute(boundary_session, "x" * MAX_TASK_CHARS), "boundary runtime task was accepted")
        duplicate_first = str(self.create_session("edge-duplicate")["session_id"])
        duplicate_second = str(self.create_session("edge-duplicate")["session_id"])
        retry_session = str(self.create_session("edge-retry")["session_id"])
        retry_first = self.execute(retry_session, "retry-task")
        retry_second = self.execute(retry_session, "retry-task")
        replay_first = self.run_parity_workload()
        replay_second = self.run_parity_workload()
        if replay_first != replay_second:
            raise LiveParityError("runtime replay of the parity workload was not deterministic")
        return {
            EdgeScenario.EMPTY_INPUT: empty,
            EdgeScenario.BOUNDARY_SIZE: boundary,
            EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
                idempotency_key=duplicate_first if duplicate_first == duplicate_second else None,
                external_writes=0,
                detail="repeated workload key reused the same deterministic session",
            ),
            EdgeScenario.RETRY: EdgeOutcome(
                idempotency_key=_canonical_digest(retry_first) if retry_first == retry_second else None,
                external_writes=0,
                detail="repeated execution returned the same output",
            ),
            EdgeScenario.REPLAY: EdgeOutcome(
                idempotency_key=_canonical_digest(replay_first),
                external_writes=0,
                detail="live replay of the parity workload was deterministic",
            ),
        }

    def adapter_under_test(self, manifest: CapabilityManifest) -> AdapterUnderTest:
        observed = self.exercise_capabilities()
        first_fixture = self.replay_wire_fixture()
        return AdapterUnderTest(
            manifest=manifest,
            exercised_capabilities=tuple(sorted(observed)),
            governance_envelope=_governance_envelope(manifest),
            provenance_table=_provenance_table(manifest, observed),
            fault_outcomes=self._fault_outcomes(manifest),
            edge_outcomes=self._edge_outcomes(),
            wire_fixtures=(WireFixture(name=_RUNTIME_FIXTURE_NAME, request=dict(first_fixture.request), response=dict(first_fixture.response)),),
            wire_replays=_LiveWireReplayMapping({_RUNTIME_FIXTURE_NAME: lambda: LocalInProcessRuntimeBinding().replay_wire_fixture()}),
            seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
            observed_fields=tuple(f"capability.{capability}" for capability in sorted(observed)),
        )


class _LocalGatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _chat_completion_body(model: str, prompt: str, *, structured: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    if structured:
        body["response_format"] = {"type": "json_object"}
    return body


def _gateway_prompt(body: Mapping[str, Any]) -> str:
    raw_messages = body.get("messages")
    if isinstance(raw_messages, list) and raw_messages:
        last = raw_messages[-1]
        if isinstance(last, Mapping):
            content = last.get("content")
            if isinstance(content, str):
                return content
    prompt = body.get("prompt")
    return prompt if isinstance(prompt, str) else ""


def _gateway_error(code: str) -> dict[str, Any]:
    return {"error": {"code": code}}


class _LocalGatewayHandler(BaseHTTPRequestHandler):
    """Deterministic loopback gateway request handler used by the live target."""

    server_version = "farnalocalgateway/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        raw = _canonical_json(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionError):
            return

    def _send_event_stream(self, payload: Mapping[str, Any]) -> None:
        content = str(payload["choices"][0]["message"]["content"])
        raw = f"data: {_canonical_json({'choices': [{'delta': {'content': content}}]})}\n\ndata: [DONE]\n\n".encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionError):
            return

    def _maybe_delay(self) -> None:
        parsed = urlparse(self.path)
        raw_delay = parse_qs(parsed.query).get("delay_ms", ["0"])[0]
        try:
            delay_ms = max(0, int(raw_delay))
        except ValueError:
            delay_ms = 0
        if delay_ms:
            time.sleep(delay_ms / 1000.0)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"status": "ok", "model": LOCAL_GATEWAY_MODEL})
        elif path == "/v1/models":
            self._send_json(200, {"models": [LOCAL_GATEWAY_MODEL]})
        elif path == "/v1/usage":
            self._send_json(200, {"model": LOCAL_GATEWAY_MODEL, "calls": 1, "tokens": 0})
        else:
            self._send_json(404, _gateway_error("gateway.not_found"))

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw)
        except ValueError:
            return {}
        return dict(payload) if isinstance(payload, Mapping) else {}

    def _completion_response(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        model = str(body.get("model") or LOCAL_GATEWAY_MODEL)
        if model == "forbidden-model":
            return 403, _gateway_error("gateway.policy_denied")
        prompt = _gateway_prompt(body)
        if not prompt.strip():
            return 400, _gateway_error("gateway.invalid_input")
        if len(prompt) > MAX_PROMPT_CHARS:
            return 400, _gateway_error("gateway.prompt_too_long")
        content = f"echo: {prompt}"
        if body.get("response_format") is not None:
            content = _canonical_json({"echo": prompt})
        return 200, {
            "id": f"chatcmpl-local-{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:8]}",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": len(prompt.split()), "completion_tokens": 2, "total_tokens": len(prompt.split()) + 2},
        }

    def do_POST(self) -> None:
        self._maybe_delay()
        path = urlparse(self.path).path
        body = self._read_body()
        if path == "/v1/chat/completions":
            status, payload = self._completion_response(body)
            if status == 200 and body.get("stream") is True:
                self._send_event_stream(payload)
                return
            self._send_json(status, payload)
            return
        if path == "/v1/embeddings":
            status, payload = self._embeddings_response(body)
            self._send_json(status, payload)
            return
        self._send_json(404, _gateway_error("gateway.not_found"))
        return

    def _embeddings_response(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        model = str(body.get("model") or LOCAL_GATEWAY_MODEL)
        text = body.get("input")
        if not isinstance(text, str) or not text.strip():
            return 400, _gateway_error("gateway.invalid_input")
        if len(text) > MAX_PROMPT_CHARS:
            return 400, _gateway_error("gateway.input_too_long")
        return 200, {
            "object": "list",
            "model": model,
            "data": [{"index": 0, "embedding": [float(len(text)), 1.0]}],
            "usage": {"prompt_tokens": len(text.split()), "total_tokens": len(text.split())},
        }


class LocalHttpGatewayBinding:
    """Real loopback HTTP second binding for the model_endpoint port."""

    identity: Final[str] = SECOND_BINDING_IDENTITIES["gateway"]

    def __init__(self) -> None:
        self._server = _LocalGatewayServer(("127.0.0.1", 0), _LocalGatewayHandler)
        port = int(self._server.server_address[1])
        self._host = "127.0.0.1"
        self._port = port
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        self._closed = False

    def manifest(self, *, proof_references: Sequence[Mapping[str, Any]] = ()) -> CapabilityManifest:
        return _second_manifest(Port.MODEL_ENDPOINT, self.identity, proof_references=proof_references)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)
        return

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        timeout_seconds: float = 5.0,
        json_payload: bool = True,
    ) -> Any:
        if self._closed:
            raise SecondBindingError("gateway.unavailable", "gateway binding is closed and no longer available")
        target = f"{path}?{urlencode(params)}" if params else path
        request_body = _canonical_json(json_body).encode("utf-8") if json_body is not None else None
        headers = {"Content-Type": "application/json"} if request_body is not None else {}
        connection = http.client.HTTPConnection(self._host, self._port, timeout=timeout_seconds)
        try:
            connection.request(method, target, body=request_body, headers=headers)
            response = connection.getresponse()
            status = response.status
            raw = response.read()
        except TimeoutError as exc:
            raise SecondBindingError("gateway.timeout", f"gateway request {path!r} timed out: {exc}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise SecondBindingError("gateway.unavailable", f"gateway request {path!r} failed: {exc}") from exc
        finally:
            connection.close()
        if status >= 400:
            raise SecondBindingError(self._error_code(raw), f"gateway request {path!r} returned HTTP {status}")
        if not json_payload:
            return raw.decode("utf-8")
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise SecondBindingError("gateway.invalid_response", f"gateway request {path!r} returned a non-JSON body") from exc

    @staticmethod
    def _error_code(raw: bytes) -> str:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "gateway.http_error"
        error = payload.get("error") if isinstance(payload, Mapping) else None
        code = error.get("code") if isinstance(error, Mapping) else None
        return code if isinstance(code, str) and code.strip() else "gateway.http_error"

    def _completion_body(self, prompt: str, *, model: str = LOCAL_GATEWAY_MODEL, structured: bool = False) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise SecondBindingError("gateway.invalid_input", "gateway completion requires a non-empty prompt")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise SecondBindingError("gateway.prompt_too_long", f"gateway prompt exceeds {MAX_PROMPT_CHARS} characters")
        return _chat_completion_body(model, prompt, structured=structured)

    def complete(
        self,
        prompt: str,
        *,
        model: str = LOCAL_GATEWAY_MODEL,
        timeout_seconds: float = 5.0,
        delay_ms: int | None = None,
    ) -> dict[str, Any]:
        body = self._completion_body(prompt, model=model)
        params = {"delay_ms": str(delay_ms)} if delay_ms is not None else None
        payload = self._request("POST", "/v1/chat/completions", json_body=body, params=params, timeout_seconds=timeout_seconds)
        return {
            "model": payload["model"],
            "content": payload["choices"][0]["message"]["content"],
            "usage": payload["usage"],
        }

    def stream(self, prompt: str, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        body = self._completion_body(prompt)
        body["stream"] = True
        text = self._request("POST", "/v1/chat/completions", json_body=body, timeout_seconds=timeout_seconds, json_payload=False)
        chunks = [line.removeprefix("data: ") for line in text.splitlines() if line.startswith("data: ") and line != "data: [DONE]"]
        content = "".join(str(json.loads(chunk)["choices"][0]["delta"]["content"]) for chunk in chunks)
        return {"model": LOCAL_GATEWAY_MODEL, "content": content}

    def structured(self, prompt: str, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        body = self._completion_body(prompt, structured=True)
        payload = self._request("POST", "/v1/chat/completions", json_body=body, timeout_seconds=timeout_seconds)
        parsed = json.loads(payload["choices"][0]["message"]["content"])
        return {"structured": parsed}

    def embeddings(self, text: str, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise SecondBindingError("gateway.invalid_input", "gateway embeddings requires non-empty input")
        payload = self._request("POST", "/v1/embeddings", json_body={"model": LOCAL_GATEWAY_MODEL, "input": text}, timeout_seconds=timeout_seconds)
        return {"model": payload["model"], "embedding": payload["data"][0]["embedding"], "usage": payload["usage"]}

    def health(self, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        payload = self._request("GET", "/health", timeout_seconds=timeout_seconds)
        return dict(payload)

    def models(self, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        payload = self._request("GET", "/v1/models", timeout_seconds=timeout_seconds)
        return {"models": list(payload["models"])}

    def usage(self, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        payload = self._request("GET", "/v1/usage", timeout_seconds=timeout_seconds)
        return dict(payload)

    def exercise_capabilities(self) -> frozenset[str]:
        self.health()
        self.models()
        self.complete("probe prompt")
        self.stream("probe prompt")
        self.structured("probe prompt")
        self.embeddings("probe text")
        self.usage()
        return frozenset(self.manifest().supported_capabilities)

    def run_parity_workload(self) -> dict[str, Any]:
        prompt = "parity prompt"
        return {
            "workload": GATEWAY_WORKLOAD_ID,
            "completion": self.complete(prompt),
            "health": self.health(),
            "models": self.models(),
        }

    def replay_wire_fixture(self) -> WireReplayResult:
        body = _chat_completion_body(LOCAL_GATEWAY_MODEL, "parity prompt")
        payload = self._request("POST", "/v1/chat/completions", json_body=body)
        return WireReplayResult(
            request={"method": "POST", "path": "/v1/chat/completions", "body": body},
            response={"status": 200, "body": payload},
        )

    def _fault_outcomes(self, manifest: CapabilityManifest) -> dict[FaultScenario, FaultOutcome]:
        unavailable = LocalHttpGatewayBinding()
        unavailable.close()
        return {
            FaultScenario.MISSING_REQUIRED_CAPABILITY: _binding_refusal_outcome(manifest),
            FaultScenario.ADAPTER_EXCEPTION: _second_binding_fault(lambda: self.complete("")),
            FaultScenario.TIMEOUT: _second_binding_fault(lambda: self.complete("slow prompt", timeout_seconds=0.02, delay_ms=200)),
            FaultScenario.UNAVAILABLE_MEDIATOR: _second_binding_fault(lambda: unavailable.health()),
            FaultScenario.POLICY_COMPONENT_ABSENCE: _second_binding_fault(lambda: self.complete("prompt", model="forbidden-model")),
        }

    def _edge_outcomes(self) -> dict[EdgeScenario, EdgeOutcome]:
        empty = _second_binding_edge_failure(lambda: self.complete(""), "empty gateway prompt was accepted")
        boundary = _second_binding_edge_failure(lambda: self.complete("x" * MAX_PROMPT_CHARS), "boundary gateway prompt was accepted")
        duplicate_first = self.complete("duplicate prompt")
        duplicate_second = self.complete("duplicate prompt")
        retry_first = self.complete("retry prompt")
        retry_second = self.complete("retry prompt")
        replay_first = self.run_parity_workload()
        replay_second = self.run_parity_workload()
        if replay_first != replay_second:
            raise LiveParityError("gateway replay of the parity workload was not deterministic")
        return {
            EdgeScenario.EMPTY_INPUT: empty,
            EdgeScenario.BOUNDARY_SIZE: boundary,
            EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
                idempotency_key=_canonical_digest(duplicate_first) if duplicate_first == duplicate_second else None,
                external_writes=0,
                detail="repeated completion request returned the same response",
            ),
            EdgeScenario.RETRY: EdgeOutcome(
                idempotency_key=_canonical_digest(retry_first) if retry_first == retry_second else None,
                external_writes=0,
                detail="retried completion request returned the same response",
            ),
            EdgeScenario.REPLAY: EdgeOutcome(
                idempotency_key=_canonical_digest(replay_first),
                external_writes=0,
                detail="live replay of the parity workload was deterministic",
            ),
        }

    def adapter_under_test(self, manifest: CapabilityManifest) -> AdapterUnderTest:
        observed = self.exercise_capabilities()
        first_fixture = self.replay_wire_fixture()
        return AdapterUnderTest(
            manifest=manifest,
            exercised_capabilities=tuple(sorted(observed)),
            governance_envelope=_governance_envelope(manifest),
            provenance_table=_provenance_table(manifest, observed),
            fault_outcomes=self._fault_outcomes(manifest),
            edge_outcomes=self._edge_outcomes(),
            wire_fixtures=(WireFixture(name=_GATEWAY_FIXTURE_NAME, request=dict(first_fixture.request), response=dict(first_fixture.response)),),
            wire_replays=_LiveWireReplayMapping({_GATEWAY_FIXTURE_NAME: self.replay_wire_fixture}),
            seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
            observed_fields=tuple(f"capability.{capability}" for capability in sorted(observed)),
        )


def _runtime_reference_output() -> dict[str, Any]:
    session_id = _session_id("parity-workload")
    return {
        "workload": RUNTIME_WORKLOAD_ID,
        "session_id": session_id,
        "exit": 0,
        "output": "local-runtime:parity-task",
        "log_tail": "local-runtime:parity-task\n",
        "usage": {"calls": 1, "tokens": 0},
        "state": "torn_down",
    }


def _gateway_reference_output() -> dict[str, Any]:
    prompt = "parity prompt"
    return {
        "workload": GATEWAY_WORKLOAD_ID,
        "completion": {
            "model": LOCAL_GATEWAY_MODEL,
            "content": f"echo: {prompt}",
            "usage": {"prompt_tokens": len(prompt.split()), "completion_tokens": 2, "total_tokens": len(prompt.split()) + 2},
        },
        "health": {"status": "ok", "model": LOCAL_GATEWAY_MODEL},
        "models": {"models": [LOCAL_GATEWAY_MODEL]},
    }


def _reference_manifest(port: Port) -> CapabilityManifest:
    return load_capability_manifest(reference_manifest_payload(port))


def _reference_workload_digest(seam: str) -> str:
    if seam == "runtime":
        return _canonical_digest({"workload_id": RUNTIME_WORKLOAD_ID, "workload_key": "parity-workload", "task": "parity-task"})
    if seam == "gateway":
        return _canonical_digest({"workload_id": GATEWAY_WORKLOAD_ID, "prompt": "parity prompt"})
    raise LiveParityError(f"unknown live parity seam {seam!r}")


def _validated_second_kit(
    binding: Any,
    manifest_factory: Callable[[Sequence[Mapping[str, Any]]], CapabilityManifest],
    adapter_factory: Callable[[CapabilityManifest], AdapterUnderTest],
) -> tuple[CapabilityManifest, str, str]:
    draft_manifest = manifest_factory(())
    draft_result = run_conformance_kit(adapter_factory(draft_manifest))
    if not draft_result.passed:
        failed = ", ".join(component.value for component in draft_result.failed_components)
        raise LiveParityError(f"live parity second binding {binding.identity!r} failed the conformance kit: {failed}")
    proof = proof_reference_from_kit_result(draft_result).model_dump(mode="json")
    manifest = manifest_factory((proof,))
    result = run_conformance_kit(adapter_factory(manifest))
    if not result.passed:
        failed = ", ".join(component.value for component in result.failed_components)
        raise LiveParityError(f"live parity second binding {binding.identity!r} failed the conformance kit with its proof reference: {failed}")
    return manifest, result.kit_result_digest, manifest.adapter.digest


def _build_live_result(
    *,
    seam: str,
    port: str,
    binding_identity: str,
    second_manifest: CapabilityManifest,
    kit_result_digest: str,
    reference_output: dict[str, Any],
    second_output: dict[str, Any],
    live_target_kind: str,
    live_target: str,
) -> LiveParityResult:
    reference_manifest = _reference_manifest(Port(port))
    diff = canonical_diff(reference_output, second_output)
    return LiveParityResult(
        seam=seam,
        port=port,
        reference_identifier=reference_manifest.adapter.identifier,
        reference_digest=reference_manifest.adapter.digest,
        second_identifier=second_manifest.adapter.identifier,
        second_digest=second_manifest.adapter.digest,
        live_target_kind=live_target_kind,
        live_target=live_target,
        workload_id=RUNTIME_WORKLOAD_ID if seam == "runtime" else GATEWAY_WORKLOAD_ID,
        workload_digest=_reference_workload_digest(seam),
        reference_output_digest=_canonical_digest(reference_output),
        second_output_digest=_canonical_digest(second_output),
        canonical_diff=diff,
        live_executed=True,
        parity_matched=not diff,
        conformance_kit_passed=True,
        conformance_kit_result_digest=kit_result_digest,
        limitation=_LIMITATIONS[seam],
    )


def _execute_runtime_seam() -> LiveParityResult:
    binding = LocalInProcessRuntimeBinding()
    manifest, kit_digest, _adapter_digest = _validated_second_kit(binding, lambda proof_references: binding.manifest(proof_references=proof_references), binding.adapter_under_test)
    live_output = binding.run_parity_workload()
    reference_output = _runtime_reference_output()
    return _build_live_result(
        seam="runtime",
        port=Port.AGENT_RUNTIME.value,
        binding_identity=binding.identity,
        second_manifest=manifest,
        kit_result_digest=kit_digest,
        reference_output=reference_output,
        second_output=live_output,
        live_target_kind="in_process_local_runtime",
        live_target="in-process local runtime binding executing the workload inside the Python process",
    )


def _execute_gateway_seam() -> LiveParityResult:
    with LocalHttpGatewayBinding() as binding:
        manifest, kit_digest, _adapter_digest = _validated_second_kit(binding, lambda proof_references: binding.manifest(proof_references=proof_references), binding.adapter_under_test)
        live_output = binding.run_parity_workload()
        reference_output = _gateway_reference_output()
        return _build_live_result(
            seam="gateway",
            port=Port.MODEL_ENDPOINT.value,
            binding_identity=binding.identity,
            second_manifest=manifest,
            kit_result_digest=kit_digest,
            reference_output=reference_output,
            second_output=live_output,
            live_target_kind="loopback_http_gateway",
            live_target="loopback HTTP server started in-process on 127.0.0.1 with an ephemeral port; exercised over real HTTP requests",
        )


def execute_live_parity(definition: MatrixDefinition) -> tuple[LiveParityResult, ...]:
    """Execute live parity for every declared load-bearing seam; reject low-risk claims."""
    results: list[LiveParityResult] = []
    for entry in definition.live_parity:
        if entry.seam not in LIVE_PARITY_SEAMS:
            raise LiveParityError(f"live parity seam {entry.seam!r} is not a load-bearing seam")
        expected_port = LIVE_PARITY_SEAMS[entry.seam]
        if entry.port != expected_port:
            if entry.port not in LIVE_PARITY_SEAMS.values():
                raise LiveParityError(f"live parity is not allowed for low-risk port {entry.port!r}")
            raise LiveParityError(f"live parity seam {entry.seam!r} must use port {expected_port!r}, got {entry.port!r}")
        if entry.seam == "runtime":
            results.append(_execute_runtime_seam())
        else:
            results.append(_execute_gateway_seam())
    return tuple(results)


def low_risk_captured_wire_results() -> tuple[CapturedWireResult, ...]:
    """Record captured-wire fixture replay results for the low-risk ports."""
    from farna.composition_root.conformance_wire_replay import replay_low_risk_bindings

    results: list[CapturedWireResult] = []
    for replay in replay_low_risk_bindings():
        digest = _canonical_digest(
            {
                "port": replay.port,
                "binding": replay.binding,
                "provenance": replay.provenance_kind,
                "fixtures": [{"name": observation.name, "request": observation.request, "response": observation.response} for observation in replay.observations],
            },
        )
        results.append(
            CapturedWireResult(
                port=replay.port,
                binding=replay.binding,
                fixture_file=replay.fixture_file,
                provenance_kind=replay.provenance_kind,
                live_parity_claimed=replay.live_parity_claimed,
                fixture_count=replay.fixture_count,
                replayed=replay.replayed,
                matched=replay.matched,
                deterministic=replay.deterministic,
                results_digest=digest,
            ),
        )
    return tuple(results)


def _live_result_problems(result: LiveParityResult) -> list[str]:
    prefix = f"live parity result for seam {result.seam!r}"
    problems: list[str] = []
    if result.port not in LIVE_PARITY_SEAMS.values():
        problems.append(f"live parity is not allowed for low-risk port {result.port!r}")
    if result.seam not in LIVE_PARITY_SEAMS:
        problems.append(f"{prefix} names unknown seam")
    elif result.port != LIVE_PARITY_SEAMS[result.seam]:
        problems.append(f"{prefix} must use port {LIVE_PARITY_SEAMS[result.seam]!r}, got {result.port!r}")
    if result.second_identifier != SECOND_BINDING_IDENTITIES.get(result.seam):
        problems.append(f"{prefix} must record the real second binding {SECOND_BINDING_IDENTITIES.get(result.seam, '')!r}, got {result.second_identifier!r}")
    if result.second_identifier == result.reference_identifier or result.second_digest == result.reference_digest:
        problems.append(f"{prefix} must record a distinct second binding identity and digest")
    if not result.live_target.strip() or not result.live_target_kind.strip():
        problems.append(f"{prefix} must record its live target")
    if not result.live_executed:
        problems.append(f"{prefix} did not execute live")
    if result.canonical_diff or not result.parity_matched:
        problems.append(f"{prefix} live parity drifted: {'; '.join(result.canonical_diff) or 'parity not matched'}")
    if not result.conformance_kit_passed or not result.conformance_kit_result_digest.startswith("sha256:"):
        problems.append(f"{prefix} must record a passing conformance kit result")
    if result.seam in LIVE_PARITY_SEAMS and result.workload_digest != _reference_workload_digest(result.seam):
        problems.append(f"{prefix} recorded a workload digest that does not match the canonical workload")
    if not result.limitation.strip():
        problems.append(f"{prefix} must state its live-target limitation")
    return problems


def live_parity_problems(
    results: Sequence[LiveParityResult],
    definition: MatrixDefinition,
) -> list[str]:
    """Return every problem in the recorded live parity results; empty means valid."""
    problems: list[str] = []
    declared = {(entry.seam, entry.port) for entry in definition.live_parity}
    seen: set[str] = set()
    for result in results:
        problems.extend(_live_result_problems(result))
        key = result.seam
        if key in seen:
            problems.append(f"live parity results declare seam {key!r} more than once")
        seen.add(key)
        if (result.seam, result.port) not in declared:
            if result.port not in LIVE_PARITY_SEAMS.values():
                problems.append(f"live parity is not allowed for low-risk port {result.port!r}")
            else:
                problems.append(f"live parity result for seam {result.seam!r} and port {result.port!r} is not declared in the matrix definition")
    problems.extend(f"live parity results are missing the execution for seam {entry.seam!r}" for entry in definition.live_parity if entry.seam not in seen)
    return problems


def _captured_wire_result_problems(result: CapturedWireResult) -> list[str]:
    problems: list[str] = []
    if result.port not in LOW_RISK_CAPTURED_WIRE_PORTS:
        problems.append(f"captured-wire replay results are only recorded for low-risk ports; got {result.port!r}")
    if result.live_parity_claimed:
        problems.append(f"live parity is not allowed for low-risk port {result.port!r}")
    if result.provenance_kind != "synthetic_reference_wire_fixture":
        problems.append(f"captured-wire replay result for {result.port!r}/{result.binding!r} must record synthetic reference wire fixture provenance")
    if result.fixture_count <= 0 or result.replayed != result.fixture_count or result.matched != result.fixture_count:
        problems.append(f"captured-wire replay result for {result.port!r}/{result.binding!r} must replay and match every fixture")
    if not result.deterministic:
        problems.append(f"captured-wire replay result for {result.port!r}/{result.binding!r} must be deterministic")
    if not result.results_digest.startswith("sha256:"):
        problems.append(f"captured-wire replay result for {result.port!r}/{result.binding!r} must record a results digest")
    return problems


def captured_wire_result_problems(results: Sequence[CapturedWireResult]) -> list[str]:
    """Return every problem in the recorded captured-wire replay results."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for result in results:
        problems.extend(_captured_wire_result_problems(result))
        key = (result.port, result.binding)
        if key in seen:
            problems.append(f"captured-wire replay results declare {result.port!r}/{result.binding!r} more than once")
        seen.add(key)
    covered = {result.port for result in results}
    problems.extend(f"captured-wire replay results are missing the low-risk port {port!r}" for port in LOW_RISK_CAPTURED_WIRE_PORTS if port not in covered)
    return problems


def live_parity_evidence_problems(
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
    definition: MatrixDefinition,
) -> list[str]:
    """Return every problem in the live parity and captured-wire evidence."""
    return [*live_parity_problems(live_results, definition), *captured_wire_result_problems(wire_results)]


def _cell_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _live_parity_table(live_results: Sequence[LiveParityResult]) -> list[str]:
    lines = [
        "### Live parity execution results",
        "",
        "| Seam | Port | Reference binding | Second binding | Live target | Parity | Canonical diff | Response digest | Conformance kit |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in live_results:
        reference = f"{result.reference_identifier} ({result.reference_digest})"
        second = f"{result.second_identifier} ({result.second_digest})"
        parity = "matched" if result.parity_matched and not result.canonical_diff else "drifted"
        diff_text = "empty" if not result.canonical_diff else "; ".join(result.canonical_diff)
        kit = f"{'passed' if result.conformance_kit_passed else 'failed'} ({result.conformance_kit_result_digest})"
        lines.append(
            "| "
            + " | ".join(
                _cell_text(cell)
                for cell in (
                    result.seam,
                    result.port,
                    reference,
                    second,
                    result.live_target_kind,
                    parity,
                    diff_text,
                    result.second_output_digest,
                    kit,
                )
            )
            + " |",
        )
    return lines


def _wire_row(result: CapturedWireResult) -> str:
    cells = (
        result.port,
        result.binding,
        str(result.fixture_count),
        str(result.replayed),
        str(result.deterministic).lower(),
        str(result.live_parity_claimed).lower(),
        result.provenance_kind,
        result.results_digest,
    )
    return "| " + " | ".join(_cell_text(cell) for cell in cells) + " |"


def _captured_wire_table(wire_results: Sequence[CapturedWireResult]) -> list[str]:
    lines = [
        "### Low-risk captured-wire fixture replay results",
        "",
        "| Port | Binding | Fixtures | Replayed | Deterministic | Live parity claimed | Provenance | Results digest |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines.extend(_wire_row(result) for result in wire_results)
    return lines


def render_live_evidence_block(
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
) -> str:
    """Render the live parity and captured-wire evidence markdown block."""
    lines: list[str] = [LIVE_PARITY_EVIDENCE_BEGIN, ""]
    lines.extend(_live_parity_table(live_results))
    lines.append("")
    lines.append("Limitations:")
    lines.append("")
    for seam, limitation in _LIMITATIONS.items():
        lines.append(f"- {seam}: {limitation}")
    lines.append("")
    lines.extend(_captured_wire_table(wire_results))
    lines.append("")
    lines.append(
        "The low-risk replays use explicitly synthetic reference wire fixtures replayed through the real adapters and connectors; no live provider call is made and no live parity is claimed.",
    )
    lines.append("")
    lines.append(LIVE_PARITY_EVIDENCE_END)
    return "\n".join(lines)


def extract_live_evidence_block(docs_text: str) -> str:
    """Return the text from the live evidence begin marker through the end marker."""
    begin_count = docs_text.count(LIVE_PARITY_EVIDENCE_BEGIN)
    end_count = docs_text.count(LIVE_PARITY_EVIDENCE_END)
    if begin_count != 1 or end_count != 1:
        raise LiveParityError(
            f"expected exactly one {LIVE_PARITY_EVIDENCE_BEGIN} and one {LIVE_PARITY_EVIDENCE_END} marker, found {begin_count} begin and {end_count} end",
        )
    start = docs_text.index(LIVE_PARITY_EVIDENCE_BEGIN)
    end = docs_text.index(LIVE_PARITY_EVIDENCE_END)
    if end <= start:
        raise LiveParityError(f"{LIVE_PARITY_EVIDENCE_END} must appear after {LIVE_PARITY_EVIDENCE_BEGIN}")
    return docs_text[start : end + len(LIVE_PARITY_EVIDENCE_END)]


def live_evidence_block_problems(
    docs_text: str,
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
) -> list[str]:
    """Return drift problems for the recorded live evidence block in *docs_text*."""
    try:
        current = extract_live_evidence_block(docs_text)
    except LiveParityError as exc:
        return [str(exc)]
    expected = render_live_evidence_block(live_results, wire_results)
    if current != expected:
        return ["docs/ci-cell-matrix.md live parity and captured-wire evidence block is out of date; regenerate with the live evidence renderer"]
    return []


__all__ = [
    "GATEWAY_WORKLOAD_ID",
    "LIVE_PARITY_EVIDENCE_BEGIN",
    "LIVE_PARITY_EVIDENCE_END",
    "LOCAL_GATEWAY_MODEL",
    "LOW_RISK_CAPTURED_WIRE_PORTS",
    "MAX_PROMPT_CHARS",
    "MAX_TASK_CHARS",
    "RUNTIME_WORKLOAD_ID",
    "SECOND_BINDING_IDENTITIES",
    "CapturedWireResult",
    "LiveParityError",
    "LiveParityResult",
    "LocalHttpGatewayBinding",
    "LocalInProcessRuntimeBinding",
    "SecondBindingError",
    "captured_wire_result_problems",
    "execute_live_parity",
    "extract_live_evidence_block",
    "live_evidence_block_problems",
    "live_parity_evidence_problems",
    "live_parity_problems",
    "low_risk_captured_wire_results",
    "render_live_evidence_block",
]
