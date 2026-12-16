"""Versioned conformance kit runner executing the full component list."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from farna.core.capability_manifest import Port
from farna.core.conformance_kit.checks import COMPONENT_CHECKS
from farna.core.conformance_kit.contracts import (
    KIT_COMPONENTS,
    KIT_CONTRACT_VERSION,
    AdapterUnderTest,
    KitComponent,
)


@dataclass(frozen=True, slots=True)
class ComponentResult:
    """Result of one conformance kit component against an adapter under test."""

    component: KitComponent
    passed: bool
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConformanceKitResult:
    """Versioned conformance kit result recorded against adapter digest and contract version."""

    kit_contract_version: str
    port: Port
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    adapter_digest: str
    manifest_digest: str
    components: tuple[ComponentResult, ...]
    passed: bool

    @property  # noqa: V106
    def failed_components(self) -> tuple[KitComponent, ...]:
        """Components whose checks reported diagnostics."""
        return tuple(result.component for result in self.components if not result.passed)

    @property
    def kit_result_digest(self) -> str:
        """Canonical sha256 digest of the recorded kit result."""
        payload = {
            "kit_contract_version": self.kit_contract_version,
            "port": self.port.value,
            "contract_version": self.contract_version,
            "adapter_identifier": self.adapter_identifier,
            "adapter_version": self.adapter_version,
            "adapter_digest": self.adapter_digest,
            "manifest_digest": self.manifest_digest,
            "passed": self.passed,
            "components": [
                {
                    "component": result.component.value,
                    "passed": result.passed,
                    "diagnostics": list(result.diagnostics),
                }
                for result in self.components
            ],
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def evaluate_component(component: KitComponent, adapter: AdapterUnderTest) -> tuple[str, ...]:
    """Evaluate one kit component and return diagnostics, converting adapter errors."""
    try:
        diagnostics = COMPONENT_CHECKS[component](adapter)
    except Exception as exc:
        return (f"{component.value}: {type(exc).__name__}: {exc}",)
    return tuple(diagnostics)


def _component_result(component: KitComponent, adapter: AdapterUnderTest) -> ComponentResult:
    diagnostics = evaluate_component(component, adapter)
    return ComponentResult(component=component, passed=not diagnostics, diagnostics=diagnostics)


def run_conformance_kit(adapter: AdapterUnderTest) -> ConformanceKitResult:
    """Execute the full versioned conformance kit component list against one adapter."""
    manifest = adapter.manifest
    component_results = tuple(_component_result(component, adapter) for component in KIT_COMPONENTS)
    passed = bool(component_results)
    for result in component_results:
        if not result.passed:
            passed = False
    return ConformanceKitResult(
        kit_contract_version=KIT_CONTRACT_VERSION,
        port=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter.identifier,
        adapter_version=manifest.adapter.version,
        adapter_digest=manifest.adapter.digest,
        manifest_digest=manifest.manifest_digest,
        components=component_results,
        passed=passed,
    )


__all__ = [
    "ComponentResult",
    "ConformanceKitResult",
    "evaluate_component",
    "run_conformance_kit",
]
