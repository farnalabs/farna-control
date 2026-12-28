"""Conformance cases for capability-driven core decisions (ARCH-02).

The same cases run against a real adapter and fault-injecting fakes. Identity
aliases and a renamed adapter class over the same manifest must produce
identical core decisions.
"""

from __future__ import annotations

from dataclasses import dataclass

from farna.core.controller import decide_binding
from farna.ports import (
    DELTA_REASON_NOT_DECLARED,
    DELTA_REASON_NOT_OBSERVED,
    DELTA_REASON_PROBE_FAILED,
    REFUSAL_CONTRACT_VERSION_MISMATCH,
    REFUSAL_MISSING_REQUIRED_CAPABILITY,
    REFUSAL_PORT_MISMATCH,
    REFUSAL_PROBE_FAILED,
    REFUSAL_UNDECLARED_CAPABILITY,
    BindingDecision,
    CapabilityProbeResult,
)
from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)

EXECUTION_ENVIRONMENT = "execution_environment"


@dataclass(frozen=True)
class DeclaredTestManifest:
    """A capability manifest with an identity the core decision must ignore."""

    port: str
    contract_version: str
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    adapter_identity: str
    adapter_version: str = "1"
    adapter_digest: str = "sha256:test"

    @property
    def supported_capabilities(self) -> frozenset[str]:
        return frozenset(self.required_capabilities) | frozenset(self.optional_capabilities)


@dataclass(frozen=True)
class FaultInjectingAdapter:
    """Fault-injecting adapter fake: its probe can diverge from its manifest."""

    adapter_identity: str
    manifest: DeclaredTestManifest
    observed_capabilities: frozenset[str]
    probe_succeeded: bool = True
    probe_port: str | None = None
    probe_contract_version: str | None = None

    def probe(self) -> CapabilityProbeResult:
        return CapabilityProbeResult(
            port=self.probe_port if self.probe_port is not None else self.manifest.port,
            contract_version=self.probe_contract_version if self.probe_contract_version is not None else self.manifest.contract_version,
            observed_capabilities=self.observed_capabilities,
            succeeded=self.probe_succeeded,
        )


class RenamedFaultInjectingAdapter(FaultInjectingAdapter):
    """A renamed adapter class carrying the same manifest and probe outcomes."""


@dataclass(frozen=True)
class ConformanceCase:
    """One manifest/probe scenario and the decision it must produce."""

    name: str
    manifest: DeclaredTestManifest
    observed_capabilities: frozenset[str]
    required_capabilities: frozenset[str]
    optional_capabilities: frozenset[str]
    eligible: bool
    refusal_code: str | None
    missing_required: tuple[str, ...]
    delta_reasons: tuple[tuple[str, str], ...]
    probe_succeeded: bool = True
    probe_port: str | None = None
    probe_contract_version: str | None = None


def _manifest(
    required: frozenset[str],
    *,
    optional: frozenset[str] = frozenset(),
    contract_version: str = "1.0",
    adapter_identity: str = "fault-injecting",
) -> DeclaredTestManifest:
    return DeclaredTestManifest(
        port=EXECUTION_ENVIRONMENT,
        contract_version=contract_version,
        required_capabilities=tuple(sorted(required)),
        optional_capabilities=tuple(sorted(optional)),
        adapter_identity=adapter_identity,
    )


CONFORMANCE_CASES: tuple[ConformanceCase, ...] = (
    ConformanceCase(
        name="eligible_with_optional_deltas",
        manifest=_manifest(
            frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC}),
            optional=frozenset({CAPABILITY_WORKSPACE_FILE_READ, CAPABILITY_WORKSPACE_FILE_WRITE}),
        ),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_FILE_READ}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC}),
        optional_capabilities=frozenset({CAPABILITY_WORKSPACE_FILE_READ, CAPABILITY_WORKSPACE_FILE_WRITE, CAPABILITY_ISOLATION_ENFORCE}),
        eligible=True,
        refusal_code=None,
        missing_required=(),
        delta_reasons=(
            (CAPABILITY_ISOLATION_ENFORCE, DELTA_REASON_NOT_DECLARED),
            (CAPABILITY_WORKSPACE_FILE_WRITE, DELTA_REASON_NOT_OBSERVED),
        ),
    ),
    ConformanceCase(
        name="missing_required_capability",
        manifest=_manifest(frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_TEARDOWN})),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_EXEC, CAPABILITY_WORKSPACE_TEARDOWN}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC}),
        optional_capabilities=frozenset(),
        eligible=False,
        refusal_code=REFUSAL_MISSING_REQUIRED_CAPABILITY,
        missing_required=(CAPABILITY_WORKSPACE_CREATE,),
        delta_reasons=(),
    ),
    ConformanceCase(
        name="probe_failure",
        manifest=_manifest(frozenset({CAPABILITY_WORKSPACE_CREATE}), optional=frozenset({CAPABILITY_LOG_TAIL})),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_LOG_TAIL}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        optional_capabilities=frozenset({CAPABILITY_LOG_TAIL}),
        eligible=False,
        refusal_code=REFUSAL_PROBE_FAILED,
        missing_required=(CAPABILITY_WORKSPACE_CREATE,),
        delta_reasons=((CAPABILITY_LOG_TAIL, DELTA_REASON_PROBE_FAILED),),
        probe_succeeded=False,
    ),
    ConformanceCase(
        name="undeclared_observed_capability",
        manifest=_manifest(frozenset({CAPABILITY_WORKSPACE_CREATE})),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE, CAPABILITY_WORKSPACE_EXEC}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        optional_capabilities=frozenset(),
        eligible=False,
        refusal_code=REFUSAL_UNDECLARED_CAPABILITY,
        missing_required=(),
        delta_reasons=(),
    ),
    ConformanceCase(
        name="port_mismatch",
        manifest=_manifest(frozenset({CAPABILITY_WORKSPACE_CREATE})),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        optional_capabilities=frozenset(),
        eligible=False,
        refusal_code=REFUSAL_PORT_MISMATCH,
        missing_required=(),
        delta_reasons=(),
        probe_port="tracker",
    ),
    ConformanceCase(
        name="contract_version_mismatch",
        manifest=_manifest(frozenset({CAPABILITY_WORKSPACE_CREATE})),
        observed_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        required_capabilities=frozenset({CAPABILITY_WORKSPACE_CREATE}),
        optional_capabilities=frozenset(),
        eligible=False,
        refusal_code=REFUSAL_CONTRACT_VERSION_MISMATCH,
        missing_required=(),
        delta_reasons=(),
        probe_contract_version="2.0",
    ),
)


def decide_for_case(adapter: FaultInjectingAdapter, case: ConformanceCase) -> BindingDecision:
    return decide_binding(
        adapter.manifest,
        adapter.probe(),
        required_capabilities=case.required_capabilities,
        optional_capabilities=case.optional_capabilities,
    )


def faulting_adapter(case: ConformanceCase, *, adapter_identity: str) -> FaultInjectingAdapter:
    return FaultInjectingAdapter(
        adapter_identity=adapter_identity,
        manifest=case.manifest,
        observed_capabilities=case.observed_capabilities,
        probe_succeeded=case.probe_succeeded,
        probe_port=case.probe_port,
        probe_contract_version=case.probe_contract_version,
    )
