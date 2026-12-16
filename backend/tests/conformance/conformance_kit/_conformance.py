"""Shared real and fault-injecting adapter-under-test builders for conformance runs."""

from __future__ import annotations

from dataclasses import replace

from farna.adapters.execution_environment import RuntimeProviderAdapter
from farna.core.capability_manifest import (
    CapabilityManifest,
    Port,
    load_capability_manifest,
    port_contract,
)
from farna.core.conformance_kit import (
    AdapterUnderTest,
    contract_reference_adapter,
    contract_reference_envelope,
)
from farna.core.runtime_provider.local import LocalRuntimeProvider

REAL_ADAPTER_DIGEST = "sha256:" + "1" * 64
FAKE_ADAPTER_DIGEST = "sha256:" + "2" * 64


def _closed_manifest(
    port: Port,
    *,
    identifier: str,
    version: str,
    digest: str,
    required: tuple[str, ...],
    optional: tuple[str, ...],
) -> CapabilityManifest:
    payload = {
        "port": port.value,
        "contract_version": port_contract(port).contract_version,
        "adapter": {"identifier": identifier, "version": version, "digest": digest},
        "required_capabilities": list(required),
        "optional_capabilities": list(optional),
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": sorted(port_contract(port).governance_events),
        "adapter_private_events": [],
        "licence_metadata": {"licence": "BUSL-1.1", "bundled_components": []},
        "proof_references": [],
    }
    return load_capability_manifest(payload)


def build_real_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the real execution-environment adapter over LocalRuntimeProvider."""
    port = Port.EXECUTION_ENVIRONMENT
    provider = LocalRuntimeProvider(max_concurrency=1)
    adapter = RuntimeProviderAdapter(
        provider,
        adapter_identity="local-real",
        adapter_version="1",
        adapter_digest=REAL_ADAPTER_DIGEST,
    )
    legacy_manifest = adapter.manifest()
    probe = adapter.probe()
    manifest = _closed_manifest(
        port,
        identifier=legacy_manifest.adapter_identity,
        version=legacy_manifest.adapter_version,
        digest=legacy_manifest.adapter_digest,
        required=legacy_manifest.required_capabilities,
        optional=legacy_manifest.optional_capabilities,
    )
    reference = contract_reference_adapter(port)
    return (
        AdapterUnderTest(
            manifest=manifest,
            exercised_capabilities=tuple(sorted(probe.observed_capabilities)),
            governance_envelope=contract_reference_envelope(port),
            provenance_table=reference.provenance_table,
            fault_outcomes=reference.fault_outcomes,
            edge_outcomes=reference.edge_outcomes,
            wire_fixtures=reference.wire_fixtures,
            wire_replays=reference.wire_replays,
        ),
        manifest,
    )


def build_fault_injecting_fake_adapter_under_test() -> tuple[AdapterUnderTest, CapabilityManifest]:
    """Build the kit view of the fault-injecting fake on the same execution-environment port."""
    port = Port.EXECUTION_ENVIRONMENT
    capabilities = tuple(sorted(port_contract(port).capabilities))
    manifest = _closed_manifest(
        port,
        identifier="fault-injecting-fake",
        version="1",
        digest=FAKE_ADAPTER_DIGEST,
        required=capabilities,
        optional=(),
    )
    reference = contract_reference_adapter(port)
    fake = replace(reference, manifest=manifest, exercised_capabilities=capabilities)
    return fake, manifest
