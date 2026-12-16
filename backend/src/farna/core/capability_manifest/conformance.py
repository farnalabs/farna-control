"""Conformance capability probe for registered ports and adapter manifests."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.capability_manifest.contracts import (
    CURRENT_CONTRACT_VERSION,
    CURRENT_KIT_CONTRACT_VERSION,
    Port,
    port_contract,
    registered_ports,
)
from farna.core.capability_manifest.errors import CapabilityManifestError, CapabilityProbeMismatchError, UnknownCapabilityError
from farna.core.capability_manifest.manifest import CapabilityManifest, load_capability_manifest


@dataclass(frozen=True, slots=True)
class CapabilityProbeResult:
    """Result of a passing conformance capability probe."""

    port: Port
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    manifest_digest: str
    exercised_capabilities: tuple[str, ...]
    claimable_as_supported: bool


def _sha256_digest(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def contract_reference_manifest(port: Port) -> CapabilityManifest:
    """Build the reference adapter manifest for a registered port contract."""
    contract = port_contract(port)
    identifier = f"contract-reference:{port.value}"
    digest = _sha256_digest(f"{identifier}:{contract.contract_version}")
    capabilities = sorted(contract.capabilities)
    events = sorted(contract.governance_events)
    payload: dict[str, Any] = {
        "port": port.value,
        "contract_version": contract.contract_version,
        "adapter": {
            "identifier": identifier,
            "version": contract.contract_version,
            "digest": digest,
        },
        "required_capabilities": capabilities,
        "optional_capabilities": [],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": events,
        "adapter_private_events": [],
        "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
        "proof_references": [
            {
                "kind": "conformance_kit",
                "reference": f"conformance-kit:{port.value}:{CURRENT_CONTRACT_VERSION}",
                "passed": True,
                "contract_version": CURRENT_CONTRACT_VERSION,
                "adapter_digest": digest,
                "kit_contract_version": CURRENT_KIT_CONTRACT_VERSION,
            }
        ],
    }
    return load_capability_manifest(payload)


def run_capability_probe(
    source: CapabilityManifest | Mapping[str, Any],
    exercised_capabilities: Iterable[str],
) -> CapabilityProbeResult:
    """Probe that an adapter declares exactly the capabilities it exercises."""
    if isinstance(source, Mapping):
        manifest = load_capability_manifest(source)
    elif isinstance(source, CapabilityManifest):
        manifest = source
    else:
        raise CapabilityManifestError("Capability manifest source must be a manifest or mapping.")
    contract = port_contract(manifest.port)
    context = {
        "port": manifest.port.value,
        "contract_version": manifest.contract_version,
        "adapter": manifest.adapter.identifier,
    }
    exercised: set[str] = set()
    for capability in exercised_capabilities:
        if capability not in contract.capabilities:
            raise UnknownCapabilityError(**context, capability=capability)
        exercised.add(capability)
    claimed = set(manifest.supported_capabilities)
    overclaimed = tuple(sorted(claimed - exercised))
    undeclared = tuple(sorted(exercised - claimed))
    if overclaimed or undeclared:
        raise CapabilityProbeMismatchError(
            **context,
            overclaimed=overclaimed,
            undeclared=undeclared,
        )
    return CapabilityProbeResult(
        port=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter.identifier,
        adapter_version=manifest.adapter.version,
        manifest_digest=manifest.manifest_digest,
        exercised_capabilities=tuple(sorted(exercised)),
        claimable_as_supported=manifest.claimable_as_supported(),
    )


def run_registered_port_conformance_probes() -> tuple[CapabilityProbeResult, ...]:
    """Run the conformance capability probe for every registered port."""
    results: list[CapabilityProbeResult] = []
    for port in registered_ports():
        contract = port_contract(port)
        manifest = contract_reference_manifest(port)
        results.append(run_capability_probe(manifest, sorted(contract.capabilities)))
    return tuple(results)


__all__ = [
    "CapabilityProbeResult",
    "contract_reference_manifest",
    "run_capability_probe",
    "run_registered_port_conformance_probes",
]
