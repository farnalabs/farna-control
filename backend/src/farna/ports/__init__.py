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


def _binding_refusal_subject(decision: BindingDecision, adapter_identity: str | None) -> str:
    """Return the sentence subject naming the port and (when bound) adapter."""
    context = f"port '{decision.port}'"
    if adapter_identity:
        context = f"{context}, adapter '{adapter_identity}'"
    if decision.port == SLOT_EXECUTION_ENVIRONMENT:
        return f"This execution environment binding ({context})"
    return f"This binding ({context})"


def binding_refusal_message(decision: BindingDecision, *, adapter_identity: str | None = None) -> str:
    """Build the operator-facing refusal sentence for an ineligible binding.

    Every surfaced message names the refused port; capability refusals also
    name the missing required capabilities, and a caller that supplies
    *adapter_identity* names the bound adapter as well so the HTTP/MCP refusal
    contract identifies which binding was judged ineligible.
    """
    subject = _binding_refusal_subject(decision, adapter_identity)
    if decision.port == SLOT_EXECUTION_ENVIRONMENT:
        return _execution_environment_refusal_message(decision, subject)
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY:
        missing = ", ".join(decision.missing_required)
        return f"{subject} does not provide required capabilities: {missing}."
    if decision.refusal_code == REFUSAL_PORT_MISMATCH:
        return f"{subject} did not match the {decision.port} port."
    if decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH:
        return f"{subject} uses an incompatible contract version."
    if decision.refusal_code == REFUSAL_PROBE_FAILED:
        return f"{subject}: capability probe failed."
    if decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY:
        return f"{subject}: capability probe reported undeclared capabilities."
    return f"{subject} cannot satisfy the required capabilities."


def binding_refusal_error_message(error: BindingRefusedError) -> str:
    """Return the operator-facing refusal detail for a named refusal error.

    Prefers an explicit error detail (catalogue refusals carry their own
    sentence) and otherwise builds the capability refusal sentence naming the
    bound adapter, port and missing required capabilities. Shared by the HTTP
    409 mapping and the MCP ``binding_refused`` detail so both contracts stay
    identical.
    """
    if error.detail:
        return error.detail
    return binding_refusal_message(error.decision, adapter_identity=error.adapter_identity)


def _execution_environment_refusal_message(decision: BindingDecision, subject: str) -> str:
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY:
        missing = ", ".join(decision.missing_required)
        return f"{subject} does not provide required capabilities: {missing}."
    if decision.refusal_code == REFUSAL_PORT_MISMATCH:
        return f"{subject} did not match the execution-environment port."
    if decision.refusal_code == REFUSAL_CONTRACT_VERSION_MISMATCH:
        return f"{subject} uses an incompatible contract version."
    if decision.refusal_code == REFUSAL_PROBE_FAILED:
        return f"{subject}: capability probe failed."
    if decision.refusal_code == REFUSAL_UNDECLARED_CAPABILITY:
        return f"{subject}: capability probe reported undeclared capabilities."
    return f"{subject} cannot satisfy the required capabilities."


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
    "SlotRequirement",
    "UnboundSlotError",
    "binding_refusal_error_message",
    "binding_refusal_message",
]
