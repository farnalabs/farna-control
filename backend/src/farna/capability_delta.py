"""Neutral capability-delta schema shared by manifest validation and run snapshots."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from farna.port_contracts import Port


class CapabilityDelta(BaseModel):
    """Recorded absence of an optional capability on a bound adapter."""

    __all__ = ["display_row"]

    model_config = ConfigDict(extra="forbid", frozen=True)

    port: Port
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    capability: str
    required: bool
    reason: str = Field(min_length=1)
    effect: str = Field(min_length=1)
    reference: str = Field(min_length=1)

    def display_row(self) -> dict[str, str]:
        """Return the displayed capability-delta row; every field is a named value."""
        return {
            "port": self.port.value,
            "contract_version": self.contract_version,
            "adapter_identifier": self.adapter_identifier,
            "adapter_version": self.adapter_version,
            "capability": self.capability,
            "requirement": "required" if self.required else "optional",
            "reason": self.reason,
            "effect": self.effect,
            "reference": self.reference,
        }


__all__ = ["CapabilityDelta"]
