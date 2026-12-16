"""Adapter registration gate over stored passing conformance kit results."""

from __future__ import annotations

from dataclasses import dataclass

from farna.core.capability_manifest import (
    CURRENT_CONTRACT_VERSION,
    CURRENT_KIT_CONTRACT_VERSION,
    CapabilityManifest,
    Port,
    ProofReference,
)
from farna.core.conformance_kit.contracts import KIT_COMPONENTS, KIT_CONTRACT_VERSION, KitComponent
from farna.core.conformance_kit.errors import AdapterRegistrationBlockedError
from farna.core.conformance_kit.runner import ConformanceKitResult

_ResultKey = tuple[Port, str, str, str]
_RegistrationKey = tuple[Port, str]


@dataclass(frozen=True, slots=True)
class AdapterRegistration:
    """Stored adapter registration bound to its current passing kit result."""

    port: Port
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    adapter_digest: str
    manifest_digest: str
    kit_contract_version: str
    kit_result_digest: str
    kit_passed: bool
    kit_components: tuple[KitComponent, ...]

    def proof_reference(self) -> ProofReference:  # noqa: V105
        """Return the manifest proof reference recording this passing kit result."""
        return ProofReference(
            kind="conformance_kit",
            reference=f"conformance-kit:{self.port.value}:{self.adapter_digest}:{self.kit_contract_version}",
            passed=self.kit_passed,
            contract_version=self.contract_version,
            adapter_digest=self.adapter_digest,
            kit_contract_version=self.kit_contract_version,
        )


def proof_reference_from_kit_result(result: ConformanceKitResult) -> ProofReference:
    """Build the capability manifest proof reference from a conformance kit result."""
    return ProofReference(
        kind="conformance_kit",
        reference=f"conformance-kit:{result.port.value}:{result.adapter_digest}:{result.kit_contract_version}",
        passed=result.passed,
        contract_version=result.contract_version,
        adapter_digest=result.adapter_digest,
        kit_contract_version=result.kit_contract_version,
    )


class ConformanceKitRegistry:
    """Stores conformance kit results and blocks registration without a current pass."""

    def __init__(self) -> None:
        self._results: dict[_ResultKey, ConformanceKitResult] = {}
        self._registrations: dict[_RegistrationKey, AdapterRegistration] = {}

    def record_kit_result(self, result: ConformanceKitResult) -> None:  # noqa: V105
        """Store a kit result keyed by port contract version digest and kit version."""
        key: _ResultKey = (
            result.port,
            result.contract_version,
            result.adapter_digest,
            result.kit_contract_version,
        )
        self._results[key] = result

    def stored_kit_result(self, manifest: CapabilityManifest) -> ConformanceKitResult | None:
        """Return the stored kit result for the current contract and kit versions."""
        key: _ResultKey = (
            manifest.port,
            manifest.contract_version,
            manifest.adapter.digest,
            KIT_CONTRACT_VERSION,
        )
        return self._results.get(key)

    def has_current_passing_result(self, manifest: CapabilityManifest) -> bool:  # noqa: V105
        """Whether a current passing kit result matches the manifest digest."""
        result = self.stored_kit_result(manifest)
        if result is None:
            return False
        return result.passed and result.manifest_digest == manifest.manifest_digest

    def register_adapter(self, manifest: CapabilityManifest) -> AdapterRegistration:  # noqa: V105
        """Register an adapter only with a stored passing current kit result."""
        if manifest.contract_version != CURRENT_CONTRACT_VERSION:
            raise self._blocked(
                manifest,
                f"contract version {manifest.contract_version!r} is not the current contract version {CURRENT_CONTRACT_VERSION!r}",
            )
        result = self.stored_kit_result(manifest)
        if result is None:
            raise self._blocked(
                manifest,
                "no stored conformance kit result for the current adapter digest, contract version and kit contract version",
            )
        if not result.passed:
            raise self._blocked(manifest, "stored conformance kit result did not pass")
        if tuple(component.component for component in result.components) != KIT_COMPONENTS:
            raise self._blocked(manifest, "stored conformance kit result does not cover the full component list")
        if result.manifest_digest != manifest.manifest_digest:
            raise self._blocked(manifest, "stored conformance kit result manifest digest does not match the manifest")
        registration = AdapterRegistration(
            port=manifest.port,
            contract_version=manifest.contract_version,
            adapter_identifier=manifest.adapter.identifier,
            adapter_version=manifest.adapter.version,
            adapter_digest=manifest.adapter.digest,
            manifest_digest=manifest.manifest_digest,
            kit_contract_version=result.kit_contract_version,
            kit_result_digest=result.kit_result_digest,
            kit_passed=result.passed,
            kit_components=tuple(component.component for component in result.components),
        )
        self._registrations[(manifest.port, manifest.adapter.identifier)] = registration
        return registration

    def get_registration(self, port: Port, adapter_identifier: str) -> AdapterRegistration | None:  # noqa: V105
        """Return the stored registration for a port and adapter identifier."""
        return self._registrations.get((port, adapter_identifier))

    def _blocked(self, manifest: CapabilityManifest, reason: str) -> AdapterRegistrationBlockedError:
        return AdapterRegistrationBlockedError(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            adapter=manifest.adapter.identifier,
            adapter_digest=manifest.adapter.digest,
            kit_contract_version=CURRENT_KIT_CONTRACT_VERSION,
            reason=reason,
        )


__all__ = [
    "AdapterRegistration",
    "ConformanceKitRegistry",
    "proof_reference_from_kit_result",
]
