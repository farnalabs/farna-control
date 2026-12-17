"""Binding slot requirements and fail-closed mint refusals for installations."""

from __future__ import annotations

from dataclasses import dataclass

SLOT_EXECUTION_ENVIRONMENT = "execution_environment"

UNBOUND_SLOT_ERROR_CODE = "binding.unbound_slot"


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
            f"Binding refused ({self.code}) at mint: required slot '{self.slot}' is unbound; requirement: {self.requirement}.{reason}",
        )
