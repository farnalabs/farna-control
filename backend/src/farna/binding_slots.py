"""Closed vocabulary shared by the run binding snapshot contract and storage."""

from __future__ import annotations

from typing import Final

from farna.provenance_classes import PROVENANCE_CLASS_LABELS

BINDING_SNAPSHOT_SCHEMA_VERSION: Final[str] = "1"

BINDING_SNAPSHOT_SLOT_VALUES: Final[tuple[str, ...]] = (
    "agent_runtime",
    "model_endpoint",
    "execution_environment",
    "rules_projection",
    "policy_decision",
    "policy_enforcement",
    "tracker",
    "source_host",
)

BINDING_SNAPSHOT_PROVENANCE_CLASS_VALUES: Final[tuple[str, ...]] = PROVENANCE_CLASS_LABELS

__all__ = [
    "BINDING_SNAPSHOT_PROVENANCE_CLASS_VALUES",
    "BINDING_SNAPSHOT_SCHEMA_VERSION",
    "BINDING_SNAPSHOT_SLOT_VALUES",
]
