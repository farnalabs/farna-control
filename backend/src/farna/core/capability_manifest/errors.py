"""Named fail-closed errors for port capability manifests and conformance."""

from __future__ import annotations


class CapabilityManifestError(RuntimeError):
    """Base named error for capability manifest and conformance refusals."""

    error_code: str = "capability_manifest.error"


class UnknownPortError(CapabilityManifestError):
    """Raised when a manifest names a port outside the closed port set."""

    error_code = "capability_manifest.unknown_port"

    def __init__(self, port: object) -> None:
        self.port = str(port)
        super().__init__(
            f"Unknown port {self.port!r}: port must be one of the closed port set.",
        )


class PortContractError(CapabilityManifestError):
    """Base error carrying the manifest contract context."""

    def __init__(
        self,
        message: str,
        *,
        port: str,
        contract_version: str,
        adapter: str,
    ) -> None:
        self.port = port
        self.contract_version = contract_version
        self.adapter = adapter
        super().__init__(message)


class IncompatibleContractVersionError(PortContractError):
    """Raised when an adapter declares a different major contract version."""

    error_code = "capability_manifest.incompatible_contract_version"

    def __init__(self, *, port: str, contract_version: str, adapter: str, supported_version: str) -> None:
        super().__init__(
            f"Incompatible contract version {contract_version!r} for port {port!r} adapter {adapter!r}: this control plane supports contract versions with the major version of base contract {supported_version!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class UnknownContractVersionError(PortContractError):
    """Raised when a contract version is unparseable or unknown to this control plane."""

    error_code = "capability_manifest.unknown_contract_version"

    def __init__(self, *, port: str, contract_version: str, adapter: str, reason: str) -> None:
        super().__init__(
            f"Unknown contract version {contract_version!r} for port {port!r} adapter {adapter!r}: {reason}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class UnknownCapabilityError(PortContractError):
    """Raised when a manifest names a capability outside the port's closed vocabulary."""

    error_code = "capability_manifest.unknown_capability"

    def __init__(self, *, port: str, contract_version: str, adapter: str, capability: str) -> None:
        self.capability = capability
        super().__init__(
            f"Unknown capability {capability!r} for port {port!r} contract version {contract_version!r} adapter {adapter!r}: capability is outside the closed vocabulary for this contract version.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class DuplicateCapabilityError(PortContractError):
    """Raised when a capability is declared more than once on a manifest."""

    error_code = "capability_manifest.duplicate_capability"

    def __init__(self, *, port: str, contract_version: str, adapter: str, capability: str) -> None:
        self.capability = capability
        super().__init__(
            f"Duplicate capability {capability!r} for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class UnknownGovernanceEventError(PortContractError):
    """Raised when an observability event is outside the canonical governance envelope."""

    error_code = "capability_manifest.unknown_governance_event"

    def __init__(self, *, port: str, contract_version: str, adapter: str, event: str) -> None:
        self.event = event
        super().__init__(
            f"Unknown governance event {event!r} for port {port!r} contract version {contract_version!r} adapter {adapter!r}: event is not in the canonical contract vocabulary.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class DuplicateEventError(PortContractError):
    """Raised when an event name is declared more than once on a manifest."""

    error_code = "capability_manifest.duplicate_event"

    def __init__(self, *, port: str, contract_version: str, adapter: str, event: str) -> None:
        self.event = event
        super().__init__(
            f"Duplicate event {event!r} for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class GovernanceEnvelopeError(PortContractError):
    """Raised when an adapter-private event collides with the governance envelope."""

    error_code = "capability_manifest.governance_envelope_collision"

    def __init__(self, *, port: str, contract_version: str, adapter: str, event: str) -> None:
        self.event = event
        super().__init__(
            f"Adapter-private event {event!r} collides with the canonical governance envelope for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class DegradedModeError(PortContractError):
    """Raised when a degraded mode does not correspond to an absent optional capability."""

    error_code = "capability_manifest.invalid_degraded_mode"

    def __init__(self, *, port: str, contract_version: str, adapter: str, mode: str, capability: str, reason: str) -> None:
        self.mode = mode
        self.capability = capability
        super().__init__(
            f"Invalid degraded mode {mode!r} for capability {capability!r} on port {port!r} contract version {contract_version!r} adapter {adapter!r}: {reason}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class ConfigurationSchemaError(PortContractError):
    """Raised when an adapter configuration schema is not a valid object schema."""

    error_code = "capability_manifest.invalid_configuration_schema"

    def __init__(self, *, port: str, contract_version: str, adapter: str, reason: str) -> None:
        super().__init__(
            f"Invalid configuration schema for port {port!r} contract version {contract_version!r} adapter {adapter!r}: {reason}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class ManifestDigestMismatchError(PortContractError):
    """Raised when a supplied manifest digest does not match the canonical digest."""

    error_code = "capability_manifest.digest_mismatch"

    def __init__(self, *, port: str, contract_version: str, adapter: str, expected: str, actual: str) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Manifest digest mismatch for port {port!r} contract version {contract_version!r} adapter {adapter!r}: expected {expected!r} but computed {actual!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class RequiredCapabilityMissingError(PortContractError):
    """Raised at mint when a required capability is absent from the bound adapter."""

    error_code = "capability_manifest.required_capability_missing"

    def __init__(self, *, port: str, contract_version: str, adapter: str, capability: str) -> None:
        self.capability = capability
        super().__init__(
            f"Required capability {capability!r} is missing for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class CapabilityDeltaError(PortContractError):
    """Raised when a capability delta is requested for a capability the adapter declares."""

    error_code = "capability_manifest.invalid_capability_delta"

    def __init__(self, *, port: str, contract_version: str, adapter: str, capability: str) -> None:
        self.capability = capability
        super().__init__(
            f"Capability {capability!r} is declared by port {port!r} contract version {contract_version!r} adapter {adapter!r}; a capability delta may record only an absent optional capability.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class CapabilityProbeMismatchError(PortContractError):
    """Raised when declared capabilities differ from the capabilities a probe exercises."""

    error_code = "capability_manifest.capability_probe_mismatch"

    def __init__(
        self,
        *,
        port: str,
        contract_version: str,
        adapter: str,
        overclaimed: tuple[str, ...],
        undeclared: tuple[str, ...],
    ) -> None:
        self.overclaimed = overclaimed
        self.undeclared = undeclared
        details: list[str] = []
        if overclaimed:
            details.append(f"claimed but not exercised: {', '.join(overclaimed)}")
        if undeclared:
            details.append(f"exercised but not declared: {', '.join(undeclared)}")
        super().__init__(
            f"Capability probe mismatch for port {port!r} contract version {contract_version!r} adapter {adapter!r}: {'; '.join(details)}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class ProvenanceRecordError(CapabilityManifestError):
    """Raised when a per-field provenance record is invalid."""

    error_code = "capability_manifest.provenance_invalid_record"

    def __init__(self, message: str, *, field: str | None = None) -> None:
        self.field = field
        super().__init__(message)


class CollapsedProvenanceError(ProvenanceRecordError):
    """Raised when a provenance record collapses a class or lacks its required discriminator."""

    error_code = "capability_manifest.provenance_collapsed"

    def __init__(self, *, field: str, provenance: str, reason: str) -> None:
        self.provenance = provenance
        self.reason = reason
        super().__init__(
            f"Collapsed provenance record for field {field!r} ({provenance}): {reason}.",
            field=field,
        )


class AdapterFactSpecError(CapabilityManifestError):
    """Raised when adapter fact specifications are invalid."""

    error_code = "capability_manifest.provenance_invalid_fact_spec"

    def __init__(self, *, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"Invalid adapter fact specification for field {field!r}: {reason}.")


class RequiredFactMissingError(PortContractError):
    """Raised at mint when an adapter-owned required fact is missing or unavailable."""

    error_code = "capability_manifest.provenance_required_fact_missing"

    def __init__(self, *, port: str, contract_version: str, adapter: str, fact: str) -> None:
        self.fact = fact
        super().__init__(
            f"Required adapter fact {fact!r} is missing for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )


class UnknownAdapterFactError(PortContractError):
    """Raised at mint when an adapter returns a fact outside the declared fact specifications."""

    error_code = "capability_manifest.provenance_unknown_fact"

    def __init__(self, *, port: str, contract_version: str, adapter: str, fact: str) -> None:
        self.fact = fact
        super().__init__(
            f"Unknown adapter fact {fact!r} for port {port!r} contract version {contract_version!r} adapter {adapter!r}.",
            port=port,
            contract_version=contract_version,
            adapter=adapter,
        )
