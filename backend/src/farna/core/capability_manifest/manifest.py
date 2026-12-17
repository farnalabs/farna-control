"""Closed capability manifest schema for ports and adapters."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from farna.core.capability_manifest.contracts import (
    CURRENT_KIT_CONTRACT_VERSION,
    Port,
    port_contract,
    validate_contract_version,
)
from farna.core.capability_manifest.errors import (
    CapabilityDeltaError,
    CapabilityManifestError,
    ConfigurationSchemaError,
    DegradedModeError,
    DuplicateCapabilityError,
    DuplicateEventError,
    GovernanceEnvelopeError,
    ManifestDigestMismatchError,
    RequiredCapabilityMissingError,
    UnknownCapabilityError,
    UnknownGovernanceEventError,
    UnknownPortError,
)

_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"


class AdapterIdentity(BaseModel):
    """Stable adapter identity with version and content digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identifier: str = Field(min_length=1)
    version: str = Field(min_length=1)
    digest: str = Field(pattern=_DIGEST_PATTERN)


class DegradedMode(BaseModel):
    """Named reduced behaviour tied to an absent optional capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    capability: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    effect: str = Field(min_length=1)


class CredentialRequirement(BaseModel):
    """Declared credential need injected by the host-side broker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    target: str = Field(min_length=1)
    injection: Literal["host_side_broker"] = "host_side_broker"


class BundledComponent(BaseModel):
    """Bundled component carried with an adapter and its licence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    licence: str = Field(min_length=1)
    digest: str | None = Field(default=None, pattern=_DIGEST_PATTERN)


class LicenceMetadata(BaseModel):
    """Licence metadata for an adapter and any bundled components."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    licence: str = Field(min_length=1)
    bundled_components: tuple[BundledComponent, ...] = ()


class ProofReference(BaseModel):
    """Conformance kit or supported-stack proof reference for an adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["conformance_kit", "supported_stack"]
    reference: str = Field(min_length=1)
    passed: bool
    contract_version: str = Field(min_length=1)
    adapter_digest: str = Field(pattern=_DIGEST_PATTERN)
    kit_contract_version: str | None = None


class CapabilityDelta(BaseModel):
    """Recorded absence of an optional capability on a bound adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    port: Port
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    capability: str
    required: bool
    reason: str = Field(min_length=1)
    effect: str = Field(min_length=1)
    reference: str = Field(min_length=1)


class CapabilityManifest(BaseModel):
    """Closed, versioned declaration of what an adapter supplies for one port."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    port: Port
    contract_version: str = Field(min_length=1)
    adapter: AdapterIdentity
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    degraded_modes: tuple[DegradedMode, ...] = ()
    configuration_schema: dict[str, Any]
    credential_requirements: tuple[CredentialRequirement, ...] = ()
    observability_events: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    adapter_private_events: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    licence_metadata: LicenceMetadata
    proof_references: tuple[ProofReference, ...] = ()

    @field_validator("port", mode="before")
    @classmethod
    def _validate_port(cls, value: Any) -> Port:
        try:
            return Port(str(value))
        except ValueError as exc:
            raise UnknownPortError(value) from exc

    @model_validator(mode="after")
    def _validate_contract(self) -> CapabilityManifest:
        contract = port_contract(self.port)
        context = {
            "port": self.port.value,
            "contract_version": self.contract_version,
            "adapter": self.adapter.identifier,
        }
        validate_contract_version(self.contract_version, port=context["port"], adapter=context["adapter"])
        required = self._unique_capabilities(self.required_capabilities, contract.capabilities, context)
        optional = self._unique_capabilities(self.optional_capabilities, contract.capabilities, context)
        overlap = required & optional
        if overlap:
            raise DuplicateCapabilityError(**context, capability=min(overlap))
        self._validate_degraded_modes(required | optional, contract.capabilities, context)
        self._validate_configuration_schema(context)
        self._validate_events(contract.governance_events, context)
        return self

    @staticmethod
    def _unique_capabilities(
        values: tuple[str, ...],
        vocabulary: frozenset[str],
        context: dict[str, str],
    ) -> set[str]:
        seen: set[str] = set()
        for capability in values:
            if capability in seen:
                raise DuplicateCapabilityError(**context, capability=capability)
            if capability not in vocabulary:
                raise UnknownCapabilityError(**context, capability=capability)
            seen.add(capability)
        return seen

    def _validate_degraded_modes(
        self,
        supported: set[str],
        vocabulary: frozenset[str],
        context: dict[str, str],
    ) -> None:
        names: set[str] = set()
        for mode in self.degraded_modes:
            if mode.name in names:
                raise DegradedModeError(**context, mode=mode.name, capability=mode.capability, reason="degraded mode names must be unique")
            names.add(mode.name)
            if mode.capability not in vocabulary:
                raise UnknownCapabilityError(**context, capability=mode.capability)
            if mode.capability in supported:
                raise DegradedModeError(
                    **context,
                    mode=mode.name,
                    capability=mode.capability,
                    reason="degraded mode must correspond to an absent optional capability",
                )

    def _validate_configuration_schema(self, context: dict[str, str]) -> None:
        if not isinstance(self.configuration_schema, dict) or self.configuration_schema.get("type") != "object":
            raise ConfigurationSchemaError(**context, reason="configuration schema must be an object schema with type 'object'")
        try:
            json.dumps(self.configuration_schema, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ConfigurationSchemaError(**context, reason=f"configuration schema is not JSON serialisable: {exc}") from exc

    def _validate_events(self, canonical: frozenset[str], context: dict[str, str]) -> None:
        seen: set[str] = set()
        for event in self.observability_events:
            if event in seen:
                raise DuplicateEventError(**context, event=event)
            if event not in canonical:
                raise UnknownGovernanceEventError(**context, event=event)
            seen.add(event)
        private_seen: set[str] = set()
        for event in self.adapter_private_events:
            if event in private_seen:
                raise DuplicateEventError(**context, event=event)
            if event in canonical:
                raise GovernanceEnvelopeError(**context, event=event)
            private_seen.add(event)

    @property
    def supported_capabilities(self) -> frozenset[str]:
        """Capabilities the adapter declares as required or optional."""
        return frozenset(self.required_capabilities) | frozenset(self.optional_capabilities)

    @property
    def manifest_digest(self) -> str:
        """Canonical sha256 digest of the manifest content."""
        payload = self.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def claimable_as_supported(self) -> bool:
        """Whether the manifest carries a current passing conformance kit proof."""
        return any(proof.kind == "conformance_kit" and proof.passed and proof.adapter_digest == self.adapter.digest and proof.contract_version == self.contract_version and proof.kit_contract_version == CURRENT_KIT_CONTRACT_VERSION for proof in self.proof_references)


def _payload_context(payload: Mapping[str, Any]) -> tuple[Port, str]:
    raw_port = payload.get("port")
    try:
        port = Port(str(raw_port))
    except ValueError as exc:
        raise UnknownPortError(raw_port) from exc
    adapter_raw = payload.get("adapter")
    raw_identifier = adapter_raw.get("identifier") if isinstance(adapter_raw, Mapping) else None
    adapter_identifier = raw_identifier if isinstance(raw_identifier, str) and raw_identifier else "<missing>"
    raw_version = payload.get("contract_version")
    validate_contract_version(raw_version, port=port.value, adapter=adapter_identifier)
    return port, adapter_identifier


def load_capability_manifest(payload: Mapping[str, Any]) -> CapabilityManifest:
    """Load and validate a capability manifest payload, failing closed on contract mismatches."""
    if not isinstance(payload, Mapping):
        raise CapabilityManifestError("Capability manifest payload must be a mapping.")
    _payload_context(payload)
    return CapabilityManifest.model_validate(payload)


def dump_capability_manifest(manifest: CapabilityManifest) -> dict[str, Any]:
    """Serialise a capability manifest to a JSON-compatible mapping."""
    return manifest.model_dump(mode="json")


def manifest_json_schema() -> dict[str, Any]:
    """Return the JSON Schema for the closed capability manifest."""
    return CapabilityManifest.model_json_schema()


def verify_manifest_digest(manifest: CapabilityManifest, expected_digest: str) -> None:
    """Verify a recorded manifest digest against the canonical digest of the manifest."""
    actual = manifest.manifest_digest
    if actual != expected_digest:
        raise ManifestDigestMismatchError(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            adapter=manifest.adapter.identifier,
            expected=expected_digest,
            actual=actual,
        )


def prepare_manifest_for_mint(
    source: CapabilityManifest | Mapping[str, Any],
    *,
    required_capabilities: Iterable[str] = (),
) -> CapabilityManifest:
    """Validate a manifest and required capabilities before a run is minted."""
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
    validate_contract_version(manifest.contract_version, port=context["port"], adapter=context["adapter"])
    supported = manifest.supported_capabilities
    for capability in required_capabilities:
        if capability not in contract.capabilities:
            raise UnknownCapabilityError(**context, capability=capability)
        if capability not in supported:
            raise RequiredCapabilityMissingError(**context, capability=capability)
    return manifest


def capability_delta(
    manifest: CapabilityManifest,
    capability: str,
    *,
    required: bool,
    reason: str,
    effect: str,
    reference: str,
) -> CapabilityDelta | None:
    """Resolve a capability requirement into None, a named delta, or a fail-closed refusal."""
    contract = port_contract(manifest.port)
    context = {
        "port": manifest.port.value,
        "contract_version": manifest.contract_version,
        "adapter": manifest.adapter.identifier,
    }
    if capability not in contract.capabilities:
        raise UnknownCapabilityError(**context, capability=capability)
    if capability in manifest.supported_capabilities:
        if required:
            return None
        raise CapabilityDeltaError(**context, capability=capability)
    if required:
        raise RequiredCapabilityMissingError(**context, capability=capability)
    return CapabilityDelta(
        port=manifest.port,
        contract_version=manifest.contract_version,
        adapter_identifier=manifest.adapter.identifier,
        adapter_version=manifest.adapter.version,
        capability=capability,
        required=False,
        reason=reason,
        effect=effect,
        reference=reference,
    )
