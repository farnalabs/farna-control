"""Binding slot requirements and fail-closed mint refusals for installations."""

from __future__ import annotations

from dataclasses import dataclass

SLOT_EXECUTION_ENVIRONMENT = "execution_environment"

UNBOUND_SLOT_ERROR_CODE = "binding.unbound_slot"

#: Operator remediation appended to an unbound-slot refusal so a misconfigured
#: install names the missing engine configuration instead of a raw error code.
UNBOUND_SLOT_REMEDIATION = "Configure an execution engine and restart: set FARNA_CONTROL_E2B_API_KEY for E2B, FARNA_CONTROL_DOCKER_HOST (or DOCKER_HOST) for the Bundled Runner, or FARNA_CONTROL_KUBERNETES_ENABLED=1 for the Kubernetes runtime provider; or bind an environment profile to the pipeline."


@dataclass(frozen=True)
class SlotRequirement:
    """A binding slot an installation must have bound before mint commits."""

    slot: str
    requirement: str


class UnboundSlotError(RuntimeError):
    """Named fail-closed refusal raised at mint when a required slot has no binding."""

    error_code = UNBOUND_SLOT_ERROR_CODE

    def __init__(self, requirement: SlotRequirement, *, cause: str | None = None) -> None:
        self.slot = requirement.slot
        self.requirement = requirement.requirement
        self.code = UNBOUND_SLOT_ERROR_CODE
        self.cause = cause
        reason = f" Cause: {cause}" if cause else ""
        super().__init__(
            f"Execution environment binding refused at run creation: required slot '{self.slot}' is unbound; requirement: {self.requirement}. {UNBOUND_SLOT_REMEDIATION}{reason}",
        )
