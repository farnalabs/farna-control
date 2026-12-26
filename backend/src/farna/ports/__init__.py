"""Port contracts for the Beta reference stack.

Ports are the boundaries above the core controller. Core code depends on these
contracts and on capability decisions; concrete adapters live in
``farna.adapters`` and are imported only by ``farna.composition_root``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from farna.ports.bindings import (
    SLOT_EXECUTION_ENVIRONMENT,
    UNBOUND_SLOT_ERROR_CODE,
    SlotRequirement,
    UnboundSlotError,
)

REFUSAL_PORT_MISMATCH = "port_mismatch"
REFUSAL_CONTRACT_VERSION_MISMATCH = "contract_version_mismatch"
REFUSAL_PROBE_FAILED = "probe_failed"
REFUSAL_UNDECLARED_CAPABILITY = "undeclared_capability"
REFUSAL_MISSING_REQUIRED_CAPABILITY = "missing_required_capability"

DELTA_REASON_NOT_DECLARED = "not_declared"
DELTA_REASON_NOT_OBSERVED = "not_observed"
DELTA_REASON_PROBE_FAILED = "probe_failed"


class CapabilityManifest(Protocol):
    """The manifest view the core controller reads.

    The adapter identity recorded by a full manifest is deliberately outside
    this view: core decisions read only port, contract version and supported
    capabilities.
    """

    port: str
    contract_version: str
    supported_capabilities: frozenset[str]


@dataclass
class PortManifestView:
    """Mutable view of the manifest fields the core binding decision reads."""

    port: str
    contract_version: str
    supported_capabilities: frozenset[str]


@dataclass(frozen=True)
class CapabilityProbeResult:
    """What a capability probe actually observed on a bound adapter."""

    port: str
    contract_version: str
    observed_capabilities: frozenset[str]
    succeeded: bool = True
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "observed_capabilities", frozenset(self.observed_capabilities))


@dataclass(frozen=True)
class CapabilityDelta:
    """A named record of an absent optional capability."""

    port: str
    capability: str
    required: bool
    reason: str
    effect: str


@dataclass(frozen=True)
class BindingDecision:
    """The core controller's capability-driven binding decision."""

    port: str
    eligible: bool
    refusal_code: str | None
    missing_required: tuple[str, ...]
    capability_deltas: tuple[CapabilityDelta, ...]
    available_capabilities: frozenset[str]


class BindingRefusedError(RuntimeError):
    """Named fail-closed refusal raised for an ineligible binding."""

    detail: str | None = None

    def __init__(self, decision: BindingDecision, *, adapter_identity: str) -> None:
        self.decision = decision
        self.adapter_identity = adapter_identity
        self.code = decision.refusal_code or REFUSAL_MISSING_REQUIRED_CAPABILITY
        self.detail = None
        missing = ", ".join(decision.missing_required) if decision.missing_required else "none"
        super().__init__(
            f"Binding refused ({self.code}) for adapter '{adapter_identity}' on port '{decision.port}'; missing required capabilities: {missing}",
        )

    def __str__(self) -> str:
        if self.detail:
            return self.detail
        return super().__str__()


def binding_refusal_message(decision: BindingDecision) -> str:
    """Build the operator-facing refusal sentence for an ineligible binding."""
    if decision.port == SLOT_EXECUTION_ENVIRONMENT:
        return _execution_environment_refusal_message(decision)
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY:
        missing = ", ".join(decision.missing_required)
        return f"This {decision.port} binding does not provide required capabilities: {missing}."
    if decision.refusal_code == REFUSAL_PORT_MISMATCH:
        return f"This {decision.port} binding did not match the {decision.port} port."
    if decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH:
        return f"This {decision.port} binding uses an incompatible contract version."
    if decision.refusal_code == REFUSAL_PROBE_FAILED:
        return f"The {decision.port} capability probe failed."
    if decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY:
        return f"The {decision.port} capability probe reported undeclared capabilities."
    return f"This {decision.port} binding cannot satisfy the required capabilities."


def _execution_environment_refusal_message(decision: BindingDecision) -> str:
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY:
        missing = ", ".join(decision.missing_required)
        return f"This execution environment does not provide required capabilities: {missing}."
    if decision.refusal_code == REFUSAL_PORT_MISMATCH:
        return "This execution environment binding did not match the execution-environment port."
    if decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH:
        return "This execution environment binding uses an incompatible contract version."
    if decision.refusal_code == REFUSAL_PROBE_FAILED:
        return "The execution environment capability probe failed."
    if decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY:
        return "The execution environment capability probe reported undeclared capabilities."
    return "This execution environment binding cannot satisfy the required capabilities."


__all__ = [
    "DELTA_REASON_NOT_DECLARED",
    "DELTA_REASON_NOT_OBSERVED",
    "DELTA_REASON_PROBE_FAILED",
    "REFUSAL_CONTRACT_VERSION_MISMATCH",
    "REFUSAL_MISSING_REQUIRED_CAPABILITY",
    "REFUSAL_PORT_MISMATCH",
    "REFUSAL_PROBE_FAILED",
    "REFUSAL_UNDECLARED_CAPABILITY",
    "SLOT_EXECUTION_ENVIRONMENT",
    "UNBOUND_SLOT_ERROR_CODE",
    "BindingDecision",
    "BindingRefusedError",
    "CapabilityDelta",
    "CapabilityManifest",
    "CapabilityProbeResult",
    "PortManifestView",
    "SlotRequirement",
    "UnboundSlotError",
    "binding_refusal_message",
]
