"""Immutable run binding snapshot schema (SNAP-01).

One snapshot record per closed port slot: contract version, adapter identity
(identifier, version, digest), manifest digest, resolved capabilities,
capability deltas and the model identity record with per-field provenance.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from farna.binding_slots import (
    BINDING_SNAPSHOT_PROVENANCE_CLASS_VALUES,
    BINDING_SNAPSHOT_SCHEMA_VERSION,
    BINDING_SNAPSHOT_SLOT_VALUES,
)

DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"
_DIGEST_RE = re.compile(DIGEST_PATTERN)

MODEL_IDENTITY_PROVENANCE_FIELDS: tuple[str, ...] = (
    "model_requested_classes",
    "model_requested_identities",
    "model_served_identities",
    "model_identity_origins",
)

SNAPSHOT_SLOT_FIELDS: tuple[str, ...] = (
    "slot",
    "contract_version",
    "adapter_identifier",
    "adapter_version",
    "adapter_digest",
    "manifest_digest",
    "resolved_capabilities",
    "capability_deltas",
    "model_requested_classes",
    "model_requested_identities",
    "model_served_identities",
    "model_identity_origins",
    "model_identity_provenance",
    "binding_config",
)


class BindingSnapshotError(RuntimeError):
    """Fail-closed error for the run binding snapshot contract."""

    code = "binding.snapshot_error"


class BindingSnapshotValidationError(BindingSnapshotError):
    """Raised when a slot snapshot record violates the closed schema."""

    code = "binding.snapshot_invalid"


class BindingSnapshotIncompleteError(BindingSnapshotError):
    """Raised when a run's snapshot does not cover every closed slot."""

    code = "binding.snapshot_incomplete"


class BindingSnapshotMintRefusedError(BindingSnapshotError):
    """Raised when a required mint-time binding fact cannot be established."""

    code = "binding.snapshot_mint_refused"


class SnapshotProvenanceClass(StrEnum):
    """Closed per-field provenance classes for the snapshot contract."""

    OBSERVED = "observed"
    DERIVED = "derived"
    REPORTED = "reported"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class SnapshotProvenance:
    """Per-field provenance record for a snapshot model identity field."""

    provenance_class: str
    method: str | None = None
    author: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:  # NOSONAR S3776 - one schema-mapping validation pass; each branch validates one field contract
        if self.provenance_class not in BINDING_SNAPSHOT_PROVENANCE_CLASS_VALUES:
            raise BindingSnapshotValidationError(f"Unknown snapshot provenance class '{self.provenance_class}'.")
        if self.provenance_class == SnapshotProvenanceClass.OBSERVED.value:
            self._require_absent("method", self.method)
            self._require_absent("author", self.author)
            self._require_absent("reason", self.reason)
        elif self.provenance_class == SnapshotProvenanceClass.DERIVED.value:
            self._require_text("method", self.method)
            self._require_absent("author", self.author)
            self._require_absent("reason", self.reason)
        elif self.provenance_class == SnapshotProvenanceClass.REPORTED.value:
            self._require_text("author", self.author)
            self._require_absent("method", self.method)
            self._require_absent("reason", self.reason)
        else:
            self._require_text("reason", self.reason)
            self._require_absent("method", self.method)
            self._require_absent("author", self.author)

    def _require_text(self, name: str, value: str | None) -> None:
        if value is None or not value.strip():
            raise BindingSnapshotValidationError(f"{self.provenance_class} provenance requires {name}.")

    def _require_absent(self, name: str, value: str | None) -> None:
        if value is not None:
            raise BindingSnapshotValidationError(f"{self.provenance_class} provenance must not carry {name}.")

    def to_dict(self) -> dict[str, str]:
        payload: dict[str, str] = {"provenance_class": self.provenance_class}
        for key in ("method", "author", "reason"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SnapshotProvenance:
        if not isinstance(payload, Mapping):
            raise BindingSnapshotValidationError("Snapshot provenance payload must be a mapping.")
        return cls(
            provenance_class=str(payload.get("provenance_class", "")),
            method=_optional_text(payload.get("method")),
            author=_optional_text(payload.get("author")),
            reason=_optional_text(payload.get("reason")),
        )


@dataclass(frozen=True, slots=True)
class CapabilityDeltaRecord:
    """Named capability delta recorded in a slot snapshot."""

    port: str
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    capability: str
    required: bool
    reason: str
    effect: str
    reference: str

    def __post_init__(self) -> None:
        for name in (
            "port",
            "contract_version",
            "adapter_identifier",
            "adapter_version",
            "capability",
            "reason",
            "effect",
            "reference",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise BindingSnapshotValidationError(f"Capability delta field '{name}' must be a non-empty string.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "port": self.port,
            "contract_version": self.contract_version,
            "adapter_identifier": self.adapter_identifier,
            "adapter_version": self.adapter_version,
            "capability": self.capability,
            "required": self.required,
            "reason": self.reason,
            "effect": self.effect,
            "reference": self.reference,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CapabilityDeltaRecord:
        if not isinstance(payload, Mapping):
            raise BindingSnapshotValidationError("Capability delta payload must be a mapping.")
        return cls(
            port=str(payload.get("port", "")),
            contract_version=str(payload.get("contract_version", "")),
            adapter_identifier=str(payload.get("adapter_identifier", "")),
            adapter_version=str(payload.get("adapter_version", "")),
            capability=str(payload.get("capability", "")),
            required=bool(payload.get("required", False)),
            reason=str(payload.get("reason", "")),
            effect=str(payload.get("effect", "")),
            reference=str(payload.get("reference", "")),
        )


@dataclass(frozen=True, slots=True)
class SlotBindingSnapshot:
    """One immutable per-slot binding snapshot record."""

    slot: str
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    adapter_digest: str
    manifest_digest: str
    resolved_capabilities: tuple[str, ...]
    capability_deltas: tuple[CapabilityDeltaRecord, ...]
    model_requested_classes: tuple[str, ...]
    model_requested_identities: tuple[str, ...]
    model_served_identities: tuple[str, ...]
    model_identity_origins: tuple[str, ...]
    model_identity_provenance: Mapping[str, SnapshotProvenance]
    binding_config: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._validate_slot_and_scalars()
        self._validate_capabilities()
        self._validate_provenance()
        self._validate_model_identity_exclusivity()
        if not isinstance(self.binding_config, Mapping):
            raise BindingSnapshotValidationError("Slot snapshot binding_config must be a mapping.")
        object.__setattr__(self, "model_identity_provenance", dict(self.model_identity_provenance))

    def _validate_slot_and_scalars(self) -> None:
        if self.slot not in BINDING_SNAPSHOT_SLOT_VALUES:
            raise BindingSnapshotValidationError(f"Unknown binding snapshot slot '{self.slot}'.")
        for name in ("contract_version", "adapter_identifier", "adapter_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise BindingSnapshotValidationError(f"Slot snapshot field '{name}' must be a non-empty string.")
        for name in ("adapter_digest", "manifest_digest"):
            value = getattr(self, name)
            if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
                raise BindingSnapshotValidationError(f"Slot snapshot field '{name}' must be a sha256 digest.")

    def _validate_capabilities(self) -> None:
        if not isinstance(self.resolved_capabilities, tuple):
            raise BindingSnapshotValidationError("Slot snapshot resolved_capabilities must be a tuple.")
        if any(not isinstance(capability, str) or not capability.strip() for capability in self.resolved_capabilities):
            raise BindingSnapshotValidationError("Slot snapshot capabilities must be non-empty strings.")
        if len(set(self.resolved_capabilities)) != len(self.resolved_capabilities):
            raise BindingSnapshotValidationError("Slot snapshot resolved_capabilities must not contain duplicates.")
        if not isinstance(self.capability_deltas, tuple):
            raise BindingSnapshotValidationError("Slot snapshot capability_deltas must be a tuple.")

    def _validate_provenance(self) -> None:
        if not isinstance(self.model_identity_provenance, Mapping):
            raise BindingSnapshotValidationError("Slot snapshot model_identity_provenance must be a per-field provenance mapping.")
        provenance_keys = set(self.model_identity_provenance.keys())
        if provenance_keys != set(MODEL_IDENTITY_PROVENANCE_FIELDS):
            raise BindingSnapshotValidationError("Slot snapshot model_identity_provenance must carry one provenance record per model identity field.")
        for field_name in MODEL_IDENTITY_PROVENANCE_FIELDS:
            values = getattr(self, field_name)
            provenance = self.model_identity_provenance[field_name]
            if not isinstance(provenance, SnapshotProvenance):
                raise BindingSnapshotValidationError(f"Slot snapshot provenance for '{field_name}' must be a SnapshotProvenance.")
            self._validate_identity_field(field_name, values, provenance)

    def _validate_model_identity_exclusivity(self) -> None:
        if self.slot != "model_endpoint" and any(
            (
                self.model_requested_classes,
                self.model_requested_identities,
                self.model_served_identities,
                self.model_identity_origins,
            )
        ):
            raise BindingSnapshotValidationError("Only the model_endpoint slot snapshots may carry model identity values.")

    @staticmethod
    def _validate_identity_field(field_name: str, values: Any, provenance: SnapshotProvenance) -> None:
        if not isinstance(values, tuple):
            raise BindingSnapshotValidationError(f"Slot snapshot {field_name} must be a tuple.")
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise BindingSnapshotValidationError(f"Slot snapshot {field_name} values must be non-empty strings.")
        if len(set(values)) != len(values):
            raise BindingSnapshotValidationError(f"Slot snapshot {field_name} must not contain duplicate values.")
        if provenance.provenance_class == SnapshotProvenanceClass.UNAVAILABLE.value:
            if values:
                raise BindingSnapshotValidationError(f"Unavailable provenance for {field_name} must not carry values.")
        elif not values:
            raise BindingSnapshotValidationError(f"Known provenance for {field_name} requires at least one value.")

    @property
    def schema_version(self) -> str:
        return BINDING_SNAPSHOT_SCHEMA_VERSION

    def to_record(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "contract_version": self.contract_version,
            "adapter_identifier": self.adapter_identifier,
            "adapter_version": self.adapter_version,
            "adapter_digest": self.adapter_digest,
            "manifest_digest": self.manifest_digest,
            "resolved_capabilities": list(self.resolved_capabilities),
            "capability_deltas": [delta.to_dict() for delta in self.capability_deltas],
            "model_requested_classes": list(self.model_requested_classes),
            "model_requested_identities": list(self.model_requested_identities),
            "model_served_identities": list(self.model_served_identities),
            "model_identity_origins": list(self.model_identity_origins),
            "model_identity_provenance": {field_name: provenance.to_dict() for field_name, provenance in self.model_identity_provenance.items()},
            "binding_config": dict(self.binding_config),
        }

    @classmethod
    def from_record(cls, row: Any) -> SlotBindingSnapshot:
        deltas_payload = row.capability_deltas if isinstance(row.capability_deltas, list) else []
        config = row.binding_config if isinstance(row.binding_config, Mapping) else {}
        provenance_payload = row.model_identity_provenance if isinstance(row.model_identity_provenance, Mapping) else {}
        return cls(
            slot=str(row.slot),
            contract_version=str(row.contract_version),
            adapter_identifier=str(row.adapter_identifier),
            adapter_version=str(row.adapter_version),
            adapter_digest=str(row.adapter_digest),
            manifest_digest=str(row.manifest_digest),
            resolved_capabilities=tuple(str(value) for value in (row.resolved_capabilities or [])),
            capability_deltas=tuple(CapabilityDeltaRecord.from_dict(entry) for entry in deltas_payload),
            model_requested_classes=_string_tuple(row.model_requested_classes),
            model_requested_identities=_string_tuple(row.model_requested_identities),
            model_served_identities=_string_tuple(row.model_served_identities),
            model_identity_origins=_string_tuple(row.model_identity_origins),
            model_identity_provenance={str(key): SnapshotProvenance.from_dict(value) for key, value in provenance_payload.items() if isinstance(value, Mapping)},
            binding_config=dict(config),
        )


def validate_complete_slot_set(snapshots: tuple[SlotBindingSnapshot, ...]) -> None:
    """Fail closed unless every closed slot is present exactly once."""
    present = [snapshot.slot for snapshot in snapshots]
    duplicates = sorted({slot for slot in present if present.count(slot) > 1})
    if duplicates:
        raise BindingSnapshotIncompleteError(f"Run binding snapshot has duplicate slots: {', '.join(duplicates)}.")
    missing = [slot for slot in BINDING_SNAPSHOT_SLOT_VALUES if slot not in present]
    if missing:
        raise BindingSnapshotIncompleteError(f"Run binding snapshot is missing required slots: {', '.join(missing)}.")
    extra = sorted(set(present) - set(BINDING_SNAPSHOT_SLOT_VALUES))
    if extra:
        raise BindingSnapshotIncompleteError(f"Run binding snapshot has unknown slots: {', '.join(extra)}.")


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _string_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, list | tuple):
        return tuple(str(entry) for entry in value)
    return ()


__all__ = [
    "DIGEST_PATTERN",
    "MODEL_IDENTITY_PROVENANCE_FIELDS",
    "SNAPSHOT_SLOT_FIELDS",
    "BindingSnapshotError",
    "BindingSnapshotIncompleteError",
    "BindingSnapshotMintRefusedError",
    "BindingSnapshotValidationError",
    "CapabilityDeltaRecord",
    "SlotBindingSnapshot",
    "SnapshotProvenance",
    "SnapshotProvenanceClass",
    "validate_complete_slot_set",
]
