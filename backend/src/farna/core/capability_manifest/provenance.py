"""Per-field provenance records and adapter-owned fact minting for the Beta reference stack.

Per-field records carry the reference-stack vocabulary (observed, derived,
reported, unavailable); this module is distinct from the governed-run taxonomy
in ``farna.core.provenance``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from farna.core.capability_manifest.errors import (
    AdapterFactSpecError,
    CollapsedProvenanceError,
    ProvenanceRecordError,
    RequiredFactMissingError,
    UnknownAdapterFactError,
)
from farna.core.capability_manifest.manifest import CapabilityManifest

_METHOD_NAME = "a method"
_AUTHOR_NAME = "an author"
_REASON_NAME = "a reason"


class ProvenanceClass(StrEnum):
    """Closed set of per-field provenance classes."""

    OBSERVED = "observed"
    DERIVED = "derived"
    REPORTED = "reported"
    UNAVAILABLE = "unavailable"


class ProvenanceRecord(BaseModel):
    """Per-field provenance record that never collapses its class."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    provenance_class: ProvenanceClass
    value: Any = None
    method: str | None = None
    author: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_class_shape(self) -> ProvenanceRecord:
        if self.provenance_class is ProvenanceClass.OBSERVED:
            self._reject_text(self.method, name=_METHOD_NAME)
            self._reject_text(self.author, name=_AUTHOR_NAME)
            self._reject_text(self.reason, name=_REASON_NAME)
            self._require_value()
            return self
        if self.provenance_class is ProvenanceClass.DERIVED:
            self._require_text(self.method, name=_METHOD_NAME)
            self._reject_text(self.author, name=_AUTHOR_NAME)
            self._reject_text(self.reason, name=_REASON_NAME)
            self._require_value()
            return self
        if self.provenance_class is ProvenanceClass.REPORTED:
            self._require_text(self.author, name=_AUTHOR_NAME)
            self._reject_text(self.method, name=_METHOD_NAME)
            self._reject_text(self.reason, name=_REASON_NAME)
            self._require_value()
            return self
        self._require_text(self.reason, name=_REASON_NAME)
        self._reject_text(self.method, name=_METHOD_NAME)
        self._reject_text(self.author, name=_AUTHOR_NAME)
        self._reject_value()
        return self

    def _require_text(self, value: str | None, *, name: str) -> None:
        if value is None or not value.strip():
            self._raise_collapsed(f"{self.provenance_class.value} provenance requires {name}")

    def _reject_text(self, value: str | None, *, name: str) -> None:
        if value is not None:
            self._raise_collapsed(f"{self.provenance_class.value} provenance must not carry {name}")

    def _require_value(self) -> None:
        if self.value is None:
            self._raise_collapsed(f"{self.provenance_class.value} provenance requires a value")

    def _reject_value(self) -> None:
        if self.value is not None:
            self._raise_collapsed("unavailable provenance must not carry a value")

    def _raise_collapsed(self, reason: str) -> None:
        raise CollapsedProvenanceError(field=self.field, provenance=self.provenance_class.value, reason=reason)


class AdapterFactSpec(BaseModel):
    """Declaration of one adapter-owned fact and whether it is required."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    required: bool = True


def mint_adapter_facts(
    manifest: CapabilityManifest,
    specs: Iterable[AdapterFactSpec],
    facts: Mapping[str, Any],
) -> dict[str, ProvenanceRecord]:
    """Validate adapter-owned facts at mint, failing closed on a missing required fact.

    Optional facts absent from the adapter report are recorded as unavailable
    with a reason rather than zero-filled or labelled observed.
    """
    spec_list = tuple(specs)
    names: set[str] = set()
    for spec in spec_list:
        if spec.name in names:
            raise AdapterFactSpecError(field=spec.name, reason="adapter fact specifications declare a duplicate name")
        names.add(spec.name)
    extra = sorted(set(facts) - names)
    if extra:
        raise UnknownAdapterFactError(
            port=manifest.port.value,
            contract_version=manifest.contract_version,
            adapter=manifest.adapter.identifier,
            fact=extra[0],
        )
    records: dict[str, ProvenanceRecord] = {}
    for spec in spec_list:
        raw = facts.get(spec.name)
        if raw is None:
            if spec.required:
                raise RequiredFactMissingError(
                    port=manifest.port.value,
                    contract_version=manifest.contract_version,
                    adapter=manifest.adapter.identifier,
                    fact=spec.name,
                )
            records[spec.name] = ProvenanceRecord(
                field=spec.name,
                provenance_class=ProvenanceClass.UNAVAILABLE,
                reason=f"Adapter {manifest.adapter.identifier!r} did not report optional fact {spec.name!r}.",
            )
            continue
        record = _coerce_record(raw, expected_field=spec.name)
        if spec.required and record.provenance_class is ProvenanceClass.UNAVAILABLE:
            raise RequiredFactMissingError(
                port=manifest.port.value,
                contract_version=manifest.contract_version,
                adapter=manifest.adapter.identifier,
                fact=spec.name,
            )
        records[spec.name] = record
    return records


def _coerce_record(raw: Any, *, expected_field: str) -> ProvenanceRecord:
    if isinstance(raw, ProvenanceRecord):
        record = raw
    elif isinstance(raw, Mapping):
        record = ProvenanceRecord.model_validate(raw)
    else:
        raise ProvenanceRecordError(
            f"Adapter fact {expected_field!r} must be a provenance record or mapping.",
            field=expected_field,
        )
    if record.field != expected_field:
        raise ProvenanceRecordError(
            f"Adapter fact {expected_field!r} carries a provenance record for field {record.field!r}.",
            field=expected_field,
        )
    return record


__all__ = [
    "AdapterFactSpec",
    "ProvenanceClass",
    "ProvenanceRecord",
    "mint_adapter_facts",
]
