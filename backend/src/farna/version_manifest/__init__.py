"""Pinned version manifest for the reference stack and its generated tables.

The manifest (``manifest.yaml`` in this package) is the single source of truth
for the named reference-stack bindings (one default adapter per closed port),
the named Beta proof and additional named bindings for the tracker,
source-host, rules-projection, agent-runtime and model-endpoint ports, the
supported-stack tuples and proof cells, the component inventory and digests,
the bundled Farna Router digest, the CI cell matrix base cell and the capability
declarations. The committed
tables in ``docs/version-manifest.md`` are generated from it by
``scripts/generate_version_manifest_tables.py`` and drift-checked.

Validation is honest by construction: a tuple is only rendered in the
supported-stack table when it records exact versions for every tuple tool, a
support window, the repository probe and declined outcomes, and a referenced
proof cell whose status is ``passed``. A tuple that lacks any of those stays out
of the supported table and must state why it is not supported. A capability
delta must carry every field that gives it meaning, every component must record
an https licence or notices link, and a component digest must be a well-formed
sha256 digest.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from farna.port_contracts import Port, registered_ports
from farna.topology_support import DeferredTopologyError, validate_declared_packaging_shape, validate_supported_topologies

SCHEMA_VERSION: Final[int] = 1
MANIFEST_FILE: Final[str] = "manifest.yaml"

TUPLE_VERSION_KEYS: Final[tuple[str, ...]] = ("language", "toolchain", "package_manager", "test", "lint")
_LICENCE_HTTP_URL_ADAPTER: Final[TypeAdapter[AnyHttpUrl]] = TypeAdapter(AnyHttpUrl)
_HTTPS_URL_PROBLEM: Final[str] = "must be an https URL"
REQUIRED_COMPONENT_IDS: Final[frozenset[str]] = frozenset(
    {
        "control_plane",
        "worker",
        "postgres",
        "queue",
        "runner_service",
        "per_run_job_container",
        "enforcement_sidecar",
        "farna_router",
    }
)
REQUIRED_DELTA_FIELDS: Final[tuple[str, ...]] = ("port", "adapter", "capability", "requirement", "reason", "effect")
REQUIRED_BETA_PROOF_PORTS: Final[frozenset[str]] = frozenset(
    {
        Port.TRACKER.value,
        Port.SOURCE_HOST.value,
        Port.RULES_PROJECTION.value,
    },
)

_EXACT_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^\d+(?:\.\d+)+(?:[-+][0-9A-Za-z][0-9A-Za-z.-]*)?$")
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$")


class VersionManifestError(ValueError):
    """The version manifest is invalid, or the generated tables cannot be verified."""


class StackTuple(BaseModel):
    """One declared stack tuple, supported or explicitly not yet supported."""

    model_config = ConfigDict(frozen=True, extra="forbid")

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


class ComponentCompatibility(BaseModel):
    """One component's compatibility declaration for a declared stack tuple."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stack_tuple: str
    status: Literal["compatible", "incompatible"]
    versions: tuple[str, ...] = ()
    reason: str | None = None


class Component(BaseModel):
    """One installed component boundary in the reference stack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    status: Literal["present", "pending"]
    version: str | None = None
    version_source: str | None = None
    digest: str | None = None
    licence: str
    licence_url: str
    pin_source: str | None = None
    note: str | None = None
    pending_reason: str | None = None
    compatibility: tuple[ComponentCompatibility, ...]


class FarnaRouterComponent(BaseModel):
    """The bundled Farna Router gateway component and its digest pin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = "farna_router"
    name: str
    status: Literal["present", "pending"]
    version: str | None = None
    digest: str | None = None
    wrapped_gateway_licence: str
    wrapped_gateway_licence_url: str
    wrapper_licence: str
    wrapper_licence_url: str
    pin_source: str | None = None
    note: str | None = None
    pending_reason: str | None = None
    compatibility: tuple[ComponentCompatibility, ...]


class CapabilityManifest(BaseModel):
    """One adapter capability declaration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    port: str
    adapter: str
    contract_version: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    status: Literal["pending", "supported"] = "pending"
    proof: str | None = None
    pending_reason: str | None = None


class CapabilityDelta(BaseModel):
    """One recorded capability delta; every meaningful field is required."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    port: str | None = None
    adapter: str | None = None
    capability: str | None = None
    requirement: str | None = None
    reason: str | None = None
    effect: str | None = None


class ReferenceStackBinding(BaseModel):
    """One default binding of the Beta reference stack for a closed port."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    port: str
    adapter: str


class ReferenceStack(BaseModel):
    """The named default set of bindings for every closed port."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    version: str
    stack_tuple: str
    bindings: tuple[ReferenceStackBinding, ...]


class ProofCell(BaseModel):
    """A named end-to-end proof cell and the honest status of its proof."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: Literal["base_end_to_end"]
    stack: str
    status: Literal["passed", "not_run", "failed"]
    evidence: str | None = None
    note: str | None = None


class BetaProofBinding(BaseModel):
    """One named binding declared for a closed port."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    port: str
    adapter: str
    role: Literal["beta_proof", "additional_named"] = "beta_proof"
    contract_version: str = "1.0"


class CiBaseCell(BaseModel):
    """The single base end-to-end cell named in the version manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    packaging_shape: str
    stack: str


class CiMatrixDeclaration(BaseModel):
    """The version manifest's declaration of the CI cell matrix base cell."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_cell: CiBaseCell


class VersionManifest(BaseModel):
    """The validated content of the pinned version manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    supported_stacks: tuple[StackTuple, ...]
    reference_stack: ReferenceStack
    proof_cells: tuple[ProofCell, ...] = ()
    components: tuple[Component, ...]
    farna_router: FarnaRouterComponent
    ci_matrix: CiMatrixDeclaration
    bindings: tuple[BetaProofBinding, ...] = ()
    capabilities: tuple[CapabilityManifest, ...] = ()
    capability_deltas: tuple[CapabilityDelta, ...] = ()


def _require_text(value: str | None, message: str) -> None:
    if value is None or not value.strip():
        raise VersionManifestError(message)


def is_exact_version(value: str) -> bool:
    """Return whether *value* is an exact numeric version with no surrounding whitespace."""
    return value == value.strip() and _EXACT_VERSION_RE.fullmatch(value) is not None


def _validate_version_value(label: str, key: str, value: str) -> None:
    if not is_exact_version(value):
        raise VersionManifestError(f"{label} {key} version {value!r} is not an exact numeric version")


def validate_passing_proof_cell(proof_cells: Mapping[str, ProofCell], proof_cell_id: str, *, label: str) -> ProofCell:
    """Return the declared proof cell only when it is a passing proof cell with evidence."""
    proof = proof_cells.get(proof_cell_id)
    if proof is None:
        raise VersionManifestError(f"{label} proof cell {proof_cell_id!r} is not a declared passing proof cell")
    if proof.status != "passed":
        raise VersionManifestError(f"{label} proof cell {proof.id!r} has status {proof.status!r}, not a passing proof cell")
    if proof.evidence is None or not proof.evidence.strip():
        raise VersionManifestError(f"{label} proof cell {proof.id!r} has status 'passed' but records no evidence")
    return proof


def _validate_supported_stack_tuple(stack: StackTuple, proof_cells: Mapping[str, ProofCell]) -> None:
    for key in TUPLE_VERSION_KEYS:
        if stack.versions.get(key) is None:
            raise VersionManifestError(f"supported stack {stack.id!r} must record an exact {key} version")
    prefix = f"supported stack {stack.id!r}"
    _require_text(stack.support_window, f"{prefix} must record a support window")
    _require_text(stack.repository_probe, f"{prefix} must record the repository probe outcome")
    _require_text(stack.declined_outcome, f"{prefix} must record the declined outcome")
    _require_text(stack.proof_cell, f"{prefix} must record a passing proof cell")
    proof_cell_id = stack.proof_cell or ""
    proof = validate_passing_proof_cell(proof_cells, proof_cell_id, label=prefix)
    if proof.stack != stack.id:
        raise VersionManifestError(f"{prefix} proof cell {proof.id!r} belongs to stack {proof.stack!r}")


def _validate_declared_stack_proof(stack: StackTuple, proof_cells: dict[str, ProofCell]) -> None:
    if stack.proof_cell is not None:
        proof = proof_cells.get(stack.proof_cell)
        if proof is None:
            raise VersionManifestError(f"stack {stack.id!r} references unknown proof cell {stack.proof_cell!r}")
        if proof.stack != stack.id:
            raise VersionManifestError(f"stack {stack.id!r} proof cell {proof.id!r} belongs to stack {proof.stack!r}")
    _require_text(stack.pending_reason, f"stack {stack.id!r} with status {stack.status!r} must state why it is not supported")


def _validate_stack_tuple(stack: StackTuple, proof_cells: dict[str, ProofCell]) -> None:
    unknown = sorted(set(stack.versions) - set(TUPLE_VERSION_KEYS))
    if unknown:
        raise VersionManifestError(f"stack {stack.id!r} declares unknown version key(s): {', '.join(unknown)}")
    for key, raw in stack.versions.items():
        if raw is not None:
            _validate_version_value(f"stack {stack.id!r}", key, raw)
    if stack.status == "supported":
        _validate_supported_stack_tuple(stack, proof_cells)
        return
    _validate_declared_stack_proof(stack, proof_cells)


def _validate_reference_stack(reference: ReferenceStack, stack_ids: set[str]) -> None:
    _require_text(reference.id, "reference stack must record an id")
    _require_text(reference.name, "reference stack must record a name")
    _require_text(reference.version, "reference stack must record a version")
    _validate_version_value("reference stack", "tuple", reference.version)
    _require_text(reference.stack_tuple, "reference stack must record a stack tuple id")
    if reference.stack_tuple not in stack_ids:
        raise VersionManifestError(f"reference stack stack tuple {reference.stack_tuple!r} is not a declared stack tuple id")
    if not reference.bindings:
        raise VersionManifestError("reference stack must bind every closed port")
    known_ports = [port.value for port in registered_ports()]
    seen: set[str] = set()
    for binding in reference.bindings:
        _require_text(binding.port, "reference stack binding must record a port")
        _require_text(binding.adapter, f"reference stack binding for port {binding.port!r} must record an adapter")
        if binding.port not in known_ports:
            raise VersionManifestError(f"reference stack binding port {binding.port!r} is not a closed port")
        if binding.port in seen:
            raise VersionManifestError(f"reference stack binds port {binding.port!r} more than once")
        seen.add(binding.port)
    missing = [port for port in known_ports if port not in seen]
    if missing:
        raise VersionManifestError(f"reference stack is missing binding(s) for closed port(s): {', '.join(missing)}")


def _validate_proof_cell(cell: ProofCell, stack_ids: set[str], index: int) -> None:
    _require_text(cell.id, f"proof cell #{index + 1} must record an id")
    _require_text(cell.stack, f"proof cell {cell.id!r} must record a stack tuple id")
    if cell.stack not in stack_ids:
        raise VersionManifestError(f"proof cell {cell.id!r} stack {cell.stack!r} is not a declared stack tuple id")
    if cell.status == "passed":
        _require_text(cell.evidence, f"passed proof cell {cell.id!r} must record evidence")
        return
    _require_text(cell.note, f"proof cell {cell.id!r} with status {cell.status!r} must state why no passing proof is recorded")
    if cell.evidence is not None:
        raise VersionManifestError(f"proof cell {cell.id!r} is not passed and must not record evidence")


def _validate_digest(label: str, digest: str | None) -> None:
    if digest is not None and not _DIGEST_RE.fullmatch(digest):
        raise VersionManifestError(f"{label} digest {digest!r} must be a sha256 digest of 64 lowercase hex characters")


def licence_url_problem(url: str) -> str | None:
    """Return why *url* is not a valid absolute https licence URL, or None."""
    if url != url.strip() or any(character.isspace() for character in url):
        return "must not contain whitespace"
    if "\\" in url:
        return "must not contain a backslash"
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return _HTTPS_URL_PROBLEM
    if parsed.scheme != "https" or not parsed.netloc or not hostname:
        return _HTTPS_URL_PROBLEM
    if "%" in parsed.netloc:
        return _HTTPS_URL_PROBLEM
    host_port = parsed.netloc.rsplit("@", 1)[-1]
    if ("[" in host_port or "]" in host_port) and re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::\d+)?", host_port) is None:
        return _HTTPS_URL_PROBLEM
    try:
        _LICENCE_HTTP_URL_ADAPTER.validate_python(url)
    except ValidationError:
        return _HTTPS_URL_PROBLEM
    return None


def _validate_licence_link(label: str, url: str | None) -> None:
    if url is None or not url.strip():
        raise VersionManifestError(f"{label} must record a licence or notices link")
    problem = licence_url_problem(url)
    if problem is not None:
        raise VersionManifestError(f"{label} licence link {url!r} {problem}")


def _validate_presence(label: str, status: str, version: str | None, digest: str | None, pending_reason: str | None, version_source: str | None = None) -> None:
    if status == "pending":
        _require_text(pending_reason, f"pending {label} must state why it is pending")
        return
    has_version = version is not None and bool(version.strip())
    has_source = version_source is not None and bool(version_source.strip())
    if not has_version and digest is None and not has_source:
        raise VersionManifestError(f"{label} must record a version, a version source or a digest")


def _validate_component_compatibility(
    *,
    label: str,
    compatibility: tuple[ComponentCompatibility, ...],
    stacks_by_id: Mapping[str, StackTuple],
) -> None:
    if not compatibility:
        raise VersionManifestError(f"{label} must declare compatibility for every declared stack tuple")
    seen: set[str] = set()
    for declaration in compatibility:
        _require_text(declaration.stack_tuple, f"{label} compatibility declaration must record a stack tuple id")
        if declaration.stack_tuple not in stacks_by_id:
            raise VersionManifestError(f"{label} compatibility declaration names unknown stack tuple {declaration.stack_tuple!r}")
        if declaration.stack_tuple in seen:
            raise VersionManifestError(f"{label} declares compatibility for stack tuple {declaration.stack_tuple!r} more than once")
        seen.add(declaration.stack_tuple)
        if declaration.status == "compatible":
            stack = stacks_by_id[declaration.stack_tuple]
            if stack.status != "supported":
                raise VersionManifestError(
                    f"{label} compatible declaration for stack tuple {declaration.stack_tuple!r} must name a supported stack tuple; {declaration.stack_tuple!r} has status {stack.status!r}",
                )
            if declaration.reason is not None:
                raise VersionManifestError(f"{label} compatible declaration for stack tuple {declaration.stack_tuple!r} must not record a reason")
            if not declaration.versions:
                raise VersionManifestError(f"{label} compatible declaration for stack tuple {declaration.stack_tuple!r} must record at least one exact version")
            if len(set(declaration.versions)) != len(declaration.versions):
                raise VersionManifestError(f"{label} compatible declaration for stack tuple {declaration.stack_tuple!r} repeats a version")
            for version in declaration.versions:
                _validate_version_value(f"{label} compatibility for stack tuple {declaration.stack_tuple!r}", "language", version)
            continue
        _require_text(declaration.reason, f"{label} incompatible declaration for stack tuple {declaration.stack_tuple!r} must record a reason")
        if declaration.versions:
            raise VersionManifestError(f"{label} incompatible declaration for stack tuple {declaration.stack_tuple!r} must not list compatible versions")
    missing = sorted(set(stacks_by_id) - seen)
    if missing:
        raise VersionManifestError(f"{label} is missing compatibility declaration(s) for stack tuple(s): {', '.join(missing)}")


def _validate_component(component: Component, stacks_by_id: Mapping[str, StackTuple]) -> None:
    _require_text(component.id, "component id must not be blank")
    _require_text(component.name, f"component {component.id!r} must record a name")
    _require_text(component.licence, f"component {component.id!r} must record a licence")
    _validate_licence_link(f"component {component.id!r}", component.licence_url)
    if component.version_source is not None:
        _require_text(component.version_source, f"component {component.id!r} version_source must not be blank")
    _validate_digest(f"component {component.id!r}", component.digest)
    _validate_presence(f"component {component.id!r}", component.status, component.version, component.digest, component.pending_reason, component.version_source)
    _validate_component_compatibility(
        label=f"component {component.id!r}",
        compatibility=component.compatibility,
        stacks_by_id=stacks_by_id,
    )


def _validate_router(router: FarnaRouterComponent, stacks_by_id: Mapping[str, StackTuple]) -> None:
    if router.id != "farna_router":
        raise VersionManifestError(f"the bundled router component id must be 'farna_router', got {router.id!r}")
    _require_text(router.name, "the bundled router must record a name")
    _require_text(router.wrapped_gateway_licence, "the bundled router must record the wrapped gateway licence")
    _require_text(router.wrapper_licence, "the bundled router must record the wrapper licence")
    _validate_licence_link("the bundled router wrapped gateway", router.wrapped_gateway_licence_url)
    _validate_licence_link("the bundled router wrapper", router.wrapper_licence_url)
    _validate_digest("Farna Router", router.digest)
    _validate_presence("Farna Router", router.status, router.version, router.digest, router.pending_reason)
    _validate_component_compatibility(
        label="the bundled router",
        compatibility=router.compatibility,
        stacks_by_id=stacks_by_id,
    )


def _validate_capability_manifest(entry: CapabilityManifest, index: int) -> None:
    label = f"capability manifest #{index + 1}"
    _require_text(entry.port, f"{label} must record a port")
    _require_text(entry.adapter, f"{label} must record an adapter")
    _require_text(entry.contract_version, f"{label} must record a contract version")
    if entry.status == "supported":
        _require_text(entry.proof, f"supported {label} must record a proof reference")
        if entry.pending_reason is not None:
            raise VersionManifestError(f"supported {label} must not record a pending reason")
        return
    _require_text(entry.pending_reason, f"pending {label} must state why it is pending")
    if entry.proof is not None:
        raise VersionManifestError(f"pending {label} must not record a proof reference")


def _validate_capability_delta(delta: CapabilityDelta, index: int) -> None:
    missing = [field for field in REQUIRED_DELTA_FIELDS if not (getattr(delta, field) or "").strip()]
    if missing:
        raise VersionManifestError(f"capability delta #{index + 1} is missing required field(s): {', '.join(missing)}")
    if delta.requirement not in {"required", "optional"}:
        raise VersionManifestError(f"capability delta #{index + 1} requirement {delta.requirement!r} must be 'required' or 'optional'")


def _validate_bindings(bindings: tuple[BetaProofBinding, ...]) -> None:
    closed_ports = {port.value for port in Port}
    seen_pairs: set[tuple[str, str]] = set()
    beta_ports: set[str] = set()
    for index, binding in enumerate(bindings):
        label = f"binding #{index + 1}"
        _require_text(binding.port, f"{label} must record a port")
        _require_text(binding.adapter, f"{label} must record an adapter")
        _require_text(binding.contract_version, f"{label} must record a contract version")
        if binding.port not in closed_ports:
            raise VersionManifestError(f"{label} names unknown port {binding.port!r}")
        pair = (binding.port, binding.adapter)
        if pair in seen_pairs:
            raise VersionManifestError(f"{label} duplicates a binding for port {binding.port!r} and adapter {binding.adapter!r}")
        seen_pairs.add(pair)
        if binding.role == "beta_proof":
            if binding.port in beta_ports:
                raise VersionManifestError(f"{label} duplicates a Beta proof binding for port {binding.port!r}")
            beta_ports.add(binding.port)
    missing = sorted(REQUIRED_BETA_PROOF_PORTS - beta_ports)
    if missing:
        raise VersionManifestError(f"version manifest must name the Beta proof binding(s) for port(s): {', '.join(missing)}")


def _validate_ci_matrix(declaration: CiMatrixDeclaration, stack_ids: set[str]) -> None:
    cell = declaration.base_cell
    _require_text(cell.id, "CI base cell must record an id")
    _require_text(cell.name, "CI base cell must record a name")
    _require_text(cell.packaging_shape, "CI base cell must record a packaging shape")
    try:
        validate_declared_packaging_shape(cell.packaging_shape)
    except DeferredTopologyError as exc:
        raise VersionManifestError(str(exc)) from exc
    _require_text(cell.stack, "CI base cell must record a stack tuple id")
    if cell.stack not in stack_ids:
        raise VersionManifestError(f"CI base cell stack {cell.stack!r} is not a declared stack tuple id")


def _validate_manifest(manifest: VersionManifest) -> None:
    if manifest.schema_version != SCHEMA_VERSION:
        raise VersionManifestError(f"unsupported manifest schema_version {manifest.schema_version}; expected {SCHEMA_VERSION}")

    stack_ids = [stack.id for stack in manifest.supported_stacks]
    if len(stack_ids) != len(set(stack_ids)):
        raise VersionManifestError("stack tuple ids must be unique")
    for stack in manifest.supported_stacks:
        _require_text(stack.id, "stack id must not be blank")
        _require_text(stack.name, f"stack {stack.id!r} must record a name")
    proof_cells: dict[str, ProofCell] = {}
    for index, cell in enumerate(manifest.proof_cells):
        _validate_proof_cell(cell, set(stack_ids), index)
        if cell.id in proof_cells:
            raise VersionManifestError(f"proof cell ids must be unique; {cell.id!r} is repeated")
        proof_cells[cell.id] = cell
    for stack in manifest.supported_stacks:
        _validate_stack_tuple(stack, proof_cells)
    _validate_reference_stack(manifest.reference_stack, set(stack_ids))
    _validate_ci_matrix(manifest.ci_matrix, set(stack_ids))

    component_ids = [component.id for component in manifest.components]
    if len(component_ids) != len(set(component_ids)):
        raise VersionManifestError("component ids must be unique")
    if "farna_router" in component_ids:
        raise VersionManifestError("component id 'farna_router' is reserved for the bundled router block")
    stacks_by_id = {stack.id: stack for stack in manifest.supported_stacks}
    for component in manifest.components:
        _validate_component(component, stacks_by_id)
    _validate_router(manifest.farna_router, stacks_by_id)
    declared_ids = set(component_ids) | {manifest.farna_router.id}
    missing_ids = sorted(REQUIRED_COMPONENT_IDS - declared_ids)
    if missing_ids:
        raise VersionManifestError(f"manifest is missing required component boundary id(s): {', '.join(missing_ids)}")
    unexpected_ids = sorted(declared_ids - REQUIRED_COMPONENT_IDS)
    if unexpected_ids:
        raise VersionManifestError(f"manifest declares unexpected component boundary id(s): {', '.join(unexpected_ids)}")

    for index, entry in enumerate(manifest.capabilities):
        _validate_capability_manifest(entry, index)
    _validate_bindings(manifest.bindings)
    for index, delta in enumerate(manifest.capability_deltas):
        _validate_capability_delta(delta, index)


def validate_manifest_data(data: Any) -> VersionManifest:
    """Validate parsed manifest data and return the typed manifest."""
    try:
        manifest = VersionManifest.model_validate(data)
    except ValidationError as exc:
        raise VersionManifestError(f"version manifest does not match the schema: {exc}") from exc
    _validate_manifest(manifest)
    return manifest


def _parse_manifest_text(text: str, source: str) -> VersionManifest:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise VersionManifestError(f"{source} is not valid YAML: {exc}") from exc
    return validate_manifest_data(data)


def load_manifest_file(path: Path) -> VersionManifest:
    """Load and validate a manifest from *path*."""
    # ``path`` is either the packaged manifest or an operator-supplied CLI path
    # (--manifest on scripts/generate_version_manifest_tables.py), never user-
    # or model-supplied, so this S8707 taint flow is a false positive: a caller
    # that can name the path can already read it.
    try:
        text = path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707
    except OSError as exc:
        raise VersionManifestError(f"cannot read version manifest {path}: {exc}") from exc
    return _parse_manifest_text(text, str(path))


def load_manifest() -> VersionManifest:
    """Load and validate the packaged manifest."""
    return load_manifest_file(Path(__file__).with_name(MANIFEST_FILE))


# Validate any specified supported topology entries once this module's ProofCell
# passing-status contract and helpers are defined; topology_support defers this
# call so importing version_manifest first cannot hit a circular import.
validate_supported_topologies()
