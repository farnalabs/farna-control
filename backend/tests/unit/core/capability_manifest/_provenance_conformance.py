"""Conformance fixtures for per-field provenance and adapter-owned facts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest

_DIGEST = "sha256:" + "e" * 64


def conformance_manifest(identifier: str) -> CapabilityManifest:
    """Build a tracker manifest for provenance conformance adapters."""
    return load_capability_manifest(
        {
            "port": "tracker",
            "contract_version": "1.0",
            "adapter": {"identifier": identifier, "version": "1.0.0", "digest": _DIGEST},
            "required_capabilities": ["ticket.read"],
            "optional_capabilities": [],
            "degraded_modes": [],
            "configuration_schema": {"type": "object", "properties": {}},
            "credential_requirements": [],
            "observability_events": ["tracker.read"],
            "adapter_private_events": [],
            "licence_metadata": {"licence": "MIT", "bundled_components": []},
            "proof_references": [],
        }
    )


@dataclass(frozen=True)
class MissingFactNegativeControlAdapter:
    """Negative-control adapter whose fact report can omit or collapse a fact."""

    manifest: CapabilityManifest
    reported_facts: dict[str, Any]

    def adapter_facts(self) -> dict[str, Any]:
        return dict(self.reported_facts)


def observed_fact(field: str, value: Any = "observed-value") -> dict[str, Any]:
    return {"field": field, "provenance_class": "observed", "value": value}


def reported_fact(field: str, author: str, value: Any = "reported-value") -> dict[str, Any]:
    return {"field": field, "provenance_class": "reported", "value": value, "author": author}
