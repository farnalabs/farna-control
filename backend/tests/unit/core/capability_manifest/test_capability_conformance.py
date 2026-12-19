"""Conformance capability probe tests for every registered port."""

from __future__ import annotations

from typing import Any

import pytest

from farna.core.capability_manifest import (
    PORT_CONTRACTS,
    CapabilityManifestError,
    CapabilityProbeMismatchError,
    Port,
    UnknownCapabilityError,
    contract_reference_manifest,
    load_capability_manifest,
    port_contract,
    registered_ports,
    run_capability_probe,
    run_registered_port_conformance_probes,
)

_DIGEST = "sha256:" + "c" * 64


def _probe_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "port": "tracker",
        "contract_version": "1.0",
        "adapter": {"identifier": "fake-tracker", "version": "0.1.0", "digest": _DIGEST},
        "required_capabilities": ["ticket.read"],
        "optional_capabilities": ["ticket.write"],
        "degraded_modes": [],
        "configuration_schema": {"type": "object", "properties": {}},
        "credential_requirements": [],
        "observability_events": ["tracker.read"],
        "adapter_private_events": [],
        "licence_metadata": {"licence": "MIT", "bundled_components": []},
        "proof_references": [],
    }
    base.update(overrides)
    return base


def test_every_registered_port_has_a_contract_and_passing_probe() -> None:
    results = run_registered_port_conformance_probes()
    assert len(results) == len(registered_ports())
    assert {result.port for result in results} == set(Port)
    assert {result.port for result in results} == set(PORT_CONTRACTS)
    for result in results:
        assert result.contract_version == "1.0"
        assert result.exercised_capabilities == tuple(sorted(port_contract(result.port).capabilities))
        assert result.adapter_identifier.startswith("contract-reference:")
        assert result.manifest_digest.startswith("sha256:")
        assert result.claimable_as_supported is True


def test_registered_port_reference_manifests_are_claimable() -> None:
    for port in registered_ports():
        manifest = contract_reference_manifest(port)
        assert manifest.port == port
        assert manifest.claimable_as_supported() is True
        assert manifest.supported_capabilities == port_contract(port).capabilities


def test_probe_accepts_exact_declared_capabilities() -> None:
    result = run_capability_probe(_probe_payload(), ["ticket.read", "ticket.write"])
    assert result.port == Port.TRACKER
    assert result.adapter_identifier == "fake-tracker"
    assert result.adapter_version == "0.1.0"
    assert result.exercised_capabilities == ("ticket.read", "ticket.write")
    assert result.claimable_as_supported is False


def test_probe_accepts_minor_version_adapter_against_the_base_contract() -> None:
    result = run_capability_probe(_probe_payload(contract_version="1.4"), ["ticket.read", "ticket.write"])
    assert result.port == Port.TRACKER
    assert result.contract_version == "1.4"
    assert result.exercised_capabilities == ("ticket.read", "ticket.write")


def test_probe_rejects_fake_claiming_unexercised_capability() -> None:
    with pytest.raises(CapabilityProbeMismatchError) as exc_info:
        run_capability_probe(_probe_payload(), ["ticket.read"])
    error = exc_info.value
    assert error.overclaimed == ("ticket.write",)
    assert not error.undeclared
    assert error.port == "tracker"
    assert error.contract_version == "1.0"
    assert error.adapter == "fake-tracker"
    assert "ticket.write" in str(error)


def test_probe_rejects_exercised_capability_that_is_not_declared() -> None:
    with pytest.raises(CapabilityProbeMismatchError) as exc_info:
        run_capability_probe(_probe_payload(), ["ticket.read", "ticket.write", "ticket.link"])
    error = exc_info.value
    assert not error.overclaimed
    assert error.undeclared == ("ticket.link",)
    assert "ticket.link" in str(error)


def test_probe_reports_both_overclaimed_and_undeclared_capabilities() -> None:
    with pytest.raises(CapabilityProbeMismatchError) as exc_info:
        run_capability_probe(_probe_payload(), ["ticket.read", "ticket.link"])
    error = exc_info.value
    assert error.overclaimed == ("ticket.write",)
    assert error.undeclared == ("ticket.link",)
    assert "claimed but not exercised" in str(error)
    assert "exercised but not declared" in str(error)


def test_probe_rejects_unknown_capability_name() -> None:
    with pytest.raises(UnknownCapabilityError) as exc_info:
        run_capability_probe(_probe_payload(), ["ticket.read", "tracker.teleport"])
    assert exc_info.value.capability == "tracker.teleport"
    assert exc_info.value.adapter == "fake-tracker"


def test_probe_accepts_manifest_object_source() -> None:
    manifest = load_capability_manifest(_probe_payload())
    result = run_capability_probe(manifest, ["ticket.read", "ticket.write"])
    assert result.manifest_digest == manifest.manifest_digest
    assert result.port == Port.TRACKER


def test_probe_rejects_non_manifest_source() -> None:
    with pytest.raises(CapabilityManifestError):
        run_capability_probe("not-a-manifest", [])  # type: ignore[arg-type]
