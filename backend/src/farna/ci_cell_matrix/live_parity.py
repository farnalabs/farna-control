"""Live parity execution and captured-wire evidence for the CI cell matrix.

Defines the load-bearing runtime and gateway live parity results, the captured-wire
fixture replay results for low-risk ports, evidence validation, and the
deterministic markdown evidence block rendered into docs/ci-cell-matrix.md.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from farna.ci_cell_matrix import LIVE_PARITY_SEAMS, MatrixDefinition, live_parity_definition_problems
from farna.ci_cell_matrix.local_model_gateway import LocalModelEndpointTarget
from farna.ci_cell_matrix.markdown import extract_marked_block, markdown_cell, markdown_table, marked_block_problems
from farna.composition_root.agent_runtime import (
    AGENT_RUNTIME_ARTIFACT_PATH,
    AGENT_RUNTIME_MAX_TASK_CHARS,
    AgentRuntimeError,
    build_agent_runtime_adapter,
)
from farna.composition_root.model_endpoint import (
    MODEL_ENDPOINT_MAX_PROMPT_CHARS,
    ModelEndpointError,
    build_endpoint_profile_adapter,
    build_model_endpoint_adapter,
)
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
)
from farna.core.capability_manifest.conformance import contract_reference_manifest
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    KIT_CONTRACT_VERSION,
    SEEDED_CONFORMANCE_CREDENTIAL,
    AdapterUnderTest,
    ComponentResult,
    ConformanceKitResult,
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
    run_conformance_kit,
)
from farna.core.conformance_kit.workloads import (
    GATEWAY_SEAM,
    LOCAL_GATEWAY_MODEL,
    RUNTIME_SEAM,
    canonical_digest,
    gateway_workload_output,
    reference_output_digest,
    reference_workload_output,
    workload_digest,
    workload_input,
)
from farna.core.controller import decide_binding
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    DIRECT_PROVIDER_PROFILE,
    GATEWAY_ENDPOINT_BINDING,
    GATEWAY_PROFILE,
    profile_for_binding,
)
from farna.ports import (
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    CapabilityProbeResult,
)
from farna.ports import CapabilityManifest as PortCapabilityManifest
from farna.reference_bindings import (
    LOCAL_AGENT_RUNTIME_BINDING,
    low_risk_binding_identifiers,
    named_binding_adapter_digest,
    named_binding_payload,
)

SECOND_BINDING_IDENTITIES: Final[dict[str, tuple[str, ...]]] = {
    RUNTIME_SEAM: (LOCAL_AGENT_RUNTIME_BINDING,),
    GATEWAY_SEAM: (DIRECT_PROVIDER_ENDPOINT_BINDING, GATEWAY_ENDPOINT_BINDING),
}
CAPTURED_WIRE_BINDINGS: Final[dict[str, tuple[str, ...]]] = low_risk_binding_identifiers()
LOW_RISK_CAPTURED_WIRE_PORTS: Final[tuple[str, ...]] = tuple(CAPTURED_WIRE_BINDINGS)
LIVE_PARITY_EVIDENCE_BEGIN: Final[str] = "<!-- ci-cell-matrix-live-parity:begin -->"
LIVE_PARITY_EVIDENCE_END: Final[str] = "<!-- ci-cell-matrix-live-parity:end -->"
_RUNTIME_FIXTURE_NAME: Final[str] = "runtime-session-execute"
_GATEWAY_FIXTURE_NAME: Final[str] = "gateway-chat-completion"
_SLOW_TARGET_DELAY_MS: Final[int] = 200
_SLOW_TARGET_TIMEOUT_SECONDS: Final[float] = 0.02
_DUPLICATE_PROMPT: Final[str] = "duplicate prompt"
_RETRY_PROMPT: Final[str] = "retry prompt"
_RUNTIME_TIMEOUT_SECONDS: Final[float] = 0.000_001
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_LIMITATIONS: Final[dict[str, str]] = {
    RUNTIME_SEAM: "The live target is the local-process runtime binding executing a real subprocess on the local host; no external sandbox, container or external network is exercised.",
    GATEWAY_SEAM: "The live target is a loopback HTTP model-endpoint service started in-process on 127.0.0.1 with an ephemeral port; no external model provider, external network or credential is exercised.",
}

_LIVE_TARGET_KINDS: Final[dict[str, str]] = {
    RUNTIME_SEAM: "local_process_runtime",
    GATEWAY_SEAM: "loopback_http_model_endpoint",
}
_LIVE_TARGETS: Final[dict[str, str]] = {
    RUNTIME_SEAM: "local-process runtime binding executing a real subprocess on the local host",
    GATEWAY_SEAM: "loopback HTTP model-endpoint service started in-process on 127.0.0.1 with an ephemeral port",
}


class LiveParityError(RuntimeError):
    """Live parity execution or evidence validation failure."""


@dataclass(frozen=True, slots=True)
class LiveParityResult:
    """Observed live parity result for one load-bearing seam."""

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
    """Observed captured-wire fixture replay result for one low-risk binding."""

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


class _LiveWireReplayMapping(Mapping[str, WireReplayResult]):
    def __init__(self, replays: Mapping[str, Callable[[], WireReplayResult]]) -> None:
        self._replays = dict(replays)
        self._order = tuple(self._replays)

    def __getitem__(self, key: str) -> WireReplayResult:
        return self._replays[key]()

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)


def _is_digest(value: str) -> bool:
    return bool(_DIGEST_RE.fullmatch(value))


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
                reason="the local binding exposes no billing surface",
            ),
        ),
    )
    return tuple(records)


def _binding_refusal_outcome(manifest: CapabilityManifest) -> FaultOutcome:
    if not manifest.supported_capabilities:
        return FaultOutcome(failed_closed=True, error_code=REFUSAL_MISSING_REQUIRED_CAPABILITY, detail="binding declares no supported capabilities")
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
    decision = decide_binding(
        cast(PortCapabilityManifest, faulted),
        probe,
        required_capabilities=manifest.supported_capabilities,
    )
    if decision.eligible:
        return FaultOutcome(
            failed_closed=False,
            error_code=None,
            detail="binding decision accepted a missing required capability",
        )
    return FaultOutcome(
        failed_closed=True,
        error_code=decision.refusal_code or REFUSAL_MISSING_REQUIRED_CAPABILITY,
        detail=f"missing required capability {dropped!r} refused with {decision.refusal_code!r}",
    )


def _named_fault(operation: Callable[[], object], error_types: tuple[type[BaseException], ...]) -> FaultOutcome:
    try:
        operation()
    except error_types as exc:
        error_code = getattr(exc, "error_code", None)
        return FaultOutcome(failed_closed=True, error_code=str(error_code or type(exc).__name__), detail=str(exc))
    return FaultOutcome(failed_closed=False, error_code=None, detail="binding accepted the injected fault")


def _named_edge_failure(operation: Callable[[], object], error_types: tuple[type[BaseException], ...], accepted_detail: str) -> EdgeOutcome:
    try:
        operation()
    except error_types as exc:
        error_code = getattr(exc, "error_code", None)
        return EdgeOutcome(error_code=str(error_code or type(exc).__name__), external_writes=0, detail=str(exc))
    return EdgeOutcome(error_code=None, external_writes=0, detail=accepted_detail)


def _runtime_timeout_fault(adapter: Any) -> None:
    session_id = str(adapter.create_session("fault-timeout")["session_id"])
    try:
        adapter.execute(session_id, "timeout-task", timeout_seconds=_RUNTIME_TIMEOUT_SECONDS)
    finally:
        adapter.teardown(session_id)


def _runtime_unavailable_fault(adapter: Any) -> None:
    session_id = str(adapter.create_session("fault-unavailable")["session_id"])
    try:
        adapter.execute(session_id, "unavailable-task")
    finally:
        adapter.teardown(session_id)


def _runtime_workload_output(adapter: Any) -> dict[str, Any]:
    inputs = workload_input(RUNTIME_SEAM)
    created = adapter.create_session(str(inputs["workload_key"]))
    session_id = str(created["session_id"])
    try:
        executed = adapter.execute(session_id, str(inputs["task"]))
        artifact = adapter.artifact_read(session_id, AGENT_RUNTIME_ARTIFACT_PATH)
        log = adapter.log_tail(session_id)
        usage = adapter.usage_report(session_id)
        streamed = adapter.stream(session_id)
        if not streamed["chunks"] or streamed["chunks"][0]["data"] != executed["output"]:
            raise LiveParityError("runtime stream output did not match the executed output")
    finally:
        torn = adapter.teardown(session_id)
    return {
        "workload": str(inputs["workload_id"]),
        "exit": executed["exit"],
        "output": executed["output"],
        "artifact": artifact["content"],
        "log_tail": log["tail"],
        "usage": {"calls": usage["calls"], "tokens": usage["tokens"]},
        "state": torn["state"],
    }


def _gateway_workload_output(adapter: Any) -> dict[str, Any]:
    return gateway_workload_output(adapter)


def _endpoint_profile_config(profile: str, base_url: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
    if profile == DIRECT_PROVIDER_PROFILE:
        config: dict[str, Any] = {"profile": DIRECT_PROVIDER_PROFILE, "provider": "openai", "base_url": base_url}
    else:
        config = {"profile": GATEWAY_PROFILE, "base_url": base_url}
    if timeout_seconds is not None:
        config["timeout_seconds"] = timeout_seconds
    return config


def _profile_adapter_for_binding(binding: str, base_url: str, *, timeout_seconds: float | None = None) -> Any:
    return build_endpoint_profile_adapter(profile_for_binding(binding), _endpoint_profile_config(profile_for_binding(binding), base_url, timeout_seconds=timeout_seconds))


def _adapter_for_optional_profile(profile: str | None, base_url: str, *, timeout_seconds: float) -> Any:
    if isinstance(profile, str):
        return build_endpoint_profile_adapter(profile, _endpoint_profile_config(profile, base_url, timeout_seconds=timeout_seconds))
    return build_model_endpoint_adapter(base_url, timeout_seconds=timeout_seconds)


def _gateway_parity_workload(target: LocalModelEndpointTarget, *, binding: str | None = None) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        if binding is None:
            return _gateway_workload_output(build_model_endpoint_adapter(target.base_url))
        return _gateway_workload_output(_profile_adapter_for_binding(binding, target.base_url))

    first = _run()
    second = _run()
    if first != second:
        raise LiveParityError("gateway live execution of the parity workload was not deterministic")
    return second


def _adapter_under_test(
    *,
    adapter: Any,
    manifest: CapabilityManifest,
    observed: frozenset[str],
    fixture_name: str,
    first_fixture: WireReplayResult,
    fault_outcomes: Mapping[FaultScenario, FaultOutcome],
    edge_outcomes: Mapping[EdgeScenario, EdgeOutcome],
) -> AdapterUnderTest:
    return AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(observed)),
        governance_envelope=_governance_envelope(manifest),
        provenance_table=_provenance_table(manifest, observed),
        fault_outcomes=fault_outcomes,
        edge_outcomes=edge_outcomes,
        wire_fixtures=(WireFixture(name=fixture_name, request=dict(first_fixture.request), response=dict(first_fixture.response)),),
        wire_replays=_LiveWireReplayMapping({fixture_name: adapter.replay_wire_fixture}),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(observed)),
    )


def _runtime_adapter_under_test(adapter: Any, manifest: CapabilityManifest) -> AdapterUnderTest:
    observed = adapter.exercise_capabilities()
    first_fixture = adapter.replay_wire_fixture()
    boundary_session = str(adapter.create_session("edge-boundary")["session_id"])
    try:
        boundary = _named_edge_failure(
            lambda: adapter.execute(boundary_session, "x" * AGENT_RUNTIME_MAX_TASK_CHARS),
            (AgentRuntimeError,),
            "boundary runtime task was accepted",
        )
    finally:
        adapter.teardown(boundary_session)
    duplicate_first = str(adapter.create_session("edge-duplicate")["session_id"])
    duplicate_second = str(adapter.create_session("edge-duplicate")["session_id"])
    retry_session = str(adapter.create_session("edge-retry")["session_id"])
    try:
        retry_first = adapter.execute(retry_session, "retry-task")
        retry_second = adapter.execute(retry_session, "retry-task")
    finally:
        adapter.teardown(retry_session)
    replay_first = _runtime_workload_output(adapter)
    replay_second = _runtime_workload_output(adapter)
    if replay_first != replay_second:
        raise LiveParityError("runtime replay of the parity workload was not deterministic")
    empty = _named_edge_failure(
        lambda: adapter.execute(str(adapter.create_session("edge-empty")["session_id"]), ""),
        (AgentRuntimeError,),
        "empty runtime task was accepted",
    )
    unavailable_adapter = build_agent_runtime_adapter(executable="farna-missing-runtime-interpreter")
    fault_outcomes = {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: _binding_refusal_outcome(manifest),
        FaultScenario.ADAPTER_EXCEPTION: _named_fault(lambda: adapter.create_session(""), (AgentRuntimeError,)),
        FaultScenario.TIMEOUT: _named_fault(lambda: _runtime_timeout_fault(adapter), (AgentRuntimeError,)),
        FaultScenario.UNAVAILABLE_MEDIATOR: _named_fault(lambda: _runtime_unavailable_fault(unavailable_adapter), (AgentRuntimeError,)),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _named_fault(
            lambda: adapter.tool_call(str(adapter.create_session("fault-policy")["session_id"]), "forbidden", {}),
            (AgentRuntimeError,),
        ),
    }
    edge_outcomes = {
        EdgeScenario.EMPTY_INPUT: empty,
        EdgeScenario.BOUNDARY_SIZE: boundary,
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=duplicate_first if duplicate_first == duplicate_second else None,
            external_writes=0,
            detail="repeated workload key reused the same deterministic session",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=canonical_digest(retry_first) if retry_first == retry_second else None,
            external_writes=0,
            detail="repeated execution returned the same output",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=canonical_digest(replay_first),
            external_writes=0,
            detail="live replay of the parity workload was deterministic",
        ),
    }
    return _adapter_under_test(
        adapter=adapter,
        manifest=manifest,
        observed=observed,
        fixture_name=_RUNTIME_FIXTURE_NAME,
        first_fixture=first_fixture,
        fault_outcomes=fault_outcomes,
        edge_outcomes=edge_outcomes,
    )


def _gateway_adapter_under_test(adapter: Any, manifest: CapabilityManifest, target: LocalModelEndpointTarget) -> AdapterUnderTest:
    observed = adapter.exercise_capabilities()
    first_fixture = adapter.replay_wire_fixture()
    profile = getattr(adapter, "endpoint_profile", None)
    slow_target = LocalModelEndpointTarget(response_delay_ms=_SLOW_TARGET_DELAY_MS)
    try:
        slow_adapter = _adapter_for_optional_profile(profile, slow_target.base_url, timeout_seconds=_SLOW_TARGET_TIMEOUT_SECONDS)
        timeout_fault = _named_fault(lambda: slow_adapter.complete("slow prompt"), (ModelEndpointError,))
    finally:
        slow_target.close()
    closed_target = LocalModelEndpointTarget()
    closed_url = closed_target.base_url
    closed_target.close()
    unavailable_adapter = _adapter_for_optional_profile(profile, closed_url, timeout_seconds=1.0)

    def _calls() -> int:
        return int(target.usage_snapshot()["calls"])

    def _measured_edge(operation: Callable[[], object], accepted_detail: str) -> EdgeOutcome:
        before = _calls()
        try:
            operation()
        except ModelEndpointError as exc:
            return EdgeOutcome(error_code=exc.error_code, external_writes=_calls() - before, detail=str(exc))
        return EdgeOutcome(error_code=None, external_writes=_calls() - before, detail=accepted_detail)

    boundary = _measured_edge(
        lambda: adapter.complete("x" * MODEL_ENDPOINT_MAX_PROMPT_CHARS),
        "boundary gateway prompt was accepted",
    )
    duplicate_before = _calls()
    duplicate_first = adapter.complete(_DUPLICATE_PROMPT)
    duplicate_second = adapter.complete(_DUPLICATE_PROMPT)
    duplicate_writes = _calls() - duplicate_before
    retry_before = _calls()
    retry_first = adapter.complete(_RETRY_PROMPT)
    retry_second = adapter.complete(_RETRY_PROMPT)
    retry_writes = _calls() - retry_before
    replay_before = _calls()
    replay_first = _gateway_workload_output(adapter)
    replay_second = _gateway_workload_output(adapter)
    replay_writes = _calls() - replay_before
    if replay_first != replay_second:
        raise LiveParityError("gateway adapter idempotent replay of the parity workload returned different outputs")
    fault_outcomes = {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: _binding_refusal_outcome(manifest),
        FaultScenario.ADAPTER_EXCEPTION: _named_fault(lambda: adapter.complete(""), (ModelEndpointError,)),
        FaultScenario.TIMEOUT: timeout_fault,
        FaultScenario.UNAVAILABLE_MEDIATOR: _named_fault(lambda: unavailable_adapter.health(), (ModelEndpointError,)),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _named_fault(
            lambda: adapter.complete("prompt", model="forbidden-model"),
            (ModelEndpointError,),
        ),
    }
    edge_outcomes = {
        EdgeScenario.EMPTY_INPUT: _measured_edge(lambda: adapter.complete(""), "empty gateway prompt was accepted"),
        EdgeScenario.BOUNDARY_SIZE: boundary,
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=canonical_digest({"model": LOCAL_GATEWAY_MODEL, "prompt": _DUPLICATE_PROMPT}) if duplicate_first == duplicate_second else None,
            external_writes=duplicate_writes,
            detail="repeated completion request returned the same response",
        ),
        EdgeScenario.RETRY: EdgeOutcome(
            idempotency_key=canonical_digest({"model": LOCAL_GATEWAY_MODEL, "prompt": _RETRY_PROMPT}) if retry_first == retry_second else None,
            external_writes=retry_writes,
            detail="retried completion request returned the same response",
        ),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=workload_digest(GATEWAY_SEAM),
            external_writes=replay_writes,
            detail="idempotent replay of the parity workload returned the same adapter output",
        ),
    }
    return _adapter_under_test(
        adapter=adapter,
        manifest=manifest,
        observed=observed,
        fixture_name=_GATEWAY_FIXTURE_NAME,
        first_fixture=first_fixture,
        fault_outcomes=fault_outcomes,
        edge_outcomes=edge_outcomes,
    )


def _validated_second_kit(
    adapter: Any,
    adapter_factory: Callable[[Any, CapabilityManifest], AdapterUnderTest],
) -> tuple[CapabilityManifest, str]:
    manifest = adapter.manifest()
    result = run_conformance_kit(adapter_factory(adapter, manifest))
    if not result.passed:
        failed = ", ".join(str(component.value) for component in result.failed_components)
        raise LiveParityError(f"live parity second binding {adapter.adapter_identity!r} failed the conformance kit: {failed}")
    return manifest, result.kit_result_digest


def _build_live_result(
    *,
    seam: str,
    port: str,
    second_manifest: CapabilityManifest,
    kit_result_digest: str,
    reference_output: dict[str, Any],
    second_output: dict[str, Any],
) -> LiveParityResult:
    reference_manifest = contract_reference_manifest(Port(port))
    diff = canonical_diff(reference_output, second_output)
    return LiveParityResult(
        seam=seam,
        port=port,
        reference_identifier=reference_manifest.adapter.identifier,
        reference_digest=reference_manifest.adapter.digest,
        second_identifier=second_manifest.adapter.identifier,
        second_digest=second_manifest.adapter.digest,
        live_target_kind=_LIVE_TARGET_KINDS[seam],
        live_target=_LIVE_TARGETS[seam],
        workload_id=str(workload_input(seam)["workload_id"]),
        workload_digest=workload_digest(seam),
        reference_output_digest=reference_output_digest(seam),
        second_output_digest=canonical_digest(second_output),
        canonical_diff=diff,
        live_executed=True,
        parity_matched=not diff,
        conformance_kit_passed=True,
        conformance_kit_result_digest=kit_result_digest,
        limitation=_LIMITATIONS[seam],
    )


def _execute_runtime_seam() -> LiveParityResult:
    adapter = build_agent_runtime_adapter()
    manifest, kit_digest = _validated_second_kit(adapter, _runtime_adapter_under_test)
    live_output = _runtime_workload_output(adapter)
    return _build_live_result(
        seam=RUNTIME_SEAM,
        port=LIVE_PARITY_SEAMS[RUNTIME_SEAM],
        second_manifest=manifest,
        kit_result_digest=kit_digest,
        reference_output=reference_workload_output(RUNTIME_SEAM),
        second_output=live_output,
    )


def _execute_gateway_seam(binding: str = GATEWAY_ENDPOINT_BINDING) -> LiveParityResult:
    with LocalModelEndpointTarget() as target:
        adapter = _profile_adapter_for_binding(binding, target.base_url)
        manifest, kit_digest = _validated_second_kit(
            adapter,
            lambda resolved_adapter, manifest: _gateway_adapter_under_test(resolved_adapter, manifest, target),
        )
        live_output = _gateway_parity_workload(target, binding=binding)
        return _build_live_result(
            seam=GATEWAY_SEAM,
            port=LIVE_PARITY_SEAMS[GATEWAY_SEAM],
            second_manifest=manifest,
            kit_result_digest=kit_digest,
            reference_output=reference_workload_output(GATEWAY_SEAM),
            second_output=live_output,
        )


def execute_live_parity(definition: MatrixDefinition) -> tuple[LiveParityResult, ...]:
    """Execute each declared live parity seam and return its observed result."""
    problems = live_parity_definition_problems(definition.live_parity)
    if problems:
        raise LiveParityError(problems[0])
    results: list[LiveParityResult] = []
    for entry in definition.live_parity:
        if entry.seam == RUNTIME_SEAM:
            results.append(_execute_runtime_seam())
        else:
            binding = entry.binding or GATEWAY_ENDPOINT_BINDING
            results.append(_execute_gateway_seam(binding))
    return tuple(results)


def _captured_wire_results_digest(
    *,
    port: str,
    binding: str,
    provenance_kind: str,
    observations: Sequence[Mapping[str, Any]],
) -> str:
    return canonical_digest(
        {
            "port": port,
            "binding": binding,
            "provenance": provenance_kind,
            "fixtures": [
                {
                    "name": str(observation.get("name", "")),
                    "request": observation.get("request"),
                    "response": observation.get("response"),
                }
                for observation in observations
            ],
        },
    )


def _expected_second_binding_kit_digest(port: str, identifier: str, adapter_digest: str) -> str:
    manifest = load_capability_manifest(named_binding_payload(Port(port), identifier))
    return ConformanceKitResult(
        kit_contract_version=KIT_CONTRACT_VERSION,
        port=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter.identifier,
        adapter_version=manifest.adapter.version,
        adapter_digest=adapter_digest,
        manifest_digest=manifest.manifest_digest,
        components=tuple(ComponentResult(component=component, passed=True) for component in KIT_COMPONENTS),
        passed=True,
    ).kit_result_digest


def low_risk_captured_wire_results() -> tuple[CapturedWireResult, ...]:
    """Replay every low-risk binding fixture set and return its recorded result."""
    from farna.composition_root.conformance_wire_replay import replay_low_risk_bindings

    results: list[CapturedWireResult] = []
    for replay in replay_low_risk_bindings():
        digest = _captured_wire_results_digest(
            port=replay.port,
            binding=replay.binding,
            provenance_kind=replay.provenance_kind,
            observations=[{"name": observation.name, "request": observation.request, "response": observation.response} for observation in replay.observations],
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


def _live_result_declaration_problems(
    result: LiveParityResult,
    prefix: str,
    expected_port: str,
    expected_identities: tuple[str, ...],
) -> list[str]:
    problems: list[str] = []
    if result.port != expected_port:
        problems.append(f"{prefix} must use port {expected_port!r}, got {result.port!r}")
    if result.second_identifier not in expected_identities:
        expected_label = expected_identities[0] if len(expected_identities) == 1 else ", ".join(expected_identities)
        problems.append(f"{prefix} must record the real second binding {expected_label!r}, got {result.second_identifier!r}")
    else:
        expected_second_digest = named_binding_adapter_digest(Port(expected_port), result.second_identifier)
        if result.second_digest != expected_second_digest:
            problems.append(f"{prefix} must record the second binding digest {expected_second_digest!r}")
        expected_kit_digest = _expected_second_binding_kit_digest(expected_port, result.second_identifier, expected_second_digest)
        if result.conformance_kit_result_digest != expected_kit_digest:
            problems.append(f"{prefix} must record the passing conformance kit result digest for the second binding")
    reference_manifest = contract_reference_manifest(Port(expected_port))
    if result.reference_identifier != reference_manifest.adapter.identifier:
        problems.append(f"{prefix} must record the contract-reference identifier {reference_manifest.adapter.identifier!r}")
    if result.reference_digest != reference_manifest.adapter.digest:
        problems.append(f"{prefix} must record the contract-reference digest {reference_manifest.adapter.digest!r}")
    if result.reference_output_digest != reference_output_digest(result.seam):
        problems.append(f"{prefix} reference output digest does not match the contract-reference workload output")
    expected_workload_id = str(workload_input(result.seam)["workload_id"])
    if result.workload_id != expected_workload_id:
        problems.append(f"{prefix} must record the canonical workload id {expected_workload_id!r}")
    if result.workload_digest != workload_digest(result.seam):
        problems.append(f"{prefix} recorded a workload digest that does not match the canonical workload")
    return problems


def _live_result_digest_problems(result: LiveParityResult, prefix: str) -> list[str]:
    problems: list[str] = []
    if result.second_identifier == result.reference_identifier or result.second_digest == result.reference_digest:
        problems.append(f"{prefix} must record a distinct second binding identity and digest")
    if not _is_digest(result.reference_output_digest):
        problems.append(f"{prefix} reference output digest is not a sha256 digest")
    if not _is_digest(result.second_output_digest):
        problems.append(f"{prefix} second output digest is not a sha256 digest")
    if result.second_output_digest != result.reference_output_digest:
        problems.append(f"{prefix} second output digest does not match the contract-reference workload output digest")
    return problems


def _live_result_target_problems(result: LiveParityResult, prefix: str) -> list[str]:
    problems: list[str] = []
    if not result.live_target.strip() or not result.live_target_kind.strip():
        problems.append(f"{prefix} must record its live target")
    elif result.seam in LIVE_PARITY_SEAMS:
        if result.live_target_kind != _LIVE_TARGET_KINDS[result.seam]:
            problems.append(f"{prefix} must record live target kind {_LIVE_TARGET_KINDS[result.seam]!r}")
        if result.live_target != _LIVE_TARGETS[result.seam]:
            problems.append(f"{prefix} must record its expected live target")
    if not result.limitation.strip() or (result.seam in LIVE_PARITY_SEAMS and result.limitation != _LIMITATIONS[result.seam]):
        problems.append(f"{prefix} must state its live-target limitation")
    return problems


def _live_result_execution_problems(result: LiveParityResult, prefix: str) -> list[str]:
    problems: list[str] = []
    if not result.live_executed:
        problems.append(f"{prefix} did not execute live")
    if result.canonical_diff or not result.parity_matched:
        problems.append(f"{prefix} live parity drifted: {'; '.join(result.canonical_diff) or 'parity not matched'}")
    if not result.conformance_kit_passed or not _is_digest(result.conformance_kit_result_digest):
        problems.append(f"{prefix} must record a passing conformance kit result")
    return problems


def _live_result_problems(result: LiveParityResult) -> list[str]:
    prefix = f"live parity result for seam {result.seam!r}"
    problems: list[str] = []
    if result.port not in LIVE_PARITY_SEAMS.values():
        problems.append(f"live parity is not allowed for low-risk port {result.port!r}")
    if result.seam not in LIVE_PARITY_SEAMS:
        problems.append(f"{prefix} names unknown seam")
    else:
        expected_port = LIVE_PARITY_SEAMS[result.seam]
        expected_identities = SECOND_BINDING_IDENTITIES[result.seam]
        problems.extend(
            _live_result_declaration_problems(
                result,
                prefix,
                expected_port,
                expected_identities,
            )
        )
    problems.extend(_live_result_digest_problems(result, prefix))
    problems.extend(_live_result_target_problems(result, prefix))
    problems.extend(_live_result_execution_problems(result, prefix))
    return problems


def _declared_live_binding(entry: Any) -> str | None:
    if entry.binding is not None:
        return str(entry.binding)
    identities = SECOND_BINDING_IDENTITIES.get(entry.seam)
    if identities is not None and len(identities) == 1:
        return identities[0]
    return None


def live_parity_problems(
    results: Sequence[LiveParityResult],
    definition: MatrixDefinition,
) -> list[str]:
    """Return problems in recorded live parity results against the matrix definition."""
    problems = live_parity_definition_problems(definition.live_parity)
    declared = {(entry.seam, entry.port) for entry in definition.live_parity}
    seen: set[tuple[str, str]] = set()
    for result in results:
        problems.extend(_live_result_problems(result))
        key = (result.seam, result.second_identifier)
        if key in seen:
            problems.append(f"live parity results declare seam {result.seam!r} binding {result.second_identifier!r} more than once")
        seen.add(key)
        if (result.seam, result.port) not in declared and result.port in LIVE_PARITY_SEAMS.values():
            problems.append(f"live parity result for seam {result.seam!r} and port {result.port!r} is not declared in the matrix definition")
    for entry in definition.live_parity:
        expected_binding = _declared_live_binding(entry)
        if expected_binding is None:
            continue
        if (entry.seam, expected_binding) not in seen:
            problems.append(f"live parity results are missing the execution for seam {entry.seam!r} binding {expected_binding!r}")
    return problems


def _captured_wire_metadata_problems(
    result: CapturedWireResult,
    expected_bindings: tuple[str, ...] | None,
    prefix: str,
) -> list[str]:
    from farna.composition_root.conformance_wire_replay import SYNTHETIC_FIXTURE_PROVENANCE_KIND

    problems: list[str] = []
    if expected_bindings is None:
        problems.append(f"captured-wire replay results are only recorded for low-risk ports; got {result.port!r}")
    elif result.binding not in expected_bindings:
        problems.append(f"captured-wire replay result for low-risk port {result.port!r} names unknown binding {result.binding!r}")
    if result.live_parity_claimed:
        problems.append(f"live parity is not allowed for low-risk port {result.port!r}")
    if result.provenance_kind != SYNTHETIC_FIXTURE_PROVENANCE_KIND:
        problems.append(f"{prefix} must record synthetic reference wire fixture provenance")
    if not result.fixture_file.strip() or not result.fixture_file.startswith("farna.adapters."):
        problems.append(f"{prefix} must record its committed fixture file")
    if result.fixture_count <= 0 or result.replayed != result.fixture_count or result.matched != result.fixture_count:
        problems.append(f"{prefix} must replay and match every fixture")
    if not result.deterministic:
        problems.append(f"{prefix} must be deterministic")
    if not _is_digest(result.results_digest):
        problems.append(f"{prefix} must record a results digest")
    return problems


def _captured_wire_fixture_problems(result: CapturedWireResult, prefix: str) -> list[str]:
    from farna.composition_root.conformance_wire_replay import (
        WireReplayError,
        load_fixture_set,
        low_risk_fixture_spec,
    )

    spec = low_risk_fixture_spec(result.port, result.binding)
    if spec is None:
        return [f"{prefix} has no committed fixture set"]
    package, filename = spec
    problems: list[str] = []
    expected_file = f"{package}/{filename}"
    if result.fixture_file != expected_file:
        problems.append(f"{prefix} must record its committed fixture file {expected_file!r}")
    try:
        provenance, records = load_fixture_set(package, filename)
    except WireReplayError as exc:
        problems.append(f"{prefix} has an unreadable committed fixture set: {exc}")
        return problems
    if result.fixture_count != len(records):
        problems.append(f"{prefix} must record the committed fixture count {len(records)}")
    expected_digest = _captured_wire_results_digest(
        port=result.port,
        binding=result.binding,
        provenance_kind=str(provenance.get("kind", "")),
        observations=[{"name": str(record.get("name", "")), "request": record.get("request"), "response": record.get("response")} for record in records],
    )
    if result.results_digest != expected_digest:
        problems.append(f"{prefix} results digest does not match the committed fixture replay")
    return problems


def _captured_wire_result_problems(result: CapturedWireResult) -> list[str]:
    prefix = f"captured-wire replay result for {result.port!r}/{result.binding!r}"
    expected_bindings = CAPTURED_WIRE_BINDINGS.get(result.port)
    problems = _captured_wire_metadata_problems(result, expected_bindings, prefix)
    if _is_digest(result.results_digest) and expected_bindings is not None and result.binding in expected_bindings:
        problems.extend(_captured_wire_fixture_problems(result, prefix))
    return problems


def captured_wire_result_problems(results: Sequence[CapturedWireResult]) -> list[str]:
    """Return problems in recorded captured-wire replay results."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for result in results:
        problems.extend(_captured_wire_result_problems(result))
        key = (result.port, result.binding)
        if key in seen:
            problems.append(f"captured-wire replay results declare {result.port!r}/{result.binding!r} more than once")
        seen.add(key)
    covered_ports = {result.port for result in results}
    for port, bindings in CAPTURED_WIRE_BINDINGS.items():
        if port not in covered_ports:
            problems.append(f"captured-wire replay results are missing the low-risk port {port!r}")
            continue
        problems.extend(f"captured-wire replay results are missing the low-risk binding {port!r}/{binding!r}" for binding in bindings if (port, binding) not in seen)
    return problems


def live_parity_evidence_problems(
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
    definition: MatrixDefinition,
) -> list[str]:
    """Return problems in both live parity and captured-wire evidence."""
    return [*live_parity_problems(live_results, definition), *captured_wire_result_problems(wire_results)]


def _live_parity_table(live_results: Sequence[LiveParityResult]) -> list[str]:
    headers = ["Seam", "Port", "Reference binding", "Second binding", "Live target", "Parity", "Canonical diff", "Response digest", "Conformance kit"]
    rows = [
        [
            markdown_cell(cell)
            for cell in (
                result.seam,
                result.port,
                f"{result.reference_identifier} ({result.reference_digest})",
                f"{result.second_identifier} ({result.second_digest})",
                result.live_target_kind,
                "matched" if result.parity_matched and not result.canonical_diff else "drifted",
                "empty" if not result.canonical_diff else "; ".join(result.canonical_diff),
                result.second_output_digest,
                f"{'passed' if result.conformance_kit_passed else 'failed'} ({result.conformance_kit_result_digest})",
            )
        ]
        for result in live_results
    ]
    return ["### Live parity execution results", "", *markdown_table(headers, rows)]


def _captured_wire_table(wire_results: Sequence[CapturedWireResult]) -> list[str]:
    headers = ["Port", "Binding", "Fixtures", "Replayed", "Deterministic", "Live parity claimed", "Provenance", "Results digest"]
    rows = [
        [
            markdown_cell(cell)
            for cell in (
                result.port,
                result.binding,
                str(result.fixture_count),
                str(result.replayed),
                str(result.deterministic).lower(),
                str(result.live_parity_claimed).lower(),
                result.provenance_kind,
                result.results_digest,
            )
        ]
        for result in wire_results
    ]
    return ["### Low-risk captured-wire fixture replay results", "", *markdown_table(headers, rows)]


def render_live_evidence_block(
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
) -> str:
    """Render the deterministic live parity and captured-wire markdown evidence block."""
    lines: list[str] = [LIVE_PARITY_EVIDENCE_BEGIN, ""]
    lines.extend(_live_parity_table(live_results))
    lines.extend(["", "Limitations:", ""])
    # Two live parity rows can share one seam (the gateway seam records both
    # endpoint-profile bindings against the same live target); its target
    # limitation is stated once.
    seen_limitations: set[tuple[str, str]] = set()
    for result in live_results:
        key = (result.seam, result.limitation)
        if key in seen_limitations:
            continue
        seen_limitations.add(key)
        lines.append(f"- {result.seam}: {result.limitation}")
    lines.append("")
    lines.extend(_captured_wire_table(wire_results))
    lines.extend(
        [
            "",
            "The low-risk replays use explicitly synthetic reference wire fixtures replayed through the real adapters and connectors; no live provider call is made and no live parity is claimed.",
            "",
            LIVE_PARITY_EVIDENCE_END,
        ]
    )
    return "\n".join(lines)


def extract_live_evidence_block(docs_text: str) -> str:
    """Return the marked live parity evidence block from the documentation text."""
    return extract_marked_block(docs_text, LIVE_PARITY_EVIDENCE_BEGIN, LIVE_PARITY_EVIDENCE_END, LiveParityError)


def live_evidence_block_problems(
    docs_text: str,
    live_results: Sequence[LiveParityResult],
    wire_results: Sequence[CapturedWireResult],
) -> list[str]:
    """Return drift problems between the documented evidence block and fresh render."""
    expected = render_live_evidence_block(live_results, wire_results)
    return marked_block_problems(
        docs_text,
        LIVE_PARITY_EVIDENCE_BEGIN,
        LIVE_PARITY_EVIDENCE_END,
        expected,
        "docs/ci-cell-matrix.md live parity and captured-wire evidence block is out of date; regenerate with scripts/generate_ci_cell_matrix.py --write",
        LiveParityError,
    )


__all__ = [
    "CAPTURED_WIRE_BINDINGS",
    "LIVE_PARITY_EVIDENCE_BEGIN",
    "LIVE_PARITY_EVIDENCE_END",
    "LOCAL_GATEWAY_MODEL",
    "LOW_RISK_CAPTURED_WIRE_PORTS",
    "SECOND_BINDING_IDENTITIES",
    "CapturedWireResult",
    "LiveParityError",
    "LiveParityResult",
    "captured_wire_result_problems",
    "execute_live_parity",
    "extract_live_evidence_block",
    "live_evidence_block_problems",
    "live_parity_evidence_problems",
    "live_parity_problems",
    "low_risk_captured_wire_results",
    "render_live_evidence_block",
]
