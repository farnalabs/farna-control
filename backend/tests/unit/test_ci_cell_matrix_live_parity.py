from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
    CAPTURED_WIRE_BINDINGS,
    LIVE_PARITY_EVIDENCE_BEGIN,
    LIVE_PARITY_EVIDENCE_END,
    LOW_RISK_CAPTURED_WIRE_PORTS,
    LiveParityError,
    captured_wire_result_problems,
    execute_live_parity,
    extract_live_evidence_block,
    live_evidence_block_problems,
    live_parity_evidence_problems,
    live_parity_problems,
    low_risk_captured_wire_results,
    render_live_evidence_block,
)
from farna.composition_root.agent_runtime import AgentRuntimeError, build_agent_runtime_adapter
from farna.core.capability_manifest import Port
from farna.core.capability_manifest.conformance import contract_reference_manifest
from farna.core.conformance_kit.workloads import (
    GATEWAY_SEAM,
    LOCAL_GATEWAY_MODEL,
    RUNTIME_SEAM,
    reference_output_digest,
    reference_workload_output,
    workload_digest,
)
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    GATEWAY_ENDPOINT_BINDING,
)
from farna.reference_bindings import LOCAL_AGENT_RUNTIME_BINDING
from farna.version_manifest import load_manifest

for _parent in Path(__file__).resolve().parents:
    if (_parent / "scripts" / "generate_ci_cell_matrix.py").exists():
        REPO_ROOT = _parent
        break
else:
    raise RuntimeError("Could not find repo root (scripts/generate_ci_cell_matrix.py)")

DOCS_PATH = REPO_ROOT / "docs" / "ci-cell-matrix.md"

pytestmark = pytest.mark.transport_allow_live_http


@pytest.fixture(scope="module")
def definition() -> MatrixDefinition:
    return load_definition()


@pytest.fixture(scope="module")
def live_results(definition: MatrixDefinition):
    return execute_live_parity(definition)


@pytest.fixture(scope="module")
def wire_results():
    return low_risk_captured_wire_results()


def test_live_parity_executes_real_second_bindings_for_runtime_and_gateway(definition, live_results, wire_results) -> None:
    assert not live_parity_evidence_problems(live_results, wire_results, definition)
    assert {result.seam for result in live_results} == set(LIVE_PARITY_SEAMS)
    assert {result.port for result in live_results} == set(LIVE_PARITY_SEAMS.values())
    assert {result.second_identifier for result in live_results} == {
        LOCAL_AGENT_RUNTIME_BINDING,
        DIRECT_PROVIDER_ENDPOINT_BINDING,
        GATEWAY_ENDPOINT_BINDING,
    }
    for result in live_results:
        reference_manifest = contract_reference_manifest(Port(result.port))
        assert result.second_identifier != result.reference_identifier
        assert result.second_digest != result.reference_digest
        assert result.reference_identifier == reference_manifest.adapter.identifier
        assert result.reference_digest == reference_manifest.adapter.digest
        assert result.live_executed is True
        assert result.parity_matched is True
        assert not result.canonical_diff
        assert result.conformance_kit_passed is True
        assert result.conformance_kit_result_digest.startswith("sha256:")
        assert result.second_output_digest == result.reference_output_digest
        assert result.reference_output_digest == reference_output_digest(result.seam)
        assert result.workload_digest == workload_digest(result.seam)
        assert result.limitation
        assert "no external" in result.limitation
    by_binding = {result.second_identifier: result for result in live_results}
    assert by_binding[LOCAL_AGENT_RUNTIME_BINDING].live_target_kind == "local_process_runtime"
    for binding in (DIRECT_PROVIDER_ENDPOINT_BINDING, GATEWAY_ENDPOINT_BINDING):
        gateway_result = by_binding[binding]
        assert gateway_result.live_target_kind == "loopback_http_model_endpoint"
        assert gateway_result.port == Port.MODEL_ENDPOINT.value
    assert LOCAL_GATEWAY_MODEL in str(reference_workload_output(GATEWAY_SEAM))


def test_live_parity_and_captured_wire_results_are_deterministic(definition, live_results, wire_results) -> None:
    assert low_risk_captured_wire_results() == wire_results
    assert execute_live_parity(definition) == live_results


def test_captured_wire_results_cover_low_risk_ports_without_live_parity(wire_results) -> None:
    assert {result.port for result in wire_results} == set(LOW_RISK_CAPTURED_WIRE_PORTS)
    assert {(result.port, result.binding) for result in wire_results} == {(port, binding) for port, bindings in CAPTURED_WIRE_BINDINGS.items() for binding in bindings}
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


def test_execute_live_parity_rejects_a_low_risk_live_parity_claim(definition) -> None:
    def _definition_with(entries: tuple[LiveParityEntry, ...]) -> MatrixDefinition:
        return MatrixDefinition(
            schema_version=definition.schema_version,
            run_paths=definition.run_paths,
            live_parity=entries,
            negative_controls=definition.negative_controls,
        )

    entry = LiveParityEntry(port="tracker", seam="runtime", description="live parity for a low-risk port")
    with pytest.raises(LiveParityError, match="live parity is not allowed for low-risk port 'tracker'"):
        execute_live_parity(_definition_with((entry,)))
    with pytest.raises(LiveParityError, match="is not a load-bearing seam"):
        execute_live_parity(_definition_with((LiveParityEntry(port="agent_runtime", seam="mystery", description="unknown seam"),)))
    with pytest.raises(LiveParityError, match="must use port 'agent_runtime'"):
        execute_live_parity(_definition_with((LiveParityEntry(port="model_endpoint", seam="runtime", description="mismatched port"),)))
    duplicate = LiveParityEntry(port="agent_runtime", seam="runtime", description="duplicate seam")
    with pytest.raises(LiveParityError, match="declared more than once"):
        execute_live_parity(_definition_with((duplicate, duplicate)))
    with pytest.raises(LiveParityError, match="must declare live parity checks"):
        execute_live_parity(_definition_with(()))
    runtime_only = LiveParityEntry(port="agent_runtime", seam="runtime", description="runtime only")
    with pytest.raises(LiveParityError, match="missing: gateway"):
        execute_live_parity(_definition_with((runtime_only,)))


def test_live_parity_problems_rejects_drifted_missing_and_fabricated_results(definition, live_results) -> None:
    runtime = next(result for result in live_results if result.seam == RUNTIME_SEAM)
    gateway_results = [result for result in live_results if result.seam == GATEWAY_SEAM]
    gateway = gateway_results[0]

    drifted = replace(runtime, canonical_diff=("output: expected 'a', got 'b'",), parity_matched=False)
    drifted_problems = live_parity_problems([drifted, *gateway_results], definition)
    assert any("live parity drifted" in problem for problem in drifted_problems)

    low_risk = replace(runtime, port="tracker")
    low_risk_problems = live_parity_problems([low_risk, *gateway_results], definition)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in low_risk_problems)

    missing_problems = live_parity_problems([runtime], definition)
    assert any("missing the execution for seam 'gateway' binding 'direct-provider-endpoint'" in problem for problem in missing_problems)
    assert any("missing the execution for seam 'gateway' binding 'external-gateway-endpoint'" in problem for problem in missing_problems)

    duplicate_problems = live_parity_problems([runtime, runtime, *gateway_results], definition)
    assert any("declare seam 'runtime' binding 'local-process-runtime' more than once" in problem for problem in duplicate_problems)

    not_executed = replace(runtime, live_executed=False)
    assert any("did not execute live" in problem for problem in live_parity_problems([not_executed, *gateway_results], definition))

    kit_failed = replace(runtime, conformance_kit_passed=False, conformance_kit_result_digest="bad")
    assert any("must record a passing conformance kit result" in problem for problem in live_parity_problems([kit_failed, *gateway_results], definition))

    wrong_workload = replace(runtime, workload_digest="sha256:" + "0" * 64)
    assert any("does not match the canonical workload" in problem for problem in live_parity_problems([wrong_workload, *gateway_results], definition))

    same_binding = replace(runtime, second_identifier=runtime.reference_identifier, second_digest=runtime.reference_digest)
    assert any("distinct second binding identity and digest" in problem for problem in live_parity_problems([same_binding, *gateway_results], definition))

    unnamed = replace(runtime, live_target=" ", live_target_kind=" ", limitation=" ")
    unnamed_problems = live_parity_problems([unnamed, *gateway_results], definition)
    assert any("must record its live target" in problem for problem in unnamed_problems)
    assert any("must state its live-target limitation" in problem for problem in unnamed_problems)

    fake_kind = replace(runtime, live_target_kind="contract_reference_fixture")
    assert any("must record live target kind" in problem for problem in live_parity_problems([fake_kind, *gateway_results], definition))
    fake_target = replace(runtime, live_target="somewhere else")
    assert any("must record its expected live target" in problem for problem in live_parity_problems([fake_target, *gateway_results], definition))
    fake_limitation = replace(runtime, limitation="none")
    assert any("must state its live-target limitation" in problem for problem in live_parity_problems([fake_limitation, *gateway_results], definition))

    wrong_seam = replace(runtime, seam="mystery")
    assert any("names unknown seam" in problem for problem in live_parity_problems([wrong_seam, *gateway_results], definition))

    wrong_port = replace(runtime, port=Port.MODEL_ENDPOINT.value)
    assert any("must use port 'agent_runtime'" in problem for problem in live_parity_problems([wrong_port, *gateway_results], definition))

    wrong_second = replace(runtime, second_identifier="other-binding")
    assert any("must record the real second binding" in problem for problem in live_parity_problems([wrong_second, *gateway_results], definition))

    bad_reference = replace(runtime, reference_identifier="contract-reference:forged", reference_digest="sha256:" + "9" * 64)
    bad_reference_problems = live_parity_problems([bad_reference, *gateway_results], definition)
    assert any("must record the contract-reference identifier" in problem for problem in bad_reference_problems)
    assert any("must record the contract-reference digest" in problem for problem in bad_reference_problems)

    bad_reference_output = replace(runtime, reference_output_digest="sha256:" + "1" * 64)
    assert any("reference output digest does not match" in problem for problem in live_parity_problems([bad_reference_output, *gateway_results], definition))

    bad_reference_format = replace(runtime, reference_output_digest="sha256:xyz")
    assert any("reference output digest is not a sha256 digest" in problem for problem in live_parity_problems([bad_reference_format, *gateway_results], definition))

    bad_kit_format = replace(runtime, conformance_kit_result_digest="sha256:xyz")
    assert any("must record a passing conformance kit result" in problem for problem in live_parity_problems([bad_kit_format, *gateway_results], definition))

    forged_kit_digest = replace(runtime, conformance_kit_result_digest="sha256:" + "a" * 64)
    forged_gateway_digest = replace(gateway, conformance_kit_result_digest="sha256:" + "b" * 64)
    forged_kit_problems = live_parity_problems([forged_kit_digest, forged_gateway_digest, gateway_results[1]], definition)
    assert any("must record the passing conformance kit result digest for the second binding" in problem for problem in forged_kit_problems)

    bad_second_digest = replace(runtime, second_digest="sha256:" + "3" * 64)
    assert any("must record the second binding digest" in problem for problem in live_parity_problems([bad_second_digest, *gateway_results], definition))

    bad_digest_format = replace(runtime, second_output_digest="sha256:xyz")
    assert any("second output digest is not a sha256 digest" in problem for problem in live_parity_problems([bad_digest_format, *gateway_results], definition))

    bad_workload_id = replace(runtime, workload_id="wrong-workload")
    assert any("must record the canonical workload id" in problem for problem in live_parity_problems([bad_workload_id, *gateway_results], definition))

    low_risk_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(*definition.live_parity, LiveParityEntry(port="tracker", seam="runtime", description="low-risk entry")),
        negative_controls=definition.negative_controls,
    )
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in live_parity_problems(live_results, low_risk_definition))

    bad_second_output = replace(runtime, second_output_digest="sha256:" + "2" * 64)
    assert any("second output digest does not match" in problem for problem in live_parity_problems([bad_second_output, *gateway_results], definition))

    undeclared_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(definition.live_parity[0],),
        negative_controls=definition.negative_controls,
    )
    undeclared_problems = live_parity_problems(live_results, undeclared_definition)
    assert any("is not declared in the matrix definition" in problem for problem in undeclared_problems)
    assert any("missing: gateway" in problem for problem in undeclared_problems)


def test_captured_wire_result_problems_rejects_live_claim_and_bad_replay_records(wire_results) -> None:
    tracker = next(result for result in wire_results if result.binding == "linear")
    others = [result for result in wire_results if result.binding != "linear"]

    live_claim = replace(tracker, live_parity_claimed=True)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in captured_wire_result_problems([live_claim, *others]))

    load_bearing = replace(tracker, port="agent_runtime")
    assert any("only recorded for low-risk ports" in problem for problem in captured_wire_result_problems([load_bearing, *others]))

    unknown_binding = replace(tracker, binding="bogus")
    unknown_binding_problems = captured_wire_result_problems([unknown_binding, *others])
    assert any("names unknown binding 'bogus'" in problem for problem in unknown_binding_problems)
    assert any("missing the low-risk binding 'tracker'/'linear'" in problem for problem in unknown_binding_problems)

    bad_provenance = replace(tracker, provenance_kind="live_provider_capture")
    assert any("synthetic reference wire fixture provenance" in problem for problem in captured_wire_result_problems([bad_provenance, *others]))

    bad_file = replace(tracker, fixture_file=" ")
    assert any("must record its committed fixture file" in problem for problem in captured_wire_result_problems([bad_file, *others]))

    bad_counts = replace(tracker, fixture_count=0, replayed=0, matched=0)
    assert any("must replay and match every fixture" in problem for problem in captured_wire_result_problems([bad_counts, *others]))

    non_deterministic = replace(tracker, deterministic=False)
    assert any("must be deterministic" in problem for problem in captured_wire_result_problems([non_deterministic, *others]))

    bad_digest = replace(tracker, results_digest="not-a-digest")
    assert any("must record a results digest" in problem for problem in captured_wire_result_problems([bad_digest, *others]))

    forged_file = replace(tracker, fixture_file="farna.adapters.tracker/forged.json")
    assert any("must record its committed fixture file" in problem for problem in captured_wire_result_problems([forged_file, *others]))

    forged_count = replace(tracker, fixture_count=1, replayed=1, matched=1)
    assert any("must record the committed fixture count 5" in problem for problem in captured_wire_result_problems([forged_count, *others]))

    forged_digest = replace(tracker, results_digest="sha256:" + "0" * 64)
    assert any("results digest does not match the committed fixture replay" in problem for problem in captured_wire_result_problems([forged_digest, *others]))

    duplicate_problems = captured_wire_result_problems([tracker, tracker, *others])
    assert any("declare 'tracker'/'linear' more than once" in problem for problem in duplicate_problems)

    missing_port_problems = captured_wire_result_problems([result for result in wire_results if result.port != "tracker"])
    assert any("missing the low-risk port 'tracker'" in problem for problem in missing_port_problems)

    missing_jira = next(result for result in wire_results if result.binding == "jira")
    missing_jira_problems = captured_wire_result_problems([result for result in wire_results if result is not missing_jira])
    assert any("missing the low-risk binding 'tracker'/'jira'" in problem for problem in missing_jira_problems)


def test_captured_wire_result_problems_rejects_missing_or_unreadable_fixture_set(monkeypatch: pytest.MonkeyPatch, wire_results) -> None:
    from farna.composition_root import conformance_wire_replay as replay_module

    tracker = next(result for result in wire_results if result.binding == "linear")
    others = [result for result in wire_results if result.binding != "linear"]

    monkeypatch.setattr(replay_module, "low_risk_fixture_spec", lambda _port, _binding: None)
    missing_spec_problems = captured_wire_result_problems([tracker, *others])
    assert any("has no committed fixture set" in problem for problem in missing_spec_problems)
    monkeypatch.undo()

    def _unreadable(_package: str, _filename: str) -> Any:
        raise replay_module.WireReplayError("bad committed fixture file")

    monkeypatch.setattr(replay_module, "load_fixture_set", _unreadable)
    unreadable_problems = captured_wire_result_problems([tracker, *others])
    assert any("has an unreadable committed fixture set" in problem for problem in unreadable_problems)


def test_meta_check_rejects_recorded_evidence_claiming_low_risk_live_parity(definition, live_results, wire_results) -> None:
    manifest = load_manifest()
    matrix = build_matrix(definition, manifest)
    runtime = next(result for result in live_results if result.seam == RUNTIME_SEAM)
    gateway_results = [result for result in live_results if result.seam == GATEWAY_SEAM]
    low_risk = replace(runtime, port="tracker")
    tracker_wire = next(result for result in wire_results if result.binding == "linear")
    claimed_wire = replace(tracker_wire, live_parity_claimed=True)

    live_problems = meta_check_problems(matrix, definition, manifest, live_parity_results=[low_risk, *gateway_results])
    wire_problems = meta_check_problems(
        matrix,
        definition,
        manifest,
        captured_wire_results=[claimed_wire if result is tracker_wire else result for result in wire_results],
    )

    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in live_problems)
    assert any("live parity is not allowed for low-risk port 'tracker'" in problem for problem in wire_problems)


def test_live_evidence_block_rendering_extraction_and_drift_checks(definition, live_results, wire_results) -> None:
    rendered = render_live_evidence_block(live_results, wire_results)
    docs_text = DOCS_PATH.read_text(encoding="utf-8")

    assert rendered.startswith(LIVE_PARITY_EVIDENCE_BEGIN)
    assert rendered.endswith(LIVE_PARITY_EVIDENCE_END)
    assert "### Live parity execution results" in rendered
    assert "### Low-risk captured-wire fixture replay results" in rendered
    assert "Limitations:" in rendered
    assert extract_live_evidence_block(docs_text) == rendered
    assert not live_evidence_block_problems(docs_text, live_results, wire_results)

    edited = docs_text.replace(" | matched | ", " | drifted | ", 1)
    assert edited != docs_text
    assert any("out of date" in problem for problem in live_evidence_block_problems(edited, live_results, wire_results))

    missing_problems = live_evidence_block_problems("no live evidence block", live_results, wire_results)
    assert any("expected exactly one" in problem for problem in missing_problems)

    with pytest.raises(LiveParityError, match="must appear after"):
        extract_live_evidence_block(f"{LIVE_PARITY_EVIDENCE_END}\n{LIVE_PARITY_EVIDENCE_BEGIN}")
    with pytest.raises(LiveParityError, match="expected exactly one"):
        extract_live_evidence_block(f"{LIVE_PARITY_EVIDENCE_BEGIN}\n{LIVE_PARITY_EVIDENCE_BEGIN}\n{LIVE_PARITY_EVIDENCE_END}")

    drifted = replace(live_results[0], parity_matched=False, canonical_diff=("output: expected 'a', got 'b'",), conformance_kit_passed=False)
    failure_render = render_live_evidence_block([drifted, live_results[1]], wire_results)
    assert " | drifted | " in failure_render
    assert "output: expected 'a', got 'b'" in failure_render
    assert "failed (" in failure_render


def test_build_live_result_detects_a_drifted_second_binding_output(definition, live_results, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = next(result for result in live_results if result.seam == RUNTIME_SEAM)
    gateway_results = [result for result in live_results if result.seam == GATEWAY_SEAM]

    runtime_wrong = {**reference_workload_output(RUNTIME_SEAM), "output": "wrong-output"}
    monkeypatch.setattr(live_parity_module, "_runtime_workload_output", lambda _adapter: runtime_wrong)
    drifted_runtime = live_parity_module._execute_runtime_seam()
    assert drifted_runtime.parity_matched is False
    assert drifted_runtime.canonical_diff
    assert drifted_runtime.second_output_digest != drifted_runtime.reference_output_digest
    assert any("live parity drifted" in problem for problem in live_parity_problems([drifted_runtime, *gateway_results], definition))

    monkeypatch.undo()
    gateway_wrong = {**reference_workload_output(GATEWAY_SEAM), "completion": {"model": LOCAL_GATEWAY_MODEL, "content": "wrong", "usage": {}}}
    monkeypatch.setattr(live_parity_module, "_gateway_workload_output", lambda _adapter: gateway_wrong)
    drifted_gateway = live_parity_module._execute_gateway_seam(DIRECT_PROVIDER_ENDPOINT_BINDING)
    assert drifted_gateway.parity_matched is False
    assert drifted_gateway.canonical_diff
    assert any("live parity drifted" in problem for problem in live_parity_problems([runtime, drifted_gateway, gateway_results[1]], definition))


def test_live_wire_replay_mapping_exposes_its_live_callables() -> None:
    calls = {"count": 0}

    def _replay():
        calls["count"] += 1
        return live_parity_module.WireReplayResult(request={"a": calls["count"]}, response={"b": calls["count"]})

    mapping = live_parity_module._LiveWireReplayMapping({"fixture": _replay})

    assert len(mapping) == 1
    assert list(mapping) == ["fixture"]
    first = mapping["fixture"]
    second = mapping["fixture"]
    assert first.request == {"a": 1}
    assert second.response == {"b": 2}
    assert calls["count"] == 2


def test_binding_refusal_outcome_and_named_fault_report_accepted_defects(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = build_agent_runtime_adapter().manifest()
    eligible = SimpleNamespace(eligible=True, refusal_code=None)
    monkeypatch.setattr(live_parity_module, "decide_binding", lambda *_args, **_kwargs: eligible)

    refusal_outcome = live_parity_module._binding_refusal_outcome(manifest)
    accepted = live_parity_module._named_fault(lambda: None, (AgentRuntimeError,))

    assert refusal_outcome.failed_closed is False
    assert accepted.failed_closed is False


def test_validated_second_kit_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeAdapter:
        adapter_identity = "fake-binding"

        def manifest(self):
            return build_agent_runtime_adapter().manifest()

    failing = SimpleNamespace(passed=False, failed_components=(SimpleNamespace(value="capability_probe"),))
    monkeypatch.setattr(live_parity_module, "run_conformance_kit", lambda _adapter: failing)

    with pytest.raises(LiveParityError, match="failed the conformance kit: capability_probe"):
        live_parity_module._validated_second_kit(_FakeAdapter(), lambda _adapter, _manifest: object())


def test_runtime_workload_output_rejects_stream_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = build_agent_runtime_adapter()
    monkeypatch.setattr(adapter, "stream", lambda _session_id: {"chunks": []})
    with pytest.raises(LiveParityError, match="stream output"):
        live_parity_module._runtime_workload_output(adapter)
    monkeypatch.setattr(adapter, "stream", lambda _session_id: {"chunks": [{"data": "wrong"}]})
    with pytest.raises(LiveParityError, match="stream output"):
        live_parity_module._runtime_workload_output(adapter)


def test_adapter_under_test_rejects_nondeterministic_workload_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.ci_cell_matrix.live_parity import LocalModelEndpointTarget, _gateway_adapter_under_test, _runtime_adapter_under_test

    runtime_adapter = build_agent_runtime_adapter()
    runtime_manifest = runtime_adapter.manifest()
    runtime_outputs = iter([{"run": 1}, {"run": 2}])
    monkeypatch.setattr(live_parity_module, "_runtime_workload_output", lambda _adapter: next(runtime_outputs))
    with pytest.raises(LiveParityError, match="runtime replay of the parity workload was not deterministic"):
        _runtime_adapter_under_test(runtime_adapter, runtime_manifest)

    monkeypatch.undo()
    from farna.composition_root.model_endpoint import build_model_endpoint_adapter

    with LocalModelEndpointTarget() as target:
        gateway_adapter = build_model_endpoint_adapter(target.base_url)
        gateway_manifest = gateway_adapter.manifest()
        gateway_outputs = iter([{"run": 1}, {"run": 2}])
        monkeypatch.setattr(live_parity_module, "_gateway_workload_output", lambda _adapter: next(gateway_outputs))
        with pytest.raises(LiveParityError, match="gateway adapter idempotent replay of the parity workload returned different outputs"):
            _gateway_adapter_under_test(gateway_adapter, gateway_manifest, target)


def test_seams_raise_when_conformance_kit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    failed = SimpleNamespace(passed=False, failed_components=(SimpleNamespace(value="capability_probe"),))
    monkeypatch.setattr(live_parity_module, "run_conformance_kit", lambda _adapter: failed)
    with pytest.raises(LiveParityError, match="failed the conformance kit"):
        live_parity_module._execute_runtime_seam()
    with pytest.raises(LiveParityError, match="failed the conformance kit"):
        live_parity_module._execute_gateway_seam()


def test_runtime_live_result_records_the_actual_conformance_kit_digest() -> None:
    from farna.core.conformance_kit import run_conformance_kit

    result = live_parity_module._execute_runtime_seam()
    adapter = build_agent_runtime_adapter()
    kit_result = run_conformance_kit(live_parity_module._runtime_adapter_under_test(adapter, adapter.manifest()))
    assert kit_result.passed is True
    assert result.conformance_kit_result_digest == kit_result.kit_result_digest


def test_reference_workloads_reject_unknown_seam() -> None:
    from farna.core.conformance_kit.workloads import ReferenceWorkloadError, reference_workload_output, workload_input

    with pytest.raises(ReferenceWorkloadError):
        workload_input("mystery")
    with pytest.raises(ReferenceWorkloadError):
        reference_workload_output("mystery")


def test_live_parity_problems_validates_definition_entries(definition, live_results) -> None:
    gateway_entry = next(entry for entry in definition.live_parity if entry.seam == GATEWAY_SEAM)
    unknown_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(LiveParityEntry(port="agent_runtime", seam="mystery", description="unknown seam"), gateway_entry),
        negative_controls=definition.negative_controls,
    )
    unknown_problems = live_parity_problems(live_results, unknown_definition)
    assert any("is not a load-bearing seam" in problem for problem in unknown_problems)

    mismatched_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(LiveParityEntry(port="model_endpoint", seam="runtime", description="mismatched port"), gateway_entry),
        negative_controls=definition.negative_controls,
    )
    mismatched_problems = live_parity_problems(live_results, mismatched_definition)
    assert any("must use port 'agent_runtime'" in problem for problem in mismatched_problems)

    duplicate_definition = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(next(entry for entry in definition.live_parity if entry.seam == RUNTIME_SEAM), next(entry for entry in definition.live_parity if entry.seam == RUNTIME_SEAM), gateway_entry),
        negative_controls=definition.negative_controls,
    )
    duplicate_problems = live_parity_problems(live_results, duplicate_definition)
    assert any("is declared more than once" in problem for problem in duplicate_problems)


def test_gateway_parity_workload_executes_two_live_completions() -> None:
    from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget

    with LocalModelEndpointTarget() as target:
        before = int(target.usage_snapshot()["calls"])
        output = live_parity_module._gateway_parity_workload(target)
        after = int(target.usage_snapshot()["calls"])
    assert after - before == 2
    assert output == reference_workload_output(GATEWAY_SEAM)


def test_gateway_parity_workload_rejects_nondeterministic_live_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = iter(
        [
            reference_workload_output(GATEWAY_SEAM),
            {**reference_workload_output(GATEWAY_SEAM), "workload": "drifted"},
        ]
    )
    monkeypatch.setattr(live_parity_module, "_gateway_workload_output", lambda _adapter: next(outputs))
    with pytest.raises(LiveParityError, match="gateway live execution of the parity workload was not deterministic"):
        live_parity_module._gateway_parity_workload(SimpleNamespace(base_url="http://127.0.0.1:1"))


@pytest.mark.parametrize("binding", [DIRECT_PROVIDER_ENDPOINT_BINDING, GATEWAY_ENDPOINT_BINDING])
def test_gateway_live_result_records_the_actual_conformance_kit_digest(live_results, binding: str) -> None:
    from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget
    from farna.core.conformance_kit import run_conformance_kit

    gateway_result = next(result for result in live_results if result.second_identifier == binding)
    with LocalModelEndpointTarget() as target:
        adapter = live_parity_module._profile_adapter_for_binding(binding, target.base_url)
        kit_result = run_conformance_kit(live_parity_module._gateway_adapter_under_test(adapter, adapter.manifest(), target))
    assert kit_result.passed is True
    assert gateway_result.conformance_kit_result_digest == kit_result.kit_result_digest


def test_gateway_adapter_under_test_measures_live_external_writes() -> None:
    from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget
    from farna.composition_root.model_endpoint import build_model_endpoint_adapter
    from farna.core.conformance_kit import EdgeScenario

    with LocalModelEndpointTarget() as target:
        adapter = build_model_endpoint_adapter(target.base_url)
        adapter_under_test = live_parity_module._gateway_adapter_under_test(adapter, adapter.manifest(), target)
    assert adapter_under_test.edge_outcome(EdgeScenario.EMPTY_INPUT).external_writes == 0
    assert adapter_under_test.edge_outcome(EdgeScenario.BOUNDARY_SIZE).external_writes == 1
    assert adapter_under_test.edge_outcome(EdgeScenario.DUPLICATE_TRIGGER).external_writes == 1
    assert adapter_under_test.edge_outcome(EdgeScenario.RETRY).external_writes == 1
    assert adapter_under_test.edge_outcome(EdgeScenario.REPLAY).external_writes == 1


def test_gateway_workload_output_executes_the_live_http_adapter() -> None:
    from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget
    from farna.composition_root.model_endpoint import build_model_endpoint_adapter

    with LocalModelEndpointTarget() as target:
        adapter = build_model_endpoint_adapter(target.base_url)
        before = int(target.usage_snapshot()["calls"])
        output = live_parity_module._gateway_workload_output(adapter)
        after = int(target.usage_snapshot()["calls"])
    assert after - before == 1
    assert output == reference_workload_output(GATEWAY_SEAM)


def test_contract_reference_bindings_execute_canonical_workloads(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.conformance_kit.workloads import (
        ContractReferenceGatewayBinding,
        ContractReferenceRuntimeBinding,
        ReferenceWorkloadError,
    )

    runtime_binding = ContractReferenceRuntimeBinding()
    session_id = str(runtime_binding.create_session("probe")["session_id"])
    assert not runtime_binding.stream(session_id)
    assert runtime_binding.execute_canonical_workload() == {
        "workload": "runtime-governed-step-v1",
        "exit": 0,
        "output": "parity-task",
        "artifact": "parity-task",
        "log_tail": "parity-task",
        "usage": {"calls": 1, "tokens": 0},
        "state": "torn_down",
    }
    monkeypatch.setattr(runtime_binding, "stream", lambda _session_id: [{"data": "wrong"}])
    with pytest.raises(ReferenceWorkloadError, match="stream did not match its execution"):
        runtime_binding.execute_canonical_workload()
    gateway_binding = ContractReferenceGatewayBinding()
    import hashlib

    expected_content = f"local-completion:{hashlib.sha256(f'{LOCAL_GATEWAY_MODEL}:parity prompt'.encode()).hexdigest()[:16]}"
    assert gateway_binding.execute_canonical_workload() == {
        "workload": "gateway-completion-v1",
        "completion": {
            "model": LOCAL_GATEWAY_MODEL,
            "content": expected_content,
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        },
        "health": {"status": "ok", "model": LOCAL_GATEWAY_MODEL},
        "models": {"models": [LOCAL_GATEWAY_MODEL]},
    }
    assert gateway_binding.health() == {"status": "ok", "model": LOCAL_GATEWAY_MODEL}
    assert gateway_binding.models() == {"models": [LOCAL_GATEWAY_MODEL]}
    with pytest.raises(ReferenceWorkloadError, match="records only the canonical workload prompt"):
        gateway_binding.complete("other prompt")


def test_live_parity_definition_problems_requires_entry_description(definition, live_results) -> None:
    gateway_entry = next(entry for entry in definition.live_parity if entry.seam == GATEWAY_SEAM)
    no_description = MatrixDefinition(
        schema_version=definition.schema_version,
        run_paths=definition.run_paths,
        live_parity=(LiveParityEntry(port="agent_runtime", seam=RUNTIME_SEAM, description=" "), gateway_entry),
        negative_controls=definition.negative_controls,
    )
    problems = live_parity_problems(live_results, no_description)
    assert any("must record a description" in problem for problem in problems)


def test_runtime_seam_executes_a_real_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.adapters.agent_runtime as runtime_module

    real_run = runtime_module.subprocess.run
    calls: list[list[str]] = []

    def _recording_run(argv: list[str], **kwargs: object) -> object:
        calls.append(list(argv))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(runtime_module.subprocess, "run", _recording_run)
    result = live_parity_module._execute_runtime_seam()
    assert calls
    assert result.parity_matched is True


def test_binding_refusal_outcome_rejects_a_manifest_with_no_capabilities() -> None:
    outcome = live_parity_module._binding_refusal_outcome(SimpleNamespace(supported_capabilities=frozenset()))
    assert outcome.failed_closed is True
    assert outcome.error_code == "missing_required_capability"
