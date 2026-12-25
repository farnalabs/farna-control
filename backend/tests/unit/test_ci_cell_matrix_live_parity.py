"""Unit tests for live parity second bindings and captured-wire evidence."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.ci_cell_matrix import (
    LIVE_PARITY_SEAMS,
    LiveParityEntry,
    MatrixDefinition,
    build_matrix,
    load_definition,
    meta_check_problems,
)
from farna.ci_cell_matrix import live_parity as live_parity_module
from farna.ci_cell_matrix.live_parity import (
    GATEWAY_WORKLOAD_ID,
    LIVE_PARITY_EVIDENCE_BEGIN,
    LIVE_PARITY_EVIDENCE_END,
    LOCAL_GATEWAY_MODEL,
    MAX_PROMPT_CHARS,
    MAX_TASK_CHARS,
    RUNTIME_WORKLOAD_ID,
    SECOND_BINDING_IDENTITIES,
    CapturedWireResult,
    LiveParityError,
    LocalHttpGatewayBinding,
    LocalInProcessRuntimeBinding,
    SecondBindingError,
    captured_wire_result_problems,
    execute_live_parity,
    extract_live_evidence_block,
    live_evidence_block_problems,
    live_parity_evidence_problems,
    live_parity_problems,
    low_risk_captured_wire_results,
    render_live_evidence_block,
)
from farna.core.capability_manifest import Port
from farna.core.conformance_kit import KitComponent, WireReplayResult
from farna.version_manifest import load_manifest

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "generate_ci_cell_matrix.py").exists():
        REPO_ROOT = _parent
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_ci_cell_matrix.py)")

DOCS_PATH = REPO_ROOT / "docs" / "ci-cell-matrix.md"


def _live_results():
    return execute_live_parity(load_definition())


def _wire_results():
    return low_risk_captured_wire_results()


def test_live_parity_executes_real_second_bindings_for_runtime_and_gateway() -> None:
    definition = load_definition()
    results = _live_results()
    wire_results = _wire_results()

    assert not live_parity_evidence_problems(results, wire_results, definition)
    assert {result.seam for result in results} == set(LIVE_PARITY_SEAMS)
    assert {result.port for result in results} == set(LIVE_PARITY_SEAMS.values())
    for result in results:
        assert result.second_identifier == SECOND_BINDING_IDENTITIES[result.seam]
        assert result.second_identifier != result.reference_identifier
        assert result.second_digest != result.reference_digest
        assert result.live_executed is True
        assert result.parity_matched is True
        assert not result.canonical_diff
        assert result.conformance_kit_passed is True
        assert result.conformance_kit_result_digest.startswith("sha256:")
        assert result.second_output_digest == result.reference_output_digest
        assert result.limitation
        assert "no external" in result.limitation
    by_seam = {result.seam: result for result in results}
    assert by_seam["runtime"].live_target_kind == "in_process_local_runtime"
    assert by_seam["gateway"].live_target_kind == "loopback_http_gateway"
    assert by_seam["runtime"].workload_id == RUNTIME_WORKLOAD_ID
    assert by_seam["gateway"].workload_id == GATEWAY_WORKLOAD_ID


def test_live_parity_and_captured_wire_results_are_deterministic() -> None:
    definition = load_definition()

    first = execute_live_parity(definition)
    second = execute_live_parity(definition)
    first_wire = low_risk_captured_wire_results()
    second_wire = low_risk_captured_wire_results()

    assert first == second
    assert first_wire == second_wire


def test_captured_wire_results_cover_low_risk_ports_without_live_parity() -> None:
    wire_results = _wire_results()

    assert {result.port for result in wire_results} == {"rules_projection", "tracker", "source_host"}
    assert not captured_wire_result_problems(wire_results)
    for result in wire_results:
        assert result.provenance_kind == "synthetic_reference_wire_fixture"
        assert result.live_parity_claimed is False
        assert result.fixture_count > 0
        assert result.replayed == result.fixture_count
        assert result.matched == result.fixture_count
        assert result.deterministic is True
        assert result.results_digest.startswith("sha256:")
        assert result.fixture_file.startswith("farna.adapters.")


def test_execute_live_parity_rejects_a_low_risk_live_parity_claim() -> None:
    definition = load_definition()

    def _definition_with_live_entry(entry: LiveParityEntry) -> MatrixDefinition:
        return MatrixDefinition(
            schema_version=definition.schema_version,
            run_paths=definition.run_paths,
            live_parity=(entry,),
            negative_controls=definition.negative_controls,
        )

    low_risk_definition = _definition_with_live_entry(LiveParityEntry(port="tracker", seam="runtime", description="live parity for a low-risk port"))
    unknown_seam_definition = _definition_with_live_entry(LiveParityEntry(port="agent_runtime", seam="mystery", description="unknown seam"))
    mismatched_definition = _definition_with_live_entry(LiveParityEntry(port="model_endpoint", seam="runtime", description="mismatched port"))

    with pytest.raises(LiveParityError, match="live parity is not allowed for low-risk port 'tracker'"):
        execute_live_parity(low_risk_definition)
    with pytest.raises(LiveParityError, match="is not a load-bearing seam"):
        execute_live_parity(unknown_seam_definition)
    with pytest.raises(LiveParityError, match="must use port 'agent_runtime'"):
        execute_live_parity(mismatched_definition)


def test_live_parity_problems_rejects_drifted_and_missing_results() -> None:
    definition = load_definition()
    results = _live_results()
    runtime = next(result for result in results if result.seam == "runtime")
    gateway = next(result for result in results if result.seam == "gateway")

    drifted = replace(runtime, canonical_diff=("output: expected 'a', got 'b'",), parity_matched=False)
    drifted_problems = live_parity_problems([drifted, gateway], definition)
    assert any("live parity drifted" in problem for problem in drifted_problems)

    low_risk = replace(runtime, port="tracker")
    low_risk_problems = live_parity_problems([low_risk, gateway], definition)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in low_risk_problems)

    missing_problems = live_parity_problems([runtime], definition)
    assert any("missing the execution for seam 'gateway'" in problem for problem in missing_problems)

    duplicate_problems = live_parity_problems([runtime, runtime, gateway], definition)
    assert any("declare seam 'runtime' more than once" in problem for problem in duplicate_problems)

    not_executed = replace(runtime, live_executed=False)
    not_executed_problems = live_parity_problems([not_executed, gateway], definition)
    assert any("did not execute live" in problem for problem in not_executed_problems)

    kit_failed = replace(runtime, conformance_kit_passed=False, conformance_kit_result_digest="bad")
    kit_problems = live_parity_problems([kit_failed, gateway], definition)
    assert any("must record a passing conformance kit result" in problem for problem in kit_problems)

    wrong_workload = replace(runtime, workload_digest="sha256:" + "0" * 64)
    workload_problems = live_parity_problems([wrong_workload, gateway], definition)
    assert any("does not match the canonical workload" in problem for problem in workload_problems)

    same_binding = replace(runtime, second_identifier=runtime.reference_identifier, second_digest=runtime.reference_digest)
    same_binding_problems = live_parity_problems([same_binding, gateway], definition)
    assert any("distinct second binding identity and digest" in problem for problem in same_binding_problems)

    unnamed = replace(runtime, live_target=" ", live_target_kind=" ", limitation=" ")
    unnamed_problems = live_parity_problems([unnamed, gateway], definition)
    assert any("must record its live target" in problem for problem in unnamed_problems)
    assert any("must state its live-target limitation" in problem for problem in unnamed_problems)

    wrong_seam = replace(runtime, seam="mystery")
    wrong_seam_problems = live_parity_problems([wrong_seam, gateway], definition)
    assert any("names unknown seam" in problem for problem in wrong_seam_problems)

    wrong_port = replace(runtime, port="model_endpoint")
    wrong_port_problems = live_parity_problems([wrong_port, gateway], definition)
    assert any("must use port 'agent_runtime'" in problem for problem in wrong_port_problems)

    wrong_second = replace(runtime, second_identifier="other-binding")
    wrong_second_problems = live_parity_problems([wrong_second, gateway], definition)
    assert any("must record the real second binding" in problem for problem in wrong_second_problems)

    undeclared_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(definition.live_parity[0],),
        negative_controls=definition.negative_controls,
    )
    undeclared_problems = live_parity_problems(results, undeclared_definition)
    assert any("is not declared in the matrix definition" in problem for problem in undeclared_problems)


def test_captured_wire_result_problems_rejects_live_claim_and_bad_replay_records() -> None:
    wire_results = _wire_results()
    tracker = next(result for result in wire_results if result.binding == "linear")
    others = [result for result in wire_results if result.binding != "linear"]

    live_claim = replace(tracker, live_parity_claimed=True)
    live_claim_problems = captured_wire_result_problems([live_claim, *others])
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in live_claim_problems)

    load_bearing = replace(tracker, port="agent_runtime")
    load_bearing_problems = captured_wire_result_problems([load_bearing, *others])
    assert any("only recorded for low-risk ports" in problem for problem in load_bearing_problems)

    bad_provenance = replace(tracker, provenance_kind="live_provider_capture")
    provenance_problems = captured_wire_result_problems([bad_provenance, *others])
    assert any("synthetic reference wire fixture provenance" in problem for problem in provenance_problems)

    bad_counts = replace(tracker, fixture_count=0, replayed=0, matched=0)
    count_problems = captured_wire_result_problems([bad_counts, *others])
    assert any("must replay and match every fixture" in problem for problem in count_problems)

    non_deterministic = replace(tracker, deterministic=False)
    deterministic_problems = captured_wire_result_problems([non_deterministic, *others])
    assert any("must be deterministic" in problem for problem in deterministic_problems)

    bad_digest = replace(tracker, results_digest="not-a-digest")
    digest_problems = captured_wire_result_problems([bad_digest, *others])
    assert any("must record a results digest" in problem for problem in digest_problems)

    duplicate_problems = captured_wire_result_problems([tracker, tracker, *others])
    assert any("declare 'tracker'/'linear' more than once" in problem for problem in duplicate_problems)

    missing_problems = captured_wire_result_problems([result for result in wire_results if result.port != "tracker"])
    assert any("missing the low-risk port 'tracker'" in problem for problem in missing_problems)


def test_meta_check_rejects_recorded_evidence_claiming_low_risk_live_parity() -> None:
    definition = load_definition()
    manifest = load_manifest()
    matrix = build_matrix(definition, manifest)
    results = _live_results()
    wire_results = _wire_results()
    runtime = next(result for result in results if result.seam == "runtime")
    gateway = next(result for result in results if result.seam == "gateway")
    low_risk = replace(runtime, port="tracker")
    tracker_wire = next(result for result in wire_results if result.binding == "linear")
    claimed_wire = replace(tracker_wire, live_parity_claimed=True)

    live_problems = meta_check_problems(
        matrix,
        definition,
        manifest,
        live_parity_results=[low_risk, gateway],
    )
    wire_problems = meta_check_problems(
        matrix,
        definition,
        manifest,
        captured_wire_results=[claimed_wire if result is tracker_wire else result for result in wire_results],
    )

    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in live_problems)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in wire_problems)


def test_live_evidence_block_rendering_extraction_and_drift_checks() -> None:
    results = _live_results()
    wire_results = _wire_results()
    rendered = render_live_evidence_block(results, wire_results)
    docs_text = DOCS_PATH.read_text(encoding="utf-8")

    assert rendered.startswith(LIVE_PARITY_EVIDENCE_BEGIN)
    assert rendered.endswith(LIVE_PARITY_EVIDENCE_END)
    assert "### Live parity execution results" in rendered
    assert "### Low-risk captured-wire fixture replay results" in rendered
    assert "Limitations:" in rendered
    assert extract_live_evidence_block(docs_text) == rendered
    assert not live_evidence_block_problems(docs_text, results, wire_results)

    edited = docs_text.replace(" | matched | ", " | drifted | ", 1)
    assert edited != docs_text
    drift_problems = live_evidence_block_problems(edited, results, wire_results)
    assert any("out of date" in problem for problem in drift_problems)

    missing_problems = live_evidence_block_problems("no live evidence block", results, wire_results)
    assert any("expected exactly one" in problem for problem in missing_problems)

    with pytest.raises(LiveParityError, match="must appear after"):
        extract_live_evidence_block(f"{LIVE_PARITY_EVIDENCE_END}\n{LIVE_PARITY_EVIDENCE_BEGIN}")
    with pytest.raises(LiveParityError, match="expected exactly one"):
        extract_live_evidence_block(f"{LIVE_PARITY_EVIDENCE_BEGIN}\n{LIVE_PARITY_EVIDENCE_BEGIN}\n{LIVE_PARITY_EVIDENCE_END}")


def test_runtime_second_binding_operations_and_fail_closed_paths() -> None:
    binding = LocalInProcessRuntimeBinding()
    manifest = binding.manifest()
    observed = binding.exercise_capabilities()
    assert observed == manifest.supported_capabilities

    created = binding.create_session("unit-session")
    session_id = str(created["session_id"])
    stream_before = binding.stream(session_id)
    assert not stream_before["chunks"]
    executed = binding.execute(session_id, "unit-task")
    assert executed["output"] == "local-runtime:unit-task"
    streamed = binding.stream(session_id)
    assert len(streamed["chunks"]) == 1
    tool = binding.tool_call(session_id, "echo", {"value": 1})
    assert tool["result"] == {"echo": {"value": 1}}
    artifact = binding.artifact_read(session_id, f"{session_id}/output.txt")
    assert artifact["content"] == "local-runtime:unit-task"
    tail = binding.log_tail(session_id)
    assert tail["tail"] == "local-runtime:unit-task\n"
    usage = binding.usage_report(session_id)
    assert usage["calls"] == 1
    assert binding.cancel(session_id)["state"] == "cancelled"
    assert binding.teardown(session_id)["state"] == "torn_down"
    assert binding.teardown("missing-session")["state"] == "torn_down"
    assert binding.replay_wire_fixture().response["output"] == "local-runtime:fixture-task"

    with pytest.raises(SecondBindingError, match="invalid_input"):
        binding.create_session(" ")
    unknown_session = "does-not-exist"
    with pytest.raises(SecondBindingError, match="session_not_found"):
        binding.execute(unknown_session, "task")
    second_session = str(binding.create_session("unit-session-2")["session_id"])
    with pytest.raises(SecondBindingError, match="invalid_input"):
        binding.execute(second_session, " ")
    with pytest.raises(SecondBindingError, match="task_too_long"):
        binding.execute(second_session, "x" * (MAX_TASK_CHARS + 1))
    with pytest.raises(SecondBindingError, match=r"runtime\.timeout"):
        binding.execute(second_session, "task", timeout_seconds=0)
    with pytest.raises(SecondBindingError, match="invalid_input"):
        binding.tool_call(second_session, " ", {})
    with pytest.raises(SecondBindingError, match="tool_denied"):
        binding.tool_call(second_session, "forbidden", {})
    with pytest.raises(SecondBindingError, match="artifact_not_found"):
        binding.artifact_read(second_session, "missing")
    sealed = LocalInProcessRuntimeBinding()
    sealed_session = str(sealed.create_session("sealed")["session_id"])
    sealed.seal()
    with pytest.raises(SecondBindingError, match=r"runtime\.unavailable"):
        sealed.create_session("after-seal")
    with pytest.raises(SecondBindingError, match=r"runtime\.unavailable"):
        sealed.execute(sealed_session, "task")
    with pytest.raises(SecondBindingError, match=r"runtime\.unavailable"):
        sealed.teardown(sealed_session)


def test_gateway_second_binding_http_operations_and_fail_closed_paths() -> None:
    with LocalHttpGatewayBinding() as binding:
        manifest = binding.manifest()
        observed = binding.exercise_capabilities()
        assert observed == manifest.supported_capabilities

        completion = binding.complete("hello")
        assert completion["model"] == LOCAL_GATEWAY_MODEL
        assert completion["content"] == "echo: hello"
        assert binding.stream("hello")["content"] == "echo: hello"
        assert binding.structured("hello")["structured"] == {"echo": "hello"}
        assert binding.embeddings("hello")["embedding"] == [5.0, 1.0]
        assert binding.health()["status"] == "ok"
        assert binding.models() == {"models": [LOCAL_GATEWAY_MODEL]}
        assert binding.usage()["calls"] == 1
        assert binding.replay_wire_fixture().response["status"] == 200

        with pytest.raises(SecondBindingError, match=r"gateway\.invalid_input"):
            binding.complete(" ")
        with pytest.raises(SecondBindingError, match=r"gateway\.prompt_too_long"):
            binding.complete("x" * (MAX_PROMPT_CHARS + 1))
        with pytest.raises(SecondBindingError, match=r"gateway\.policy_denied"):
            binding.complete("hello", model="forbidden-model")
        with pytest.raises(SecondBindingError, match=r"gateway\.timeout"):
            binding.complete("slow", timeout_seconds=0.02, delay_ms=100)
        with pytest.raises(SecondBindingError, match=r"gateway\.invalid_input"):
            binding.embeddings(" ")
        with pytest.raises(SecondBindingError, match=r"gateway\.input_too_long"):
            binding.embeddings("x" * (MAX_PROMPT_CHARS + 1))
        with pytest.raises(SecondBindingError, match=r"gateway\.not_found"):
            binding._request("GET", "/unknown")
        with pytest.raises(SecondBindingError, match=r"gateway\.not_found"):
            binding._request("POST", "/unknown", json_body={})
        assert LocalHttpGatewayBinding._error_code(b"not-json") == "gateway.http_error"
        assert LocalHttpGatewayBinding._error_code(b"\xff") == "gateway.http_error"
        assert LocalHttpGatewayBinding._error_code(b'{"error": {}}') == "gateway.http_error"
        assert LocalHttpGatewayBinding._error_code(b'{"error": {"code": "gateway.policy_denied"}}') == "gateway.policy_denied"
        binding.close()
        binding.close()
        with pytest.raises(SecondBindingError, match=r"gateway\.unavailable"):
            binding.health()


def test_gateway_binding_unavailable_when_closed() -> None:
    binding = LocalHttpGatewayBinding()
    binding.close()

    with pytest.raises(SecondBindingError, match=r"gateway\.unavailable"):
        binding.health()
    with pytest.raises(SecondBindingError, match=r"gateway\.unavailable"):
        binding._request("GET", "/health")


def test_captured_wire_result_with_live_claim_produces_low_risk_problem() -> None:
    result = CapturedWireResult(
        port="rules_projection",
        binding="python-workspace-rules",
        fixture_file="farna.adapters.rules_projection/reference_wire_fixtures.json",
        provenance_kind="synthetic_reference_wire_fixture",
        live_parity_claimed=True,
        fixture_count=1,
        replayed=1,
        matched=1,
        deterministic=True,
        results_digest="sha256:" + "0" * 64,
    )

    problems = captured_wire_result_problems([result])

    assert any("live parity is not allowed for low-risk port 'rules_projection'" in problem for problem in problems)


def test_binding_refusal_outcome_and_second_binding_fault_report_accepted_defects(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = LocalInProcessRuntimeBinding().manifest()
    eligible = SimpleNamespace(eligible=True, refusal_code=None)
    monkeypatch.setattr(live_parity_module, "decide_binding", lambda *_args, **_kwargs: eligible)

    refusal_outcome = live_parity_module._binding_refusal_outcome(manifest)
    accepted = live_parity_module._second_binding_fault(lambda: None)

    assert refusal_outcome.failed_closed is False
    assert accepted.failed_closed is False


def test_live_wire_replay_mapping_exposes_its_live_callables() -> None:
    mapping = live_parity_module._LiveWireReplayMapping({"fixture": lambda: WireReplayResult(request={"a": 1}, response={"b": 2})})

    assert len(mapping) == 1
    assert list(mapping) == ["fixture"]
    result = mapping["fixture"]
    assert result.request == {"a": 1}
    assert result.response == {"b": 2}


def test_runtime_and_gateway_edge_outcomes_fail_closed_on_nondeterministic_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = LocalInProcessRuntimeBinding()
    runtime_outputs = iter([{"run": 1}, {"run": 2}])
    monkeypatch.setattr(runtime, "run_parity_workload", lambda: next(runtime_outputs))
    with pytest.raises(LiveParityError, match="runtime replay of the parity workload was not deterministic"):
        runtime._edge_outcomes()

    gateway = LocalHttpGatewayBinding()
    try:
        gateway_outputs = iter([{"run": 1}, {"run": 2}])
        monkeypatch.setattr(gateway, "run_parity_workload", lambda: next(gateway_outputs))
        with pytest.raises(LiveParityError, match="gateway replay of the parity workload was not deterministic"):
            gateway._edge_outcomes()
    finally:
        gateway.close()


def test_gateway_handler_helpers_cover_fallback_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    assert live_parity_module._gateway_prompt({"messages": [{"content": "hello"}]}) == "hello"
    assert live_parity_module._gateway_prompt({"messages": [{"content": 1}], "prompt": "fallback"}) == "fallback"
    assert live_parity_module._gateway_prompt({"messages": [1], "prompt": "fallback"}) == "fallback"
    assert not live_parity_module._gateway_prompt({"messages": []})
    assert live_parity_module._gateway_prompt({"messages": "not-a-list", "prompt": "fallback"}) == "fallback"
    assert live_parity_module._gateway_prompt({"prompt": "fallback"}) == "fallback"
    assert not live_parity_module._gateway_prompt({})

    handler_cls = live_parity_module._LocalGatewayHandler
    assert handler_cls._completion_response(object(), {})[0] == 400
    assert handler_cls._completion_response(object(), {"messages": [{"content": "x" * (MAX_PROMPT_CHARS + 1)}]})[0] == 400
    assert handler_cls._completion_response(object(), {"model": "forbidden-model", "messages": [{"content": "x"}]})[0] == 403
    assert handler_cls._embeddings_response(object(), {})[0] == 400
    assert handler_cls._embeddings_response(object(), {"input": "x" * (MAX_PROMPT_CHARS + 1)})[0] == 400

    sleeps: list[float] = []
    monkeypatch.setattr(live_parity_module.time, "sleep", sleeps.append)
    handler_cls._maybe_delay(SimpleNamespace(path="/?delay_ms=abc"))
    handler_cls._maybe_delay(SimpleNamespace(path="/?delay_ms=5"))
    assert sleeps == [0.005]

    handler_cls._read_body(
        SimpleNamespace(headers={"Content-Length": "9"}, rfile=io.BytesIO(b"not-json!")),
    )


def test_gateway_handler_write_failures_are_suppressed() -> None:
    class _BrokenPipe:
        def write(self, _data: bytes) -> None:
            raise BrokenPipeError

    class _FakeHandler:
        wfile = _BrokenPipe()

        def __init__(self) -> None:
            self.statuses: list[int] = []

        def send_response(self, status: int) -> None:
            self.statuses.append(status)

        def send_header(self, _name: str, _value: str) -> None:
            return None

        def end_headers(self) -> None:
            return None

    handler = _FakeHandler()
    live_parity_module._LocalGatewayHandler._send_json(handler, 200, {"ok": True})
    live_parity_module._LocalGatewayHandler._send_event_stream(handler, {"choices": [{"message": {"content": "chunk"}}]})
    assert handler.statuses == [200, 200]


def test_gateway_request_maps_connection_failure_to_unavailable() -> None:
    binding = LocalHttpGatewayBinding()
    binding._server.shutdown()
    binding._server.server_close()
    binding._thread.join(timeout=1.0)
    try:
        with pytest.raises(SecondBindingError, match=r"gateway\.unavailable"):
            binding.health()
    finally:
        binding._closed = True


def test_reference_workload_digest_rejects_unknown_seam() -> None:
    with pytest.raises(LiveParityError, match="unknown live parity seam"):
        live_parity_module._reference_workload_digest("mystery")


def test_validated_second_kit_fails_closed_on_draft_and_proof_kit_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    binding = LocalInProcessRuntimeBinding()
    manifest = binding.manifest()
    failing_draft = SimpleNamespace(passed=False, failed_components=(KitComponent.CAPABILITY_PROBE,))
    monkeypatch.setattr(live_parity_module, "run_conformance_kit", lambda _adapter: failing_draft)
    with pytest.raises(LiveParityError, match="failed the conformance kit: capability_probe"):
        live_parity_module._validated_second_kit(binding, lambda _refs: manifest, lambda _manifest: object())

    passing_draft = SimpleNamespace(
        passed=True,
        failed_components=(),
        port=Port.AGENT_RUNTIME,
        contract_version="1.0",
        adapter_digest="sha256:" + "1" * 64,
        kit_contract_version="1.0",
        kit_result_digest="sha256:" + "2" * 64,
    )
    failing_proof = SimpleNamespace(passed=False, failed_components=(KitComponent.CAPTURED_WIRE_FIXTURES,))
    results = iter([passing_draft, failing_proof])
    monkeypatch.setattr(live_parity_module, "run_conformance_kit", lambda _adapter: next(results))
    with pytest.raises(LiveParityError, match="failed the conformance kit with its proof reference: captured_wire_fixtures"):
        live_parity_module._validated_second_kit(binding, lambda _refs: manifest, lambda _manifest: object())


def test_gateway_request_maps_invalid_response_and_http_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BadJsonResponse:
        status = 200

        def read(self) -> bytes:
            return b"not-json"

    class _BadJsonConnection:
        def __init__(self, _host: str, _port: int, timeout: float) -> None:
            self.timeout = timeout

        def request(self, _method: str, _target: str, *, body: bytes | None = None, headers: dict[str, str] | None = None) -> None:
            return None

        def getresponse(self) -> _BadJsonResponse:
            return _BadJsonResponse()

        def close(self) -> None:
            return None

    binding = LocalHttpGatewayBinding()
    try:
        monkeypatch.setattr(live_parity_module.http.client, "HTTPConnection", _BadJsonConnection)
        with pytest.raises(SecondBindingError, match=r"gateway\.invalid_response"):
            binding.health()
    finally:
        binding.close()

    class _HttpErrorConnection(_BadJsonConnection):
        def getresponse(self) -> _BadJsonResponse:
            raise live_parity_module.http.client.HTTPException("bad status line")

    broken = LocalHttpGatewayBinding()
    try:
        monkeypatch.setattr(live_parity_module.http.client, "HTTPConnection", _HttpErrorConnection)
        with pytest.raises(SecondBindingError, match=r"gateway\.unavailable"):
            broken.health()
    finally:
        broken.close()
