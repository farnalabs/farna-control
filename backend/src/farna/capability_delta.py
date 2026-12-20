"""Neutral capability-delta schema shared by manifest validation and run snapshots."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from farna.port_contracts import Port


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


__all__ = ["CapabilityDelta"]
