"""Named fail-closed errors for the versioned conformance kit and adapter registration."""

from __future__ import annotations

from collections.abc import Iterable


class ConformanceKitError(RuntimeError):
    """Base named error for conformance kit and adapter registration refusals."""

    error_code: str = "conformance_kit.error"


class ConformanceKitComponentError(ConformanceKitError):
    """Raised when one conformance kit component rejects an adapter under test."""

    error_code = "conformance_kit.component_failed"

    def __init__(self, *, component: str, diagnostics: Iterable[str]) -> None:
        self.component = component
        self.diagnostics = tuple(diagnostics)
        detail = "; ".join(self.diagnostics)
        super().__init__(f"Conformance kit component {component!r} failed: {detail}.")


class AdapterRegistrationBlockedError(ConformanceKitError):
    """Raised when adapter registration lacks a current passing kit result."""

    error_code = "conformance_kit.registration_blocked"

    def __init__(
        self,
        *,
        port: str,
        contract_version: str,
        adapter: str,
        adapter_digest: str,
        kit_contract_version: str,
        reason: str,
    ) -> None:
        self.port = port
        self.contract_version = contract_version
        self.adapter = adapter
        self.adapter_digest = adapter_digest
        self.kit_contract_version = kit_contract_version
        self.reason = reason
        super().__init__(
            f"Adapter registration blocked for port {port!r} contract version {contract_version!r} adapter {adapter!r} adapter digest {adapter_digest!r} kit contract version {kit_contract_version!r}: {reason}.",
        )


__all__ = [
    "AdapterRegistrationBlockedError",
    "ConformanceKitComponentError",
    "ConformanceKitError",
]
