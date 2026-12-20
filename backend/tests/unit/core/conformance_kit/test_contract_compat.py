"""Contract-version compatibility policy tests for the conformance kit (CONF-05)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from farna.core.capability_manifest import (
    CURRENT_CONTRACT_VERSION,
    CapabilityManifest,
    IncompatibleContractVersionError,
    Port,
    contract_reference_manifest,
    dump_capability_manifest,
    load_capability_manifest,
    port_contract,
    prepare_manifest_for_mint,
)
from farna.core.conformance_kit import (
    KIT_COMPONENTS,
    AdapterUnderTest,
    contract_reference_adapter,
    run_conformance_kit,
)

_PORT = Port.TRACKER
_MINOR_CONTRACT_VERSION = "1.1"


def _minor_version_adapter(contract_version: str = _MINOR_CONTRACT_VERSION) -> tuple[AdapterUnderTest, CapabilityManifest]:
    base = contract_reference_adapter(_PORT)
    payload: dict[str, Any] = dump_capability_manifest(base.manifest)
    payload["contract_version"] = contract_version
    proof = dict(payload["proof_references"][0])
    proof["contract_version"] = contract_version
    payload["proof_references"] = [proof]
    manifest = load_capability_manifest(payload)
    return replace(base, manifest=manifest), manifest


def test_minor_version_adapter_passes_kit_against_base_contract() -> None:
    base_adapter = contract_reference_adapter(_PORT)
    adapter, manifest = _minor_version_adapter()
    base_contract = port_contract(_PORT)
    assert base_adapter.manifest.contract_version == CURRENT_CONTRACT_VERSION
    assert base_contract.contract_version == CURRENT_CONTRACT_VERSION
    assert manifest.contract_version == _MINOR_CONTRACT_VERSION
    assert manifest.claimable_as_supported() is True
    result = run_conformance_kit(adapter)
    assert result.passed is True
    assert result.port == _PORT
    assert result.contract_version == _MINOR_CONTRACT_VERSION
    assert not result.failed_components
    assert tuple(component.component for component in result.components) == KIT_COMPONENTS
    assert result.adapter_digest == base_adapter.manifest.adapter.digest
    assert result.manifest_digest == manifest.manifest_digest


def test_major_version_mismatch_fails_closed_with_named_error() -> None:
    base = contract_reference_manifest(_PORT)
    payload: dict[str, Any] = dump_capability_manifest(base)
    payload["contract_version"] = "2.0"
    with pytest.raises(IncompatibleContractVersionError) as exc_info:
        load_capability_manifest(payload)
    error = exc_info.value
    assert error.error_code == "capability_manifest.incompatible_contract_version"
    assert error.port == _PORT.value
    assert error.contract_version == "2.0"
    assert error.adapter == base.adapter.identifier
    message = str(error)
    assert _PORT.value in message
    assert "2.0" in message
    assert base.adapter.identifier in message
    with pytest.raises(IncompatibleContractVersionError) as mint_exc_info:
        prepare_manifest_for_mint(payload)
    mint_error = mint_exc_info.value
    assert mint_error.error_code == error.error_code
    assert mint_error.port == error.port
    assert mint_error.contract_version == error.contract_version
    assert mint_error.adapter == error.adapter
