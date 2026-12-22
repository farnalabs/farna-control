"""Execution-environment conformance projections for the real adapter and a fault-injecting fake.

The real projection derives every component from the real ``RuntimeProviderAdapter``
and its provider: manifest and probe observations come from the adapter itself, the
fault battery exercises the real binding refusal path over faulted provider proxies,
the edge battery exercises real probe and binding calls, and the wire fixtures replay
the actual manifest and probe shapes against contract-derived golden responses. The
fault-injecting fake starts from a conforming fake provider on the same port and then
injects one concrete non-conforming defect per component so the kit must reject those
components.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any, cast

from farna.adapters.execution_environment import RuntimeProviderAdapter
from farna.composition_root import (
    build_execution_environment_adapter,
    execution_environment_capability_manifest,
    require_execution_environment_binding,
)
from farna.core.capability_manifest import (
    CapabilityManifest,
    CapabilityManifestError,
    dump_capability_manifest,
    port_contract,
    run_capability_probe,
)
from farna.core.conformance_kit import (
    SEEDED_CONFORMANCE_CREDENTIAL,
    AdapterUnderTest,
    EdgeOutcome,
    EdgeScenario,
    FaultOutcome,
    FaultScenario,
    FieldProvenance,
    GovernanceEnvelope,
    GovernanceEnvelopeEvent,
    ProvenanceClass,
    WireFixture,
    WireReplayResult,
    contract_reference_envelope,
)
from farna.core.conformance_kit.errors import ConformanceKitError
from farna.core.runtime_provider import ProviderCapabilityUnsupportedError, RuntimeProvider
from farna.core.runtime_provider.local import LocalRuntimeProvider
from farna.ports import BindingRefusedError, CapabilityProbeResult
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)

REAL_ADAPTER_DIGEST = "sha256:" + "1" * 64
FAKE_ADAPTER_DIGEST = "sha256:" + "2" * 64
REAL_ADAPTER_VERSION = "1"
FAKE_PROVIDER_ID = "fault-injecting-fake"

_EXPECTED_REQUIRED_CAPABILITIES: tuple[str, ...] = (
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)
_EXPECTED_OPTIONAL_CAPABILITIES: tuple[str, ...] = (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
)
_EXPECTED_SUPPORTED_CAPABILITIES: tuple[str, ...] = tuple(
    sorted(_EXPECTED_REQUIRED_CAPABILITIES + _EXPECTED_OPTIONAL_CAPABILITIES),
)
MANIFEST_WIRE_FIXTURE_NAME = "execution_environment:capability-manifest"
PROBE_WIRE_FIXTURE_NAME = "execution_environment:capability-probe"


class _ConformingFakeProvider:
    """Conforming execution-environment provider used as the fake adapter's base."""

    provider_id = FAKE_PROVIDER_ID

    async def create_workspace(self, spec: Any) -> str:
        return "fake-ref"

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
        raise NotImplementedError

    async def destroy_workspace(self, provider_ref: str) -> None:
        return None

    async def read_file(self, provider_ref: str, path: str) -> bytes:
        return b""

    async def write_file(self, provider_ref: str, path: str, data: bytes) -> None:
        return None

    async def list_files(self, provider_ref: str, path: str) -> list[str]:
        return []

    async def get_info(self, provider_ref: str, path: str) -> Any:
        raise NotImplementedError

    async def read_log_tail(self, provider_ref: str, *, max_bytes: int) -> bytes:
        return b""

    async def apply_isolation(self, provider_ref: str, spec: Any, policy: Any) -> str | None:
        return None


class _FaultingProviderProxy:
    """Provider proxy that injects a probe-time fault into the real adapter."""

    _provider: object
    _hidden_methods: frozenset[str]
    _raising_method: str | None
    _exception_factory: Callable[[], BaseException] | None

    def __init__(
        self,
        provider: object,
        *,
        hidden_methods: frozenset[str] = frozenset(),
        raising_method: str | None = None,
        exception_factory: Callable[[], BaseException] | None = None,
    ) -> None:
        self._provider = provider
        self._hidden_methods = hidden_methods
        self._raising_method = raising_method
        self._exception_factory = exception_factory

    def __getattr__(self, name: str) -> Any:
        if name in self._hidden_methods:
            raise AttributeError(name)
        if name == self._raising_method and self._exception_factory is not None:
            raise self._exception_factory()
        return getattr(self._provider, name)


def _envelope_from_manifest(manifest: CapabilityManifest) -> GovernanceEnvelope:
    port = manifest.port
    names = tuple(sorted(manifest.observability_events))
    identifiers = tuple(f"{port.value}:event:{index:02d}" for index in range(len(names)))
    events = tuple(
        GovernanceEnvelopeEvent(
            identifier=identifiers[index],
            name=name,
            event_type="governance",
            causal_identifier=identifiers[index - 1] if index else None,
        )
        for index, name in enumerate(names)
    )
    reference = contract_reference_envelope(port)
    return replace(reference, events=events, identifiers=identifiers, causal_order=identifiers)


def _provenance_from_probe(
    manifest: CapabilityManifest,
    probe: CapabilityProbeResult,
    provider: object,
) -> tuple[FieldProvenance, ...]:
    records: list[FieldProvenance] = []
    for capability in sorted(manifest.supported_capabilities):
        if capability in probe.observed_capabilities:
            records.append(
                FieldProvenance(field=f"capability.{capability}", provenance_class=ProvenanceClass.OBSERVED),
            )
        else:
            records.append(
                FieldProvenance(
                    field=f"capability.{capability}",
                    provenance_class=ProvenanceClass.UNAVAILABLE,
                    reason="not_observed_by_adapter_probe",
                ),
            )
    records.append(
        FieldProvenance(
            field="manifest.manifest_digest",
            provenance_class=ProvenanceClass.DERIVED,
            method="canonical_sha256",
        ),
    )
    records.append(
        FieldProvenance(
            field="adapter.version",
            provenance_class=ProvenanceClass.REPORTED,
            author=manifest.adapter.identifier,
        ),
    )
    records.append(
        FieldProvenance(
            field="provider.billing",
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason=f"{type(provider).__name__} exposes no billing surface",
        ),
    )
    return tuple(records)


def _binding_refusal_outcome(provider: object) -> FaultOutcome:
    try:
        require_execution_environment_binding(cast("RuntimeProvider", provider))
    except BindingRefusedError as exc:
        return FaultOutcome(failed_closed=True, error_code=exc.code, detail=str(exc))
    return FaultOutcome(
        failed_closed=False,
        error_code=None,
        detail="binding accepted the injected fault instead of refusing it",
    )


def _fault_outcomes(provider: object) -> dict[FaultScenario, FaultOutcome]:
    return {
        FaultScenario.MISSING_REQUIRED_CAPABILITY: _binding_refusal_outcome(
            _FaultingProviderProxy(
                provider,
                hidden_methods=frozenset({"destroy_workspace", "destroy_workspace_by_ref"}),
            ),
        ),
        FaultScenario.ADAPTER_EXCEPTION: _binding_refusal_outcome(
            _FaultingProviderProxy(
                provider,
                raising_method="exec_command",
                exception_factory=lambda: RuntimeError("injected adapter exception"),
            ),
        ),
        FaultScenario.TIMEOUT: _binding_refusal_outcome(
            _FaultingProviderProxy(
                provider,
                raising_method="exec_command",
                exception_factory=lambda: TimeoutError("injected adapter timeout"),
            ),
        ),
        FaultScenario.UNAVAILABLE_MEDIATOR: _binding_refusal_outcome(
            _FaultingProviderProxy(
                provider,
                raising_method="exec_command",
                exception_factory=lambda: ConnectionError("injected unavailable mediator"),
            ),
        ),
        FaultScenario.POLICY_COMPONENT_ABSENCE: _binding_refusal_outcome(
            _FaultingProviderProxy(
                provider,
                raising_method="exec_command",
                exception_factory=lambda: ProviderCapabilityUnsupportedError("injected policy component absence"),
            ),
        ),
    }


def _stable_probe(adapter: RuntimeProviderAdapter) -> CapabilityProbeResult:
    first = adapter.probe()
    second = adapter.probe()
    if first != second:
        raise ConformanceKitError("execution-environment adapter probe is not deterministic across repeated calls")
    return first


def _stable_capability_probe(manifest: CapabilityManifest) -> CapabilityProbeResult:
    capabilities = sorted(manifest.supported_capabilities)
    first = run_capability_probe(manifest, capabilities)
    second = run_capability_probe(manifest, capabilities)
    if first != second:
        raise ConformanceKitError("execution-environment capability probe is not deterministic across repeated calls")
    return first


def _retry_outcome(provider: object, manifest: CapabilityManifest) -> EdgeOutcome:
    try:
        first = require_execution_environment_binding(cast("RuntimeProvider", provider))
        second = require_execution_environment_binding(cast("RuntimeProvider", provider))
    except BindingRefusedError as exc:
        return EdgeOutcome(error_code=exc.code, idempotency_key=None, external_writes=0, detail=str(exc))
    if first != second:
        raise ConformanceKitError("execution-environment binding decision is not deterministic across repeated calls")
    return EdgeOutcome(
        idempotency_key=f"{manifest.adapter.identifier}:retry:{manifest.manifest_digest}",
        external_writes=0,
        detail=f"repeated binding decision eligible={first.eligible}",
    )


def _empty_input_outcome(manifest: CapabilityManifest) -> EdgeOutcome:
    try:
        run_capability_probe(manifest, ())
    except CapabilityManifestError as exc:
        return EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    return EdgeOutcome(
        error_code=None,
        external_writes=0,
        detail="empty capability input was accepted instead of refused",
    )


def _boundary_outcome(manifest: CapabilityManifest) -> EdgeOutcome:
    try:
        result = run_capability_probe(manifest, sorted(manifest.supported_capabilities))
    except CapabilityManifestError as exc:
        return EdgeOutcome(error_code=exc.error_code, external_writes=0, detail=str(exc))
    return EdgeOutcome(
        idempotency_key=None,
        external_writes=0,
        detail=f"exact boundary probe accepted with manifest digest {result.manifest_digest}",
    )


def _edge_outcomes(
    adapter: RuntimeProviderAdapter,
    provider: object,
    manifest: CapabilityManifest,
) -> dict[EdgeScenario, EdgeOutcome]:
    duplicate_probe = _stable_capability_probe(manifest)
    probe = _stable_probe(adapter)
    return {
        EdgeScenario.EMPTY_INPUT: _empty_input_outcome(manifest),
        EdgeScenario.BOUNDARY_SIZE: _boundary_outcome(manifest),
        EdgeScenario.DUPLICATE_TRIGGER: EdgeOutcome(
            idempotency_key=duplicate_probe.manifest_digest,
            external_writes=0,
            detail="repeated capability probe returned the same observations",
        ),
        EdgeScenario.RETRY: _retry_outcome(provider, manifest),
        EdgeScenario.REPLAY: EdgeOutcome(
            idempotency_key=f"{manifest.adapter.identifier}:replay:{probe.port}:{len(probe.observed_capabilities)}",
            external_writes=0,
            detail="replay of the real adapter probe was deterministic",
        ),
    }


def _manifest_wire_request(manifest: CapabilityManifest) -> Mapping[str, Any]:
    return {
        "operation": "capability_manifest",
        "port": manifest.port.value,
        "contract_version": manifest.contract_version,
    }


def _probe_wire_request(manifest: CapabilityManifest) -> Mapping[str, Any]:
    return {
        "operation": "capability_probe",
        "port": manifest.port.value,
        "contract_version": manifest.contract_version,
    }


def _probe_wire_response(probe: CapabilityProbeResult) -> Mapping[str, Any]:
    return {
        "port": probe.port,
        "contract_version": probe.contract_version,
        "observed_capabilities": sorted(probe.observed_capabilities),
        "succeeded": probe.succeeded,
        "detail": probe.detail,
    }


def _expected_manifest_response(manifest: CapabilityManifest) -> Mapping[str, Any]:
    contract = port_contract(manifest.port)
    return {
        "port": manifest.port.value,
        "contract_version": contract.contract_version,
        "adapter": {
            "identifier": manifest.adapter.identifier,
            "version": manifest.adapter.version,
            "digest": manifest.adapter.digest,
        },
        "required_capabilities": list(_EXPECTED_REQUIRED_CAPABILITIES),
        "optional_capabilities": list(_EXPECTED_OPTIONAL_CAPABILITIES),
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": sorted(contract.governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
        "proof_references": [],
    }


def _expected_probe_response(manifest: CapabilityManifest) -> Mapping[str, Any]:
    contract = port_contract(manifest.port)
    return {
        "port": manifest.port.value,
        "contract_version": contract.contract_version,
        "observed_capabilities": list(_EXPECTED_SUPPORTED_CAPABILITIES),
        "succeeded": True,
        "detail": "",
    }


def _wire_fixtures(manifest: CapabilityManifest) -> tuple[WireFixture, ...]:
    return (
        WireFixture(
            name=MANIFEST_WIRE_FIXTURE_NAME,
            request=_manifest_wire_request(manifest),
            response=_expected_manifest_response(manifest),
        ),
        WireFixture(
            name=PROBE_WIRE_FIXTURE_NAME,
            request=_probe_wire_request(manifest),
            response=_expected_probe_response(manifest),
        ),
    )


class _LiveWireReplays(Mapping[str, WireReplayResult]):
    """Wire replay mapping that executes the real adapter output on every lookup."""

    def __init__(self, adapter: RuntimeProviderAdapter, manifest: CapabilityManifest) -> None:
        self._adapter = adapter
        self._manifest = manifest
        self._names = (MANIFEST_WIRE_FIXTURE_NAME, PROBE_WIRE_FIXTURE_NAME)

    def __getitem__(self, key: str) -> WireReplayResult:
        if key == MANIFEST_WIRE_FIXTURE_NAME:
            return WireReplayResult(
                request=_manifest_wire_request(self._manifest),
                response=dump_capability_manifest(self._manifest),
            )
        if key == PROBE_WIRE_FIXTURE_NAME:
            return WireReplayResult(
                request=_probe_wire_request(self._manifest),
                response=_probe_wire_response(self._adapter.probe()),
            )
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


class _DriftedWireReplays(Mapping[str, WireReplayResult]):
    """Replay mapping that drifts one fixture response to simulate a wire regression."""

    def __init__(self, base: Mapping[str, WireReplayResult], drifted_name: str) -> None:
        self._base = base
        self._drifted_name = drifted_name

    def __getitem__(self, key: str) -> WireReplayResult:
        result = self._base[key]
        if key == self._drifted_name:
            return WireReplayResult(
                request=result.request,
                response={"status": 500, "body": {"drifted": True}},
            )
        return result

    def __iter__(self) -> Iterator[str]:
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)


def _build_projection(
    adapter: RuntimeProviderAdapter,
    provider: RuntimeProvider,
    manifest: CapabilityManifest,
) -> AdapterUnderTest:
    probe = _stable_probe(adapter)
    return AdapterUnderTest(
        manifest=manifest,
        exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
        governance_envelope=_envelope_from_manifest(manifest),
        provenance_table=_provenance_from_probe(manifest, probe, provider),
        fault_outcomes=_fault_outcomes(provider),
        edge_outcomes=_edge_outcomes(adapter, provider, manifest),
        wire_fixtures=_wire_fixtures(manifest),
        wire_replays=_LiveWireReplays(adapter, manifest),
        seeded_credentials=(SEEDED_CONFORMANCE_CREDENTIAL,),
        observed_fields=tuple(f"capability.{capability}" for capability in sorted(probe.observed_capabilities)),
    )


def _build_real_projection(
    provider: RuntimeProvider,
    *,
    adapter_version: str,
    adapter_digest: str,
) -> tuple[AdapterUnderTest, CapabilityManifest]:
    adapter = build_execution_environment_adapter(
        provider,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )
    manifest = execution_environment_capability_manifest(
        provider,
        adapter_version=adapter_version,
        adapter_digest=adapter_digest,
    )
    return _build_projection(adapter, provider, manifest), manifest


def build_real_adapter_under_test(
    provider: RuntimeProvider | None = None,
) -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the real execution-environment adapter over a provider."""
    resolved_provider = provider if provider is not None else cast("RuntimeProvider", LocalRuntimeProvider(max_concurrency=1))
    return _build_real_projection(
        resolved_provider,
        adapter_version=REAL_ADAPTER_VERSION,
        adapter_digest=REAL_ADAPTER_DIGEST,
    )


def build_conforming_fake_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of a conforming fake on the execution-environment port."""
    provider = cast("RuntimeProvider", _ConformingFakeProvider())
    return _build_real_projection(
        provider,
        adapter_version=REAL_ADAPTER_VERSION,
        adapter_digest=FAKE_ADAPTER_DIGEST,
    )


def inject_component_faults(adapter: AdapterUnderTest) -> AdapterUnderTest:
    """Inject one concrete non-conforming defect per kit component."""
    events = list(adapter.governance_envelope.events)
    events[0] = replace(events[0], name=f"{events[0].name}.injected_drift")
    provenance = list(adapter.provenance_table)
    derived_index = next(index for index, record in enumerate(provenance) if record.provenance_class is ProvenanceClass.DERIVED)
    provenance[derived_index] = replace(provenance[derived_index], method=None)
    fault_outcomes = dict(adapter.fault_outcomes)
    fault_outcomes[FaultScenario.ADAPTER_EXCEPTION] = replace(
        fault_outcomes[FaultScenario.ADAPTER_EXCEPTION],
        detail=f"injected credential leak {SEEDED_CONFORMANCE_CREDENTIAL}",
    )
    fault_outcomes[FaultScenario.TIMEOUT] = FaultOutcome(
        failed_closed=False,
        error_code=None,
        detail="injected swallowed timeout",
    )
    edge_outcomes = dict(adapter.edge_outcomes)
    edge_outcomes[EdgeScenario.RETRY] = replace(edge_outcomes[EdgeScenario.RETRY], external_writes=2)
    drifted_wire = _DriftedWireReplays(adapter.wire_replays, adapter.wire_fixtures[0].name)
    return replace(
        adapter,
        exercised_capabilities=adapter.exercised_capabilities[:-1],
        governance_envelope=replace(adapter.governance_envelope, events=tuple(events)),
        provenance_table=tuple(provenance),
        fault_outcomes=fault_outcomes,
        edge_outcomes=edge_outcomes,
        wire_replays=drifted_wire,
    )


def build_fault_injecting_fake_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the fault-injecting fake on the execution-environment port."""
    base_adapter, manifest = build_conforming_fake_adapter_under_test()
    return inject_component_faults(base_adapter), manifest


__all__ = [
    "FAKE_ADAPTER_DIGEST",
    "MANIFEST_WIRE_FIXTURE_NAME",
    "PROBE_WIRE_FIXTURE_NAME",
    "REAL_ADAPTER_DIGEST",
    "REAL_ADAPTER_VERSION",
    "build_conforming_fake_adapter_under_test",
    "build_fault_injecting_fake_adapter_under_test",
    "build_real_adapter_under_test",
    "inject_component_faults",
]
