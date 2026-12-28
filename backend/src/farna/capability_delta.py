"""Neutral capability-delta schema shared by manifest validation and run snapshots."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from farna.port_contracts import Port

_REQUIRED_TEXT_FIELDS: tuple[str, ...] = (
    "contract_version",
    "adapter_identifier",
    "adapter_version",
    "capability",
    "reason",
    "effect",
    "reference",
)


class CapabilityDelta(BaseModel):
    """Recorded absence of an optional capability on a bound adapter."""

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

    @field_validator(*_REQUIRED_TEXT_FIELDS)
    @classmethod
    def _require_named_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("capability delta fields must be non-empty named values")
        return value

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
