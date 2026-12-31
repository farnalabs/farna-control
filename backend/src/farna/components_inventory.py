"""Components inventory generated from the pinned version manifest.

The Components page lists the installed components declared in the pinned
version manifest (``farna.version_manifest``): each component's version or
version source, digest, licence and licence or notices links, pin source,
supported stack tuple, capability deltas and curatorial health. The inventory is not hand-maintained: it is
rendered from the version manifest by
``scripts/generate_components_inventory.py`` into the committed artifact
``components_inventory.json`` beside this module, and the drift check fails when
the committed artifact diverges from a fresh render of the manifest.

Curatorial health is a curation signal about the component record (whether the
record is complete and whether a curator note is open), never a readiness
assessment of a running installation.

Capability deltas reuse :class:`farna.capability_delta.CapabilityDelta`, so an
absent or degraded capability carries the same named record shape the run
snapshot records: port, contract version, adapter identity and version,
capability, required or optional, reason, effect and reference. The inventory
adds a plain-language ``source_identity`` derived from the adapter identity and
port name, and each delta is rendered as one plain sentence naming the source,
the capability and its effect. Every delta field is validated; a missing or
blank field raises :class:`ComponentsInventoryError` instead of rendering an
empty or unknown state.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from farna.capability_delta import CapabilityDelta
from farna.port_contracts import Port
from farna.reference_bindings import REFERENCE_ADAPTER_VERSION
from farna.version_manifest import (
    TUPLE_VERSION_KEYS,
    Component,
    ComponentCompatibility,
    FarnaRouterComponent,
    StackTuple,
    VersionManifest,
    licence_url_problem,
    load_manifest,
)
from farna.version_manifest import CapabilityDelta as ManifestCapabilityDelta

SCHEMA_VERSION: Final = 3
INVENTORY_FILENAME: Final[str] = "components_inventory.json"
CURATORIAL_HEALTH_SIGNAL: Final[str] = "curation_only"
CURATORIAL_HEALTH_NOTE: Final[str] = "Curatorial health is a curation signal about the component record, not a readiness assessment."
FieldProvenanceClass = Literal["declared", "derived"]
COMPONENT_COMPATIBILITY_RECORD_FIELD_PROVENANCE: Final[dict[str, FieldProvenanceClass]] = {
    "stack_tuple": "declared",
    "stack_name": "declared",
    "stack_status": "declared",
    "stack_versions": "declared",
    "status": "declared",
    "compatible": "derived",
    "versions": "declared",
    "reason": "declared",
    "reference": "derived",
}


class ComponentsInventoryError(ValueError):
    """The components inventory cannot be built or loaded honestly."""


class CuratorialHealth(BaseModel):
    """Curation signal for one component record (never a readiness check)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["complete", "needs_attention", "pending"]
    reasons: tuple[str, ...] = ()


class LicenceLinkRecord(BaseModel):
    """One licence or notices link for an installed component."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    licence: str
    url: str

    @model_validator(mode="after")
    def _validate_url(self) -> LicenceLinkRecord:
        if not self.licence.strip():
            raise ValueError("licence link licence must be non-empty")
        problem = licence_url_problem(self.url)
        if problem is not None:
            raise ValueError(f"licence link {self.url!r} {problem}")
        return self


class ComponentCompatibilityRecord(BaseModel):
    """One component compatibility declaration published on the Components page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stack_tuple: str
    stack_name: str
    stack_status: Literal["supported", "not_yet_supported", "planned"]
    stack_versions: dict[str, str | None] = Field(default_factory=dict)
    status: Literal["compatible", "incompatible"]
    compatible: bool
    versions: tuple[str, ...] = ()
    reason: str | None = None
    reference: str
    provenance: Literal["declared"] = "declared"
    field_provenance: dict[str, FieldProvenanceClass]

    @model_validator(mode="after")
    def _validate_field_provenance(self) -> ComponentCompatibilityRecord:
        if self.field_provenance != COMPONENT_COMPATIBILITY_RECORD_FIELD_PROVENANCE:
            raise ValueError("component compatibility field_provenance must cover every declared field with its provenance class")
        if self.compatible != (self.status == "compatible"):
            raise ValueError("component compatibility compatible flag must match status")
        if self.compatible and self.stack_status != "supported":
            raise ValueError("component compatibility compatible declaration must name a supported stack tuple")
        if self.compatible:
            if not self.versions:
                raise ValueError("component compatibility compatible declaration must record at least one declared version")
            if any(not version.strip() for version in self.versions):
                raise ValueError("component compatibility compatible declaration must not record a blank version")
            if len(set(self.versions)) != len(self.versions):
                raise ValueError("component compatibility compatible declaration must not repeat a declared version")
            if self.reason is not None:
                raise ValueError("component compatibility compatible declaration must not record a reason")
        else:
            if self.versions:
                raise ValueError("component compatibility incompatible declaration must not list compatible versions")
            if self.reason is None or not self.reason.strip():
                raise ValueError("component compatibility incompatible declaration must record a reason")
        if not self.reference.strip():
            raise ValueError("component compatibility declaration must record a non-empty reference")
        if not self.stack_name.strip():
            raise ValueError("component compatibility declaration must record a non-empty stack name")
        return self


class ComponentRecord(BaseModel):
    """One installed component shown on the Components page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    status: Literal["present", "pending"]
    version: str | None = None
    version_source: str | None = None
    digest: str | None = None
    digest_pinned: bool
    licence: str
    licence_links: tuple[LicenceLinkRecord, ...] = Field(min_length=1)
    pin_source: str | None = None
    note: str | None = None
    pending_reason: str | None = None
    curatorial_health: CuratorialHealth
    compatibility: tuple[ComponentCompatibilityRecord, ...]

    @model_validator(mode="after")
    def _validate_component_identity(self) -> ComponentRecord:
        if not self.id.strip():
            raise ValueError("component id must be non-empty")
        if not self.name.strip():
            raise ValueError("component name must be non-empty")
        if not self.licence.strip():
            raise ValueError("component licence must be non-empty")
        if self.status == "pending":
            if self.pending_reason is None or not self.pending_reason.strip():
                raise ValueError("pending component must record a pending reason")
            if self.curatorial_health.state != "pending":
                raise ValueError("pending component curatorial health must be pending")
        if self.status == "present" and self.curatorial_health.state == "pending":
            raise ValueError("present component curatorial health must not be pending")
        return self


class StackTupleRecord(BaseModel):
    """One declared stack tuple and its versions from the version manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    milestone: Literal["Beta", "v1", "Later"]
    status: Literal["supported", "not_yet_supported", "planned"]
    versions: dict[str, str | None] = Field(default_factory=dict)
    support_window: str | None = None
    repository_probe: str | None = None
    declined_outcome: str | None = None
    proof_cell: str | None = None
    pending_reason: str | None = None


class ReferenceStackRecord(BaseModel):
    """The reference stack name, version and supported stack tuple."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    version: str
    stack_tuple: str


class ComponentCapabilityDeltaRecord(BaseModel):
    """One named capability delta, in the shared capability-delta record shape."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    port: str
    contract_version: str
    adapter_identifier: str
    adapter_version: str
    capability: str
    requirement: Literal["required", "optional"]
    reason: str
    effect: str
    reference: str
    source_identity: str


class ComponentsInventory(BaseModel):
    """The generated Components inventory payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[3]
    reference_stack: ReferenceStackRecord
    supported_stack_tuples: tuple[StackTupleRecord, ...] = ()
    declared_stack_tuples: tuple[StackTupleRecord, ...] = ()
    components: tuple[ComponentRecord, ...] = ()
    capability_deltas: tuple[ComponentCapabilityDeltaRecord, ...] = ()
    curatorial_health_signal: Literal["curation_only"] = "curation_only"
    curatorial_health_note: str = CURATORIAL_HEALTH_NOTE

    @model_validator(mode="after")
    def _validate_stack_tuple_partition(self) -> ComponentsInventory:
        if any(stack.status != "supported" for stack in self.supported_stack_tuples):
            raise ValueError("supported_stack_tuples must contain only supported stack tuples")
        if any(stack.status == "supported" for stack in self.declared_stack_tuples):
            raise ValueError("declared_stack_tuples must not contain a supported stack tuple")
        stack_ids = [stack.id for stack in (*self.supported_stack_tuples, *self.declared_stack_tuples)]
        if len(stack_ids) != len(set(stack_ids)):
            raise ValueError("stack tuple ids must be unique across the Components inventory")
        for stack in (*self.supported_stack_tuples, *self.declared_stack_tuples):
            if not stack.id.strip():
                raise ValueError("stack tuple id must be non-empty")
            if not stack.name.strip():
                raise ValueError("stack tuple name must be non-empty")
        self._validate_component_compatibility_records(
            {stack.id: stack for stack in (*self.supported_stack_tuples, *self.declared_stack_tuples)},
        )
        return self

    def _validate_component_compatibility_records(self, stack_by_id: dict[str, StackTupleRecord]) -> None:
        component_ids = [component.id for component in self.components]
        if len(component_ids) != len(set(component_ids)):
            raise ValueError("component ids must be unique")
        for component in self.components:
            declared_ids = [declaration.stack_tuple for declaration in component.compatibility]
            if len(declared_ids) != len(set(declared_ids)):
                raise ValueError(f"component {component.id!r} declares compatibility for a stack tuple more than once")
            missing = sorted(set(stack_by_id) - set(declared_ids))
            if missing:
                raise ValueError(f"component {component.id!r} must declare compatibility for every declared stack tuple; missing: {', '.join(missing)}")
            for declaration in component.compatibility:
                self._validate_declaration_matches_stack(component.id, declaration, stack_by_id.get(declaration.stack_tuple))

    @staticmethod
    def _validate_declaration_matches_stack(component_id: str, declaration: ComponentCompatibilityRecord, stack: StackTupleRecord | None) -> None:
        if stack is None or stack.status != declaration.stack_status:
            raise ValueError(f"component {component_id!r} compatibility stack_status must match the declared stack tuple {declaration.stack_tuple!r}")
        if stack.name != declaration.stack_name:
            raise ValueError(f"component {component_id!r} compatibility stack_name must match the declared stack tuple {declaration.stack_tuple!r}")
        expected_versions = {key: stack.versions.get(key) for key in TUPLE_VERSION_KEYS}
        if declaration.stack_versions != expected_versions:
            raise ValueError(f"component {component_id!r} compatibility stack_versions must match the declared stack tuple {declaration.stack_tuple!r}")


def _require_text(value: str | None, label: str) -> str:
    if value is None or not value.strip():
        raise ComponentsInventoryError(f"{label} must record a non-empty value")
    return value


def _require_licence_url(value: str | None, label: str) -> str:
    if value is None or not value.strip():
        raise ComponentsInventoryError(f"{label} must record a licence or notices link")
    problem = licence_url_problem(value)
    if problem is not None:
        raise ComponentsInventoryError(f"{label} licence link {value!r} {problem}")
    return value


def _curatorial_health(
    *,
    status: str,
    version: str | None,
    version_source: str | None,
    digest: str | None,
    note: str | None,
    pending_reason: str | None,
) -> CuratorialHealth:
    if status == "pending":
        return CuratorialHealth(state="pending", reasons=(_require_text(pending_reason, "pending component pending_reason"),))
    reasons: list[str] = []
    if digest is None:
        reasons.append("image digest is not pinned")
    if note is not None and note.strip():
        reasons.append("curator note recorded")
    if not (version and version.strip()) and not (version_source and version_source.strip()):
        reasons.append("version is not recorded")
    if reasons:
        return CuratorialHealth(state="needs_attention", reasons=tuple(reasons))
    return CuratorialHealth(state="complete")


def _component_compatibility_records(
    *,
    component_id: str,
    compatibility: tuple[ComponentCompatibility, ...],
    stacks_by_id: dict[str, StackTuple],
    reference_prefix: str,
) -> tuple[ComponentCompatibilityRecord, ...]:
    records: list[ComponentCompatibilityRecord] = []
    seen: set[str] = set()
    for declaration in compatibility:
        stack = stacks_by_id.get(declaration.stack_tuple)
        if stack is None:
            raise ComponentsInventoryError(f"component {component_id!r} compatibility declaration names unknown stack tuple {declaration.stack_tuple!r}")
        if declaration.stack_tuple in seen:
            raise ComponentsInventoryError(f"component {component_id!r} declares compatibility for stack tuple {declaration.stack_tuple!r} more than once")
        seen.add(declaration.stack_tuple)
        compatible = declaration.status == "compatible"
        reason = declaration.reason
        if compatible and stack.status != "supported":
            raise ComponentsInventoryError(
                f"component {component_id!r} declares compatible compatibility for stack tuple {declaration.stack_tuple!r} but the stack tuple has status {stack.status!r}; only a supported stack tuple may be declared compatible",
            )
        if not compatible:
            reason = _require_text(reason, f"component {component_id!r} incompatible compatibility declaration for {declaration.stack_tuple!r} reason")
            if declaration.versions:
                raise ComponentsInventoryError(f"component {component_id!r} incompatible compatibility declaration for {declaration.stack_tuple!r} must not list compatible versions")
        else:
            if reason is not None:
                raise ComponentsInventoryError(f"component {component_id!r} compatible compatibility declaration for {declaration.stack_tuple!r} must not record a reason")
            if not declaration.versions:
                raise ComponentsInventoryError(f"component {component_id!r} compatible compatibility declaration for {declaration.stack_tuple!r} must record an exact version")
            if any(not value.strip() for value in declaration.versions):
                raise ComponentsInventoryError(f"component {component_id!r} compatible compatibility declaration for {declaration.stack_tuple!r} records a blank version")
            if len(set(declaration.versions)) != len(declaration.versions):
                raise ComponentsInventoryError(f"component {component_id!r} compatible compatibility declaration for {declaration.stack_tuple!r} repeats a version")
        records.append(
            ComponentCompatibilityRecord(
                stack_tuple=declaration.stack_tuple,
                stack_name=stack.name,
                stack_status=stack.status,
                stack_versions={key: stack.versions.get(key) for key in TUPLE_VERSION_KEYS},
                status=declaration.status,
                compatible=compatible,
                versions=declaration.versions,
                reason=reason,
                reference=f"{reference_prefix}.compatibility:{declaration.stack_tuple}",
                field_provenance=dict(COMPONENT_COMPATIBILITY_RECORD_FIELD_PROVENANCE),
            )
        )
    missing = sorted(set(stacks_by_id) - seen)
    if missing:
        raise ComponentsInventoryError(f"component {component_id!r} must declare compatibility for every declared stack tuple; missing: {', '.join(missing)}")
    return tuple(records)


def _component_record(component: Component, stacks_by_id: dict[str, StackTuple]) -> ComponentRecord:
    label = f"component {component.id!r}"
    licence = _require_text(component.licence, f"{label} licence")
    return ComponentRecord(
        id=_require_text(component.id, f"{label} id"),
        name=_require_text(component.name, f"{label} name"),
        status=component.status,
        version=component.version,
        version_source=component.version_source,
        digest=component.digest,
        digest_pinned=component.digest is not None,
        licence=licence,
        licence_links=(LicenceLinkRecord(licence=licence, url=_require_licence_url(component.licence_url, label)),),
        pin_source=component.pin_source,
        note=component.note,
        pending_reason=component.pending_reason,
        curatorial_health=_curatorial_health(
            status=component.status,
            version=component.version,
            version_source=component.version_source,
            digest=component.digest,
            note=component.note,
            pending_reason=component.pending_reason,
        ),
        compatibility=_component_compatibility_records(
            component_id=component.id,
            compatibility=component.compatibility,
            stacks_by_id=stacks_by_id,
            reference_prefix=f"version_manifest.components.{component.id}",
        ),
    )


def _router_record(router: FarnaRouterComponent, stacks_by_id: dict[str, StackTuple]) -> ComponentRecord:
    label = f"component {router.id!r}"
    wrapped = _require_text(router.wrapped_gateway_licence, f"{label} wrapped gateway licence")
    wrapper = _require_text(router.wrapper_licence, f"{label} wrapper licence")
    wrapped_label = f"{wrapped} (wrapped gateway)"
    wrapper_label = f"{wrapper} (wrapper)"
    licence = f"{wrapped_label}; {wrapper_label}"
    return ComponentRecord(
        id=_require_text(router.id, f"{label} id"),
        name=_require_text(router.name, f"{label} name"),
        status=router.status,
        version=router.version,
        version_source=None,
        digest=router.digest,
        digest_pinned=router.digest is not None,
        licence=licence,
        licence_links=(
            LicenceLinkRecord(licence=wrapped_label, url=_require_licence_url(router.wrapped_gateway_licence_url, f"{label} wrapped gateway")),
            LicenceLinkRecord(licence=wrapper_label, url=_require_licence_url(router.wrapper_licence_url, f"{label} wrapper")),
        ),
        pin_source=router.pin_source,
        note=router.note,
        pending_reason=router.pending_reason,
        curatorial_health=_curatorial_health(
            status=router.status,
            version=router.version,
            version_source=None,
            digest=router.digest,
            note=router.note,
            pending_reason=router.pending_reason,
        ),
        compatibility=_component_compatibility_records(
            component_id=router.id,
            compatibility=router.compatibility,
            stacks_by_id=stacks_by_id,
            reference_prefix="version_manifest.farna_router",
        ),
    )


def _stack_tuple_record(stack: StackTuple) -> StackTupleRecord:
    return StackTupleRecord(
        id=stack.id,
        name=stack.name,
        milestone=stack.milestone,
        status=stack.status,
        versions={key: stack.versions.get(key) for key in TUPLE_VERSION_KEYS},
        support_window=stack.support_window,
        repository_probe=stack.repository_probe,
        declined_outcome=stack.declined_outcome,
        proof_cell=stack.proof_cell,
        pending_reason=stack.pending_reason,
    )


def _source_identity(port: str, adapter: str) -> str:
    return f"{adapter} {port.replace('_', ' ')}"


def _capability_delta_record(manifest: VersionManifest, index: int, delta: ManifestCapabilityDelta) -> ComponentCapabilityDeltaRecord:
    label = f"capability delta #{index + 1}"
    port = _require_text(delta.port, f"{label} port")
    adapter = _require_text(delta.adapter, f"{label} adapter")
    capability = _require_text(delta.capability, f"{label} capability")
    requirement = _require_text(delta.requirement, f"{label} requirement")
    if requirement not in {"required", "optional"}:
        raise ComponentsInventoryError(f"{label} requirement {requirement!r} must be 'required' or 'optional'")
    capability_entry = next(
        (entry for entry in manifest.capabilities if entry.port == port and entry.adapter == adapter),
        None,
    )
    if capability_entry is None:
        raise ComponentsInventoryError(f"{label} names capability source {adapter!r} for {port!r} but no capability declaration records it")
    try:
        record = CapabilityDelta(
            port=Port(port),
            contract_version=_require_text(capability_entry.contract_version, f"{label} contract_version"),
            adapter_identifier=adapter,
            adapter_version=REFERENCE_ADAPTER_VERSION,
            capability=capability,
            required=requirement == "required",
            reason=_require_text(delta.reason, f"{label} reason"),
            effect=_require_text(delta.effect, f"{label} effect"),
            reference=f"version_manifest.capability_deltas:{port}:{adapter}:{capability}",
        )
    except (ValueError, ValidationError) as exc:
        raise ComponentsInventoryError(f"{label} is not a valid capability delta record: {exc}") from exc
    row = record.display_row()
    return ComponentCapabilityDeltaRecord(
        port=row["port"],
        contract_version=row["contract_version"],
        adapter_identifier=row["adapter_identifier"],
        adapter_version=row["adapter_version"],
        capability=row["capability"],
        requirement=row["requirement"],
        reason=row["reason"],
        effect=row["effect"],
        reference=row["reference"],
        source_identity=_source_identity(row["port"], row["adapter_identifier"]),
    )


def build_components_inventory(manifest: VersionManifest | None = None) -> ComponentsInventory:
    """Build the Components inventory from *manifest* (default: the packaged manifest)."""
    resolved = load_manifest() if manifest is None else manifest
    stacks_by_id = {stack.id: stack for stack in resolved.supported_stacks}
    component_records = [_component_record(component, stacks_by_id) for component in resolved.components]
    component_records.append(_router_record(resolved.farna_router, stacks_by_id))
    components = tuple(component_records)
    stack_tuples = tuple(_stack_tuple_record(stack) for stack in resolved.supported_stacks)
    supported = tuple(stack for stack in stack_tuples if stack.status == "supported")
    declared = tuple(stack for stack in stack_tuples if stack.status != "supported")
    deltas = tuple(_capability_delta_record(resolved, index, delta) for index, delta in enumerate(resolved.capability_deltas))
    return ComponentsInventory(
        schema_version=SCHEMA_VERSION,
        reference_stack=ReferenceStackRecord(
            id=resolved.reference_stack.id,
            name=resolved.reference_stack.name,
            version=resolved.reference_stack.version,
            stack_tuple=resolved.reference_stack.stack_tuple,
        ),
        supported_stack_tuples=supported,
        declared_stack_tuples=declared,
        components=components,
        capability_deltas=deltas,
    )


def render_components_inventory(manifest: VersionManifest | None = None) -> str:
    """Render the deterministic committed inventory artifact text."""
    inventory = build_components_inventory(manifest)
    return json.dumps(inventory.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"


def inventory_path() -> Path:
    """Return the committed generated inventory artifact path."""
    return Path(__file__).with_name(INVENTORY_FILENAME)


def write_components_inventory(path: Path, manifest: VersionManifest | None = None) -> None:
    """Write the generated inventory artifact to *path*."""
    try:
        path.write_text(render_components_inventory(manifest), encoding="utf-8")
    except OSError as exc:
        raise ComponentsInventoryError(f"cannot write components inventory {path}: {exc}") from exc


def load_generated_components_inventory(path: Path | None = None) -> ComponentsInventory:
    """Load and validate the committed generated inventory artifact."""
    resolved = inventory_path() if path is None else path
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise ComponentsInventoryError(f"cannot read components inventory {resolved}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ComponentsInventoryError(f"components inventory {resolved} is not valid JSON: {exc}") from exc
    try:
        return ComponentsInventory.model_validate(data)
    except ValidationError as exc:
        raise ComponentsInventoryError(f"components inventory {resolved} does not match the schema: {exc}") from exc


def inventory_problems(committed_text: str, manifest: VersionManifest | None = None) -> list[str]:
    """Return the drift problems for *committed_text* against a fresh render of the manifest."""
    fresh = render_components_inventory(manifest)
    if committed_text == fresh:
        return []
    committed_lines = committed_text.splitlines()
    fresh_lines = fresh.splitlines()
    first_difference = next(
        (
            (index + 1, committed_lines[index] if index < len(committed_lines) else "<missing>", fresh_lines[index] if index < len(fresh_lines) else "<missing>")
            for index in range(max(len(committed_lines), len(fresh_lines)))
            if (committed_lines[index] if index < len(committed_lines) else None) != (fresh_lines[index] if index < len(fresh_lines) else None)
        ),
        None,
    )
    if first_difference is None:
        return ["components inventory differs from a fresh render only in trailing line endings; run scripts/generate_components_inventory.py --write"]
    return [f"components inventory diverges from the version manifest at line {first_difference[0]}: committed={first_difference[1]!r}, fresh={first_difference[2]!r}; run scripts/generate_components_inventory.py --write"]


__all__ = [
    "COMPONENT_COMPATIBILITY_RECORD_FIELD_PROVENANCE",
    "CURATORIAL_HEALTH_NOTE",
    "CURATORIAL_HEALTH_SIGNAL",
    "INVENTORY_FILENAME",
    "SCHEMA_VERSION",
    "ComponentCapabilityDeltaRecord",
    "ComponentCompatibilityRecord",
    "ComponentRecord",
    "ComponentsInventory",
    "ComponentsInventoryError",
    "CuratorialHealth",
    "FieldProvenanceClass",
    "LicenceLinkRecord",
    "ReferenceStackRecord",
    "StackTupleRecord",
    "build_components_inventory",
    "inventory_path",
    "inventory_problems",
    "load_generated_components_inventory",
    "render_components_inventory",
    "write_components_inventory",
]
